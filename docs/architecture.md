# Architecture

How drug-rag gets FDA labels, indexes them and answers questions from them.

For what the project is, why it exists and how to run it, start with the [README](../README.md). Its [design choices](../README.md#design-choices) explain why the pipeline is built this way, and its [reference](../README.md#reference) section has every command and setting.

## Contents

- [Pipeline at a glance](#pipeline-at-a-glance)
- [1. Labels: pin, download, refresh](#1-labels-pin-download-refresh)
- [2. Parse and chunk](#2-parse-and-chunk)
- [3. Index](#3-index)
- [4. Retrieve](#4-retrieve)
- [5. Answer](#5-answer)
- [6. Entry points: CLI and API](#6-entry-points-cli-and-api)
- [7. Evals](#7-evals)
- [8. Tracing and privacy](#8-tracing-and-privacy)
- [9. CI](#9-ci)
- [What costs money](#what-costs-money)

## Pipeline at a glance

```mermaid
flowchart LR
    T[labels.toml<br/>pinned set IDs] --> D[download<br/>DailyMed SPL XML]
    D --> M[(data/spl/ +<br/>manifest.json)]
    R[refresh<br/>DailyMed or openFDA] -. newer versions .-> D
    M --> P[parse by LOINC section]
    P --> C[chunk by section]
    C --> E[Cohere embed]
    E --> V[(Chroma<br/>chroma_db/)]
    V --> B[(BM25 index<br/>chroma_db/bm25/)]
    Q[question] --> F[analyze: drugs,<br/>sections, ask back?]
    F -. under-specified .-> CL[Clarification]
    F --> PL[plan: one search per drug<br/>Haiku planner + guard]
    PL --> V
    PL --> B
    V --> FU[reciprocal rank fusion]
    B --> FU
    FU --> RR[Cohere rerank]
    RR --> A[Claude answer<br/>cited per sentence]
    A --> OUT[Answer + footer]
```

## 1. Labels: pin, download, refresh

- `src/drug_rag/sources/labels.toml` pins each of the 50 drugs to one reviewed DailyMed set ID. `drug-rag resolve` suggests set IDs; a person checks them before committing.
- `src/drug_rag/sources/catalog.py::35` (`Catalog`) loads and validates it: unique slugs, brands, ranks and set IDs.
- `src/drug_rag/sources/download.py::71` (`download_labels`) fetches SPL XML into `data/spl/` and records set ID, version, effective date and sha256 in `data/manifest.json` (`src/drug_rag/sources/manifest.py::33`).
- `src/drug_rag/sources/refresh.py::46` (`check_freshness`) compares each manifest version with the newest one published. `drug-rag refresh --apply` downloads and re-embeds only the stale labels.

## 2. Parse and chunk

- `src/drug_rag/parse/spl.py::220` (`parse_spl`) walks the SPL XML by LOINC section code. The boxed warning, Highlights and Recent Major Changes stay as their own sections.
- `src/drug_rag/parse/chunk.py::79` (`chunk_label`) makes one chunk per section with a `Brand (generic) > section > subsection` header, splitting only above about 1,500 tokens and never inside a table.
- `src/drug_rag/parse/chunk.py::25` (`ChunkMetadata`) is what a citation needs: drug, set ID, version, effective date, section. Sales and rank are never in it.

## 3. Index

- `src/drug_rag/index/ingest.py::101` (`ingest`) embeds only labels whose version changed, drops the old version's chunks, rebuilds the BM25 keyword index, then runs a completeness check (`src/drug_rag/index/ingest.py::199`).
- Chunk ids are `{set_id}:{version}:{section}:{part}`.
- `src/drug_rag/index/store.py::135` (`ChromaStore`) records the embedding model and dimension on the collection and refuses to mix models.
- `src/drug_rag/index/ingest.py::152` (`rebuild_keyword_index`) builds the BM25 index from every chunk in Chroma (`ChromaStore.chunks`, `src/drug_rag/index/store.py::305`), never from the label files, so the two indexes always hold the same chunks. It skips the build when the saved index's digest (a sha256 over every chunk id and text hash) already matches, and the completeness check fails when they differ. It costs no API call and takes about a second for the 50 labels.
- `src/drug_rag/index/keyword.py::104` (`Bm25Index`) is BM25 from [bm25s](https://github.com/xhluca/bm25s) 0.3.17 (Lucene scoring, k1 1.5, b 0.75), saved in `chroma_dir/bm25/` (`Settings.bm25_dir`) next to the Chroma files, so the two travel together. bm25s saves numpy arrays and JSON, never pickles. `KeywordIndex` (`src/drug_rag/index/keyword.py::86`) is the Protocol.
- `src/drug_rag/index/keyword.py::59` (`tokenize`) is built for label text: lowercase; a number with its decimals stays one token ("2.5", and section numbers like "5.1"); a number glued to a unit splits ("10mg" is "10", "mg"); thousands separators drop ("1,000" is "1000"); "µg" and "ug" become "mcg"; "sacubitril/valsartan" is two names; question words and glue ("what", "the", "of") drop, but "not", "with" and "after" stay. There is no stemming, since a stemmer would cut drug names and the vector side already matches word forms. `TOKENIZER_VERSION` is saved with the index; a change refuses the old index until `drug-rag ingest` rebuilds it.

## 4. Retrieve

```mermaid
flowchart TD
    Q[Question text, optional drug and indication] --> AN[Analyzer]
    AN --> CQ{Under-specified?}
    CQ -- yes --> CL[Clarification: question + options<br/>no search, no model call]
    CQ -- no --> N{How many labels?}
    N -- one --> FAST[fast path: one search,<br/>no planner]
    N -- two or more, or none --> PL{Planner set?}
    PL -- no --> FO[one search per drug,<br/>question's own words]
    PL -- yes --> HP[Haiku planner: QueryPlan]
    HP --> G{Guard passes?}
    G -- no --> FO
    G -- only unindexed drugs --> UN[no search;<br/>answer refuses]
    G -- yes --> PS[planned searches:<br/>drug, sections, facet]
    FAST --> E[one embed call<br/>for every search text]
    FO --> E
    PS --> E
    E --> K[30 vector candidates per search,<br/>inside its labels and sections]
    PS --> KW[30 BM25 candidates per search,<br/>same labels and sections]
    FAST --> KW
    FO --> KW
    K --> FU[reciprocal rank fusion:<br/>30 candidates]
    KW --> FU
    FU --> RR[rerank each search<br/>against its own text]
    RR --> W{Best score under the floor,<br/>or nothing found?}
    W -- no --> M
    W -- yes --> RT[retry once: 100 candidates from each list,<br/>no section filter, same vector]
    RT --> W2{Still weak?}
    W2 -- no --> M
    W2 -- yes --> DR[drop it: its drug goes in not_found]
    DR --> AB{Any search left?}
    AB -- no --> ABS[abstained: no hits,<br/>answer refuses]
    AB -- yes --> M{More than one search left?}
    M -- no --> TOP[keep top k]
    M -- yes --> QM[each drug's best in turn up to k,<br/>then rerank against the question]
```

- `src/drug_rag/index/drugs.py::27` (`DrugMatcher`) finds the drugs a question names by brand, generic or one ingredient of a combination.
- `src/drug_rag/plan/analyze.py::146` (`Analyzer`) reads the question first, with no API call:
  - **Drugs.** The `DrugMatcher` names, plus drug classes from `src/drug_rag/plan/aliases.toml` ("SGLT2 inhibitors" means Jardiance and Farxiga), plus strict spelling fixes (`src/drug_rag/plan/spelling.py`: one edit from exactly one drug name of six letters or more, so "Ozempik" becomes Ozempic). A family name like semaglutide is narrowed to the brands the question also names.
  - **Sections.** Words like "pregnancy", "renal" or "storage" (`src/drug_rag/plan/lexicon.py`) limit the search to section-number prefixes such as `8` or `16`, by the FDA's standard label layout. Boxed warnings always stay in, and the filter only applies when the question names a drug. Prefixes work across labels where LOINC codes don't, since most subsections carry the unclassified code.
  - **Clarifications.** A dose question that fits more than one label (semaglutide: Ozempic, Wegovy, Rybelsus) or more than one indication of one label (from its section 1 subsection titles, read from the index with `ChromaStore.outline`) gets a question back with options, because a guessed dose is the worst mistake this app can make. So does a question that names no drug and has no other word that could be one ("What is the maximum dose?"). Questions in the first person are never asked back: they are personal advice, which the answer model refuses.
  - **Rewrites only resolve.** The search text gains a corrected drug name or the indication the user picked, nothing else, and the response lists the corrections as `searched_for`.
  - `DRUG_RAG_SKIPS_QUERY_PLANNING=true` keeps only the drug filter, as before the analyzer, for baseline evals. It turns the planner off too.
- `src/drug_rag/plan/searches.py::30` (`fan_out`) is the plan without a model: one search per label when the question is about two to six labels, each with the question's own words and the drug's brand in front, so every drug gets its own candidates. A question about one label is one search, exactly as before the planner.
- `src/drug_rag/plan/planner.py::86` (`HaikuPlanner`) is a pydantic-ai 2.81.0 agent on `DRUG_RAG_PLANNER_MODEL` (claude-haiku-5-5). `Analyzer.needs_plan` sends it only questions about two or more labels or about no indexed label. It sees the question and the 50 labels and returns a `QueryPlan`: per label, the sections to search and a facet of at most 15 words, plus any drugs the question names that aren't indexed. Without an Anthropic key there is no planner, and those questions get the fan-out.
- `src/drug_rag/plan/guard.py::57` (`check_plan`) checks every plan before it runs. Every label searched must be one the analyzer found, and every one of those needs a sub-query. Every facet word must be in the question or be the searched drug's own name, so no number, drug or condition can come from the model. Every patient group the question names (pregnancy, children, kidney or liver problems, older adults) must stay in every facet, none may be added, and a negation ("not", "without", "avoid", "contraindicated") must stay. A plan that fails, or a planner call that errors, falls back to the fan-out; it is never repaired and never refuses. The reasons go on the `retrieve` span as `plan_problems`, worded without the question.
- A guarded plan that names only drugs that aren't indexed ("What is the boxed warning for warfarin?") searches nothing, and the answerer refuses without calling Claude.
- `src/drug_rag/index/store.py::37` (`SectionFilter`) is the section filter; `ChromaStore.query` turns its prefixes into the section numbers the index holds and drops a filter that matches none. Each search also runs again without its filter when the filtered search returns nothing.
- `src/drug_rag/index/search.py::236` (`_candidates`) gets each search's candidates: `DRUG_RAG_RERANK_CANDIDATES` (30) from Chroma by vector and 30 from the BM25 index (`src/drug_rag/index/keyword.py::207`, `Bm25Index.query`) by the search text's words, both inside the same labels and sections, fused into 30 by reciprocal rank (`src/drug_rag/index/fuse.py::30`, `ReciprocalRankFusion`, k = 60: each list adds `1 / (60 + rank)`). Fusion goes by rank because a cosine distance and a BM25 score can't be compared. A chunk only BM25 found has `distance` None and a `keyword_score`; one only vector search found has `keyword_score` None; `fused_score` is always set and is the order used when there is no reranker. `Fuser` (`src/drug_rag/index/fuse.py::23`) and `KeywordIndex` are Protocols. `DRUG_RAG_SKIPS_BM25=true` passes no keyword index, and the vector list is used alone, in distance order as before. The `retrieve` span records `keyword_search` and `keyword_only_candidates` (how many candidates only BM25 found).
- Which exact strings BM25 is there for: doses ("2.5 mg twice daily"), section numbers ("section 5.1"), lab thresholds ("eGFR below 30", "CrCl"), rare names ("MEN 2", "ketoconazole"). The `exact_term` eval cases cover them. A misspelled brand is corrected by the analyzer's drug filter, not by BM25: the filter already limits the search to the right label, so the misspelled word costs BM25 nothing.
- `src/drug_rag/index/search.py::356` (`retrieve`) runs it all: analyze, plan, one `embed_queries` call for every search text, fused candidates and a rerank per search (`src/drug_rag/index/rerank.py::43`) against that search's own text, concurrently. With several searches, `src/drug_rag/index/search.py::308` (`merge_with_quota`) takes each search's best in turn up to `k`, so every drug keeps a share, then fills from the best of the rest; those are reranked once more against the question itself for the final order. Rewrites only steer what is found: the final order, the answer model and the span checks all use the user's words. `RetrievalResult.search_texts` records what was searched.
- The floor (`DRUG_RAG_MIN_RERANK_SCORE`) applies to each search, not to the merged hits. A search is weak when it found nothing or its best rerank score is below the floor; hits without rerank scores are never weak by score. All weak searches get one retry, together, in one pass per request: the same query vector (no new embed call), `DRUG_RAG_RETRY_CANDIDATES` candidates (100) from each list instead of 30, fused the same way, and no section filter. That is the whole ladder; nothing is retried twice. A search still weak is dropped. In a multi-drug question its brand goes in `RetrievalResult.not_found` and the others go on; when every search is dropped, `abstained` is set and no hits are returned. `DRUG_RAG_SKIPS_RETRIEVAL_RETRY=true` drops weak searches straight away.
- The retry ledger, `RetrievalResult.retries` (`RetryRecord`: labels, reason "weak" or "no passages", first and retry scores, pool size, whether the section filter was dropped, whether it was rescued), goes on the `retrieve` span as counts, reasons and scores, never search text. `search_scores` keeps each search's first-pass best score, which is what `drug-rag evals floor` calibrates on. `must_cite` lists the labels of a multi-drug question that were found, for the answer's coverage check.

## 5. Answer

```mermaid
sequenceDiagram
    participant A as Answerer
    participant M as AnthropicCitingModel
    participant C as Claude (claude-sonnet-5-5)
    A->>A: source_of(hit): header as title,<br/>one block per paragraph
    A->>M: instructions, sources, question
    M->>C: search_result blocks, citations on
    C-->>M: STATUS line + text blocks<br/>with search_result_location
    M-->>A: Reply: parts with block spans
    A->>A: parse_reply: sentences + spans<br/>build_answer: quotes from what was sent
```

- `src/drug_rag/answer/answer.py::174` (`source_of`) turns each retrieved chunk into a search result: the chunk ID as `source`, its header path as `title`, and one text block per paragraph (the blank-line boundaries the chunker already uses). A text block is the smallest unit Claude can cite.
- `src/drug_rag/answer/citing.py::128` (`AnthropicCitingModel`) calls the Messages API through the anthropic SDK, not pydantic-ai: citations can't run with structured output, and pydantic-ai doesn't pass search-result citations through. It sends the server-side refusal fallback (`fallbacks: "default"`), and a reply that still ends in a refusal or hits `max_tokens` counts as declined. `src/drug_rag/answer/citing.py::110` (`reply_from_content`) keeps only citations whose index, source ID and block range point inside what was sent. `CitingModel` is the Protocol; tests use a scripted fake (`tests/fakes.py`).
- The reply is plain text that starts with `STATUS: answer` or `STATUS: refuse`. `src/drug_rag/answer/answer.py::227` (`parse_reply`) splits the rest into sentences and gives each sentence the spans of every reply part that overlaps it.
- `src/drug_rag/answer/answer.py::272` (`build_answer`) builds each `Citation` (`src/drug_rag/answer/answer.py::80`) from the retrieved chunk: drug, set ID, indexed version and effective date, section, the quoted paragraphs taken from what was sent (so a quote can't be invented), and the DailyMed link for the set ID. That page shows DailyMed's current version, so the version and effective date say which one was indexed.
- An answer is refused when the model refuses or declines, the STATUS line is missing, or no sentence has a valid citation. Personal-advice questions are refused.
- `src/drug_rag/answer/checks.py::120` (`check_answer`) then checks the answer against what it cites: every sentence cites a passage; every number in a sentence appears in its cited quotes or section titles; every drug it names is named there or is the cited label's own drug; and when a boxed warning (the section or its Highlights excerpt) was retrieved for a drug the answer cites, the answer cites it. Numbers are compared without thousands separators, so "1,000" matches "1000".
- Before any of that, when retrieval abstained (every search below `DRUG_RAG_MIN_RERANK_SCORE` even after its retry, see [retrieve](#4-retrieve)) the question is refused ("The label passages I found don't match this question closely enough to answer it.") and Claude is never called; `top_rerank_score` then records the best first-pass search score. The default of 0 never refuses; settings reject a floor above 0 with `DRUG_RAG_SKIPS_RERANK=true`. `src/drug_rag/evals/floor.py::70` (`suggest_floor`), run by `drug-rag evals floor`, suggests a floor from each question's best search score, with the floor and the retry off.
- `check_answer` also gets `must_cite`: in a multi-drug question, every label that was found must be cited, or the answer fails with `drug_not_covered` and is retried like any other check. For each brand in `not_found`, `src/drug_rag/answer/answer.py::254` (`with_not_found`) adds "I couldn't find this in the {brand} label." before the footer, written by code rather than the model, and lists the brands in `Answer.not_found`.
- The whole request, retrieval and both answer tries, runs under `asyncio.timeout(DRUG_RAG_REQUEST_DEADLINE_SECONDS)` (60 s); past it the question is refused ("I couldn't finish answering this in time. Please try again.") and the `answer` span records `timed_out`.
- `src/drug_rag/answer/answer.py::323` (`Answerer`) asks once more when a check fails, sending the failing sentences and why after the question, and refuses ("I couldn't write an answer that the label passages I found fully support.") if the second answer fails too. `DRUG_RAG_SKIPS_ANSWER_CHECKS=true` returns the first answer as it is, for debugging. The `answer` span records whether a retry happened and the problem kinds, never the sentences.
- A clarification from retrieval is returned as it is; Claude isn't called. The model sees the user's question with the picked indication and any spelling fix noted under it (`src/drug_rag/answer/answer.py::303`, `model_question`).
- `Answer` holds `text` (the whole answer plus footer), `sentences` (each a `CitedSentence` with its citations) and `citations` (each once). Every answer ends with the not-medical-advice footer.

## 6. Entry points: CLI and API

- `src/drug_rag/wiring.py` builds the real Cohere, Chroma, BM25, retriever and answerer objects from settings (`src/drug_rag/wiring.py::72` loads the BM25 index, `src/drug_rag/wiring.py::82`, `src/drug_rag/wiring.py::121`). The CLI and the API both use it. With no BM25 index on disk, `search`, `ask` and `serve` stop with "run `drug-rag ingest`" rather than search by vector alone without saying so.
- `src/drug_rag/cli.py::677` (`main`) is the `drug-rag` command: `resolve`, `download`, `refresh`, `ingest`, `search`, `ask`, `serve`, `evals`.
- `src/drug_rag/api.py::90` (`create_app`) is the FastAPI app: `POST /ask`, `GET /labels`, `GET /health`. `/ask` returns an `Answer` (`kind: "answer"`) or a `Clarification` (`kind: "clarification"`, `src/drug_rag/plan/clarify.py`); the client sends the question again with the picked option's `drug` or `indication`. `drug-rag ask` and `drug-rag search` print the options with the `--drug` and `--indication` flags that pick them. `drug-rag serve` binds to 127.0.0.1, since there is no auth and each `/ask` costs money.
- Settings come from `src/drug_rag/settings.py` with the `DRUG_RAG_` prefix, read from `.env`. Empty values count as unset.

## 7. Evals

Pydantic Evals suites in `src/drug_rag/evals/`, datasets in `evals/datasets/`, gates in `evals/thresholds.toml`. See `evals/README.md`.

| Suite | Checks | Runs |
|---|---|---|
| retrieval, safety | the expected label section is retrieved; the boxed warning comes first; every drug of a multi-drug question has a passage in the top 6 (`drug_coverage`); section and population questions find their section in the top 3 (`section_hit_at_3`); under-specified questions get a clarification and others don't (`clarify_correct`, `no_false_clarify`); rewrites keep the question's population and negation words (`keeps_words`) | `src/drug_rag/evals/suites.py::128` |
| answers | citations exist, quotes are in their chunks, DailyMed links match their set IDs, answers pass the runtime checks (and how often on the first try), the rerank floor refuses at most 2% of answerable questions, multi-drug answers cite every drug found, refusals are right, footer present | `src/drug_rag/evals/suites.py::158` |
| faithfulness | an LLM judge checks each claim against its cited passages; gates only after calibration | `src/drug_rag/evals/suites.py::163` |

### Calibrating the faithfulness judge

The judge only gates once it agrees with a person's labels. Three commands make and check those labels:

```mermaid
flowchart LR
    S["evals sample-faithfulness<br/>balanced by kind, refusals skipped"] --> F[("evals/calibration/<br/>faithfulness_labels.json")]
    F --> L["evals label<br/>t / f / n / s / d / q,<br/>saves after each answer"]
    L --> F
    F --> C["evals calibrate<br/>judge vs. labels"]
    C --> T[("faithfulness_judge.toml")]
    T --> G{"gate open?<br/>27 of 30 agreed,<br/>8+ of each verdict,<br/>same model and labels"}
```

- `src/drug_rag/evals/faithfulness.py::140` (`kind_of`) sorts a question into a `Kind` (boxed warning, indications, dosing, cautions, two drugs, other) from the drugs and section its case expects, for answer and retrieval cases alike.
- `src/drug_rag/evals/labeling.py::54` (`balanced_order`) takes one case of each kind in turn, shuffled within a kind by `--seed`; `src/drug_rag/evals/labeling.py::72` (`sample_labels`) answers them in that order until it has `-n` answers that aren't refusals. The judge never sees a refusal, so a label on one would calibrate nothing.
- `src/drug_rag/evals/labeling.py::209` (`label_answers`) is `drug-rag evals label`: it shows the cited passages, then the answer one sentence per line (`render`, `src/drug_rag/evals/labeling.py::151`), flags numbers and drugs in the answer that no passage has, and writes the file after every answer, so it resumes where you stopped.
- `src/drug_rag/evals/faithfulness.py::225` (`Calibration.gate_problems`) lists why a calibration can't gate. Besides agreement, it needs at least 8 faithful and 8 unfaithful labels, because with fewer a judge that always gives one verdict could agree on 27 of 30.

## 8. Tracing and privacy

- `src/drug_rag/tracing.py::19` (`configure_tracing`) sends Logfire traces only when `DRUG_RAG_LOGFIRE_TOKEN` is set.
- Logfire's Anthropic spans always hold the prompt and reply, so the answer call is only instrumented when `DRUG_RAG_LOGS_PROMPTS=true`; otherwise the `answer` span records counts and chunk IDs.
- `src/drug_rag/tracing.py::43` (`question_attrs`) records a question's length, and its text only when `DRUG_RAG_LOGS_PROMPTS=true`. Never put question text in a log or span any other way.
- The planner's pydantic-ai spans carry its prompt (which holds the question) only when `DRUG_RAG_LOGS_PROMPTS=true`, like the judge's. The `retrieve` span records the number of searches, `planned`, the guard's `plan_problems` and how many drugs were unindexed, never their names or the facets.

## 9. CI

- `.github/workflows/checks.yml`: pytest, ty, ruff, git-secrets, zizmor and code-health on every pull request and push to master. No secrets.
- `.github/workflows/evals.yml`: runs on push to master, nightly and on manual dispatch, never on pull requests. Paid suites run only nightly or on dispatch, with keys from the `evals` GitHub Environment, and skip when a key isn't set.

## What costs money

| Step | Service | When |
|---|---|---|
| `ingest`, `refresh --apply` | Cohere embed | once per new label version |
| `search`, `ask`, `/ask`, retrieval evals, `evals floor` | Cohere embed + rerank | every question (rerank skippable): one embed call, and one rerank per search plus one more when there are several, plus one per weak search retried (none in `evals floor`) |
| `search`, `ask`, `/ask`, retrieval evals | Anthropic (Haiku planner) | questions about two or more drugs or no indexed drug, when the Anthropic key is set |
| `ask`, `/ask`, answer and faithfulness evals | Anthropic | every question not refused by the rerank floor; twice when the first answer fails the checks |
| BM25 build and search | none | runs locally in `ingest` and every search |
| everything else | none | |
