# Drug label Q&A: cited answers from FDA prescribing information

A question-answering app for developers and health-tech teams that answers questions about 50 of the best-selling US prescription drugs using only their official FDA labels, and shows exactly which part of the label each answer came from.

> **Not for clinical use.** This is a portfolio and learning project. It is not a medical device, it has not been clinically validated, and its answers are not medical advice. Every answer ends with: "This comes from FDA prescribing labels and is not medical advice. Ask a doctor or pharmacist about your own care."

## Why this exists

General AI chatbots answer drug questions from whatever they absorbed in training. That can be out of date or simply wrong, and they rarely show where an answer came from. In medicine the source matters. The FDA-approved label (the package insert) is the reference document, its most serious warning (the "boxed warning") must never be missed, and drugs with similar names are easy to mix up: Ozempic and Mounjaro treat the same condition but are different medicines with different labels. Anyone building a health tool on top of AI runs into all three problems.

This project shows one way to handle them. It downloads the official labels, splits them along their own section headings, and when a question comes in, searches only the labels of the drugs the question names, both by meaning and by exact words, so a dose like "2.5 mg" or a lab term like "eGFR" isn't missed. Claude, Anthropic's AI model, then answers from those passages alone, and every sentence of the answer comes with the exact label text it relies on. The quotes are taken from the passages the app sent, so the model can't invent a source. Each answer is checked before it's shown; one that cites badly gets one more try and is then refused. When the labels don't hold the answer, the search finds nothing close enough, or the question asks for personal medical advice, it says so instead of guessing. Automated evaluations check that the right sections come back and that boxed warnings always rank first.

**Where it stands:** the whole pipeline is written, runs from a command line or a web API, and has an offline test suite that runs on every change. All 50 labels are pinned to versions a person reviewed. The quality evaluations that call the paid AI services haven't been run against the real index yet, so there are no measured scores to report.

## Tech stack at a glance

It's a retrieval-augmented generation (RAG) app: it retrieves label passages first, then asks a model to answer from them. Versions are the ones in `uv.lock`.

| Layer | Technology | Why it's used |
|---|---|---|
| Language and tooling | Python 3.12, uv | One lockfile and one command runner (`uv run drug-rag ...`) for local work and CI |
| Source data | DailyMed SPL XML, httpx2 2.18.1 | The FDA's structured label format carries section codes that PDFs don't; an async client downloads labels in parallel |
| Parsing | Python's XML parser, LOINC section codes | Finds sections, including the boxed warning, by FDA code instead of by page formatting |
| Embeddings | Cohere `embed-v5.0-pro` (cohere 7.3.2) | Turns label chunks and questions into vectors for search |
| Vector store | Chroma 1.5.9 | A local index on disk, no server to run |
| Keyword search | BM25 via bm25s 0.3.17 | Finds exact doses, section numbers and lab terms that embeddings can rank low; built at ingest, free, no server |
| Fusion | Reciprocal rank fusion (k = 60), in plain code | Merges the vector and BM25 lists by rank, since their scores aren't comparable |
| Reranking | Cohere `rerank-v5.0-fast` | Reorders the 30 fused candidates per search by relevance before the model sees them |
| Query planning | Claude `claude-haiku-5-5` via pydantic-ai 2.81.0, plus a guard in plain code | Splits multi-drug and drug-class questions into one search per label; the guard keeps the model from adding a drug, number or patient group |
| Answers | Claude `claude-sonnet-5-5` via the anthropic SDK 2.21.0 | Anthropic's search-result citations tie each sentence to the label text it quotes |
| API | FastAPI 0.168.1, uvicorn 0.56.0 | Async HTTP API with an OpenAPI page |
| Config | pydantic 2.14.4, pydantic-settings 2.16.4 | Typed settings from `.env`, all prefixed `DRUG_RAG_` |
| Evals | Pydantic Evals 2.81.0, pydantic-ai 2.81.0, `claude-haiku-5-5` as judge | Scores retrieval, safety and answers with the same code the app runs |
| Observability | Logfire 6.2.0, structlog 26.1.0 | Traces and structured logs that leave question text out by default |
| Reliability | tenacity 9.2.1 | Backoff when Cohere rate-limits or has an outage |
| Quality checks | pytest 9.2.0, ty 1.4.0, ruff 0.17.7 | Tests, type checks, lint and format, the same locally and in CI |
| CI | GitHub Actions, git-secrets 1.3.0, zizmor 1.33.1, code-health | Every pull request; actions pinned to commit SHAs with a read-only token |

## Contents

- [How it works](#how-it-works)
- [Design choices](#design-choices)
- [Quick start](#quick-start)
- [Reference](#reference): labels, index, refresh, asking, API, logs, evals
- [Testing and CI](#testing-and-ci)
- [Project layout](#project-layout)
- [Data sources](#data-sources)
- [License](#license)

## How it works

```mermaid
flowchart LR
    T[labels.toml<br/>50 pinned set IDs] --> D[download<br/>DailyMed SPL XML]
    D --> P[parse by<br/>LOINC section]
    P --> C[chunk by section]
    C --> E[Cohere embed]
    E --> V[(Chroma)]
    C --> B[(BM25)]
    Q[question] --> F[drug filter]
    F --> V
    F --> B
    V --> U[rank fusion]
    B --> U
    U --> R[Cohere rerank]
    R --> A[Claude answer<br/>from passages only]
    A --> O[Answer + citations<br/>+ footer]
```

1. **Pin the labels.** [`labels.toml`](src/drug_rag/sources/labels.toml) ties each of the 50 drugs to one DailyMed set ID that a person checked. `drug-rag download` fetches that exact label, never "the first search hit", and records its version and checksum in [`data/manifest.json`](data/manifest.json). [More](docs/architecture.md#1-labels-pin-download-refresh)
2. **Parse by section.** [`parse/spl.py`](src/drug_rag/parse/spl.py) walks the XML by LOINC section code (the codes FDA uses for "Boxed Warning", "Dosage and Administration" and so on). The boxed warning, Highlights and Recent Major Changes stay as their own sections. [More](docs/architecture.md#2-parse-and-chunk)
3. **Chunk.** [`parse/chunk.py`](src/drug_rag/parse/chunk.py) makes one chunk per section with a `Brand (generic) > section > subsection` header, splitting only sections above about 1,500 tokens, and never inside a table. [More](docs/architecture.md#2-parse-and-chunk)
4. **Index.** [`index/ingest.py`](src/drug_rag/index/ingest.py) embeds only labels whose version changed, drops the old version's chunks, rebuilds a BM25 keyword index ([`index/keyword.py`](src/drug_rag/index/keyword.py)) from the same chunks, and ends with a completeness check: all 50 labels present, one version each, chunk counts in range, and the two indexes holding the same chunks. [More](docs/architecture.md#3-index)
5. **Retrieve.** [`index/search.py`](src/drug_rag/index/search.py) limits the search to the drugs a question names (by brand, generic or ingredient), pulls 30 candidates from Chroma and 30 from BM25, fuses the two lists by rank ([`index/fuse.py`](src/drug_rag/index/fuse.py)) into 30, and reranks those with Cohere. [More](docs/architecture.md#4-retrieve)
6. **Answer.** [`answer/answer.py`](src/drug_rag/answer/answer.py) sends the passages to Claude as search results with citations on, so each sentence comes back tied to the paragraphs it used. Quotes are cut from the text that was sent, never from the model's output. [`answer/checks.py`](src/drug_rag/answer/checks.py) then checks every sentence; a failing answer is retried once and then refused. If every search reranks below a floor, even after one wider retry, it refuses without calling Claude. [More](docs/architecture.md#5-answer)

[`docs/architecture.md`](docs/architecture.md) goes deeper, starting from the same [pipeline diagram](docs/architecture.md#pipeline-at-a-glance), with `file::line` references; each step above links to its section there.

## Design choices

- **SPL XML, not PDFs.** The first version of this repo parsed PDFs and guessed at section boundaries. The XML carries the FDA's own section codes, so the parser finds the boxed warning by its code instead of by its formatting. The old PDFs were also a mix of label versions, and one was the wrong product. See [parse and chunk](docs/architecture.md#2-parse-and-chunk).
- **A drug filter before vector search.** Semaglutide (Ozempic, Wegovy, Rybelsus) and tirzepatide (Mounjaro, Zepbound) labels read almost the same, and embeddings alone would mix them. A question that names a drug only searches that drug's labels. See [retrieve](docs/architecture.md#4-retrieve).
- **Keywords and meaning, fused by rank.** Embeddings find passages about the same idea but can rank an exact dose ("2.5 mg twice daily"), a section number or a lab term ("CrCl") below a passage that is merely on topic. BM25 matches those words exactly, with a tokenizer that keeps "2.5" and "5.1" whole. The two lists are merged by reciprocal rank fusion, which needs no tuning because it uses only each list's order, and the reranker then picks from the merged set. `DRUG_RAG_SKIPS_BM25=true` searches by vector alone, to measure what BM25 adds. See [retrieve](docs/architecture.md#4-retrieve).
- **Citations the model can't fake.** Each citation carries the drug, set ID, label version and effective date, section, the quoted label text and a DailyMed link. The quote is the cited paragraph of a retrieved chunk, taken from what the app sent, so it can't be made up. See [answer](docs/architecture.md#5-answer).
- **Check before answering.** Every sentence must cite a passage, every number and drug name in it must appear in what it cites, and a boxed warning found for the drug must be cited. A failing answer is asked for once more with the problems named, then refused. [`answer/checks.py`](src/drug_rag/answer/checks.py) has the rules.
- **Refuse rather than guess.** Questions about drugs outside the 50, questions the passages don't answer, and questions about someone's own care ("should I double my dose?") get a refusal. Every answer, refused or not, ends with the not-medical-advice footer.
- **Private by default.** Questions can hold health details, so question text and prompts stay out of logs and traces unless `DRUG_RAG_LOGS_PROMPTS=true`, and traces leave the machine only when a Logfire token is set. See [tracing and privacy](docs/architecture.md#8-tracing-and-privacy).
- **One code path.** The CLI, the API and the evals all build their services in [`wiring.py`](src/drug_rag/wiring.py), so an eval score describes what users get. See [entry points](docs/architecture.md#6-entry-points-cli-and-api).

## Quick start

You need [uv](https://docs.astral.sh/uv/). Keys go in `.env` (see [`.env.example`](.env.example)), never in your shell profile or CI. [What costs money](docs/architecture.md#what-costs-money) lists which commands make paid calls.

```bash
uv sync
uv run drug-rag download                 # the 50 pinned labels from DailyMed; free, no key
uv run drug-rag ingest --dry-run         # parse and chunk, print the chunk count; free
uv run drug-rag ingest                   # embed and index; needs DRUG_RAG_COHERE_API_KEY
uv run drug-rag search "What is the boxed warning for Eliquis?"
uv run drug-rag ask "What is the boxed warning for Eliquis?"   # also needs DRUG_RAG_ANTHROPIC_API_KEY
uv run drug-rag serve                    # http://127.0.0.1:8000/docs
```

## Reference

### Downloading the labels

Labels come from DailyMed as SPL XML, the structured format FDA publishes. Each of the 50 drugs is pinned to one reviewed DailyMed set ID in `src/drug_rag/sources/labels.toml`. How pinning, download and refresh fit together: [architecture, labels](docs/architecture.md#1-labels-pin-download-refresh).

```bash
uv run drug-rag resolve          # suggest set IDs for labels that have none
uv run drug-rag resolve --write  # also pin the suggestions with one clear match; review the diff
uv run drug-rag download         # fetch every pinned label to data/spl/ and update data/manifest.json
uv run drug-rag download --only eliquis,keytruda
```

`data/manifest.json` records each label's set ID, version, effective date, title and sha256. The XML itself is gitignored. Settings use the `DRUG_RAG_` prefix (for example `DRUG_RAG_DATA_DIR`, `DRUG_RAG_DOWNLOAD_CONCURRENCY`, `DRUG_RAG_LOGS_ARE_JSON`) and can live in `.env`.

### Building the search index

`drug-rag ingest` parses each downloaded label, chunks it by section and embeds the chunks with Cohere (`embed-v5.0-pro` by default) into a local Chroma collection in `chroma_db/`. Chunk ids are `{set_id}:{version}:{section}:{part}`, so a re-run only embeds labels whose version changed. It then rebuilds the BM25 keyword index in `chroma_db/bm25/` from the chunks in Chroma, which takes no API call. The run fails if the completeness check does. See [architecture, index](docs/architecture.md#3-index).

```bash
uv run drug-rag ingest --rebuild   # start over, e.g. after changing DRUG_RAG_EMBED_MODEL
uv run drug-rag search "What is the starting dose?" --drug semaglutide
```

Rate limits (HTTP 429) and Cohere outages are retried with exponential backoff; other errors stop the run.

`search`, `ask` and the evals share one retrieval path:

1. **Read the question.** Drugs it names, by brand, generic, one ingredient of a combination or a drug class ("SGLT2 inhibitors", from `src/drug_rag/plan/aliases.toml`), pick which labels are searched; `--drug` picks one yourself. A misspelled brand one letter off ("Elliquis") is fixed. Words that point at a part of the label ("pregnancy", "dose", "interactions") limit the search to those sections; the boxed warning is always searched.
2. **Ask back when the question can't be answered as asked.** A dose question about a family of products ("semaglutide": Ozempic, Wegovy, Rybelsus) or about a drug with several uses (Eliquis for atrial fibrillation or for clots) returns a short question with options instead of an answer. `--indication` (or `indication` in the API) answers it. Questions about someone's own care are never asked back; they're refused.
3. **One search per drug.** A question about one label is one search. A question about two to six labels ("Compare the boxed warnings of Revlimid and Pomalyst", or a class) gets one search per label, so neither drug crowds out the other. With the Anthropic key set, those questions, and questions that name no indexed drug, first go to a small planner (`claude-haiku-5-5`, `DRUG_RAG_PLANNER_MODEL`) that picks sections and a few words to search for in each label. A guard rejects any plan that adds a drug, a number or a patient group, or drops a "not"; the per-drug searches run instead. A question that names only drugs outside the 50 is refused without searching.
4. **Vector and keyword search** for 30 candidate chunks each per search (`DRUG_RAG_RERANK_CANDIDATES`), with every search text embedded in one call, inside the same drugs and sections. The two lists are fused by reciprocal rank into 30 candidates. If the section limit finds nothing, the drug's whole label is searched. `DRUG_RAG_SKIPS_BM25=true` uses the vector list alone.
5. **Rerank** with Cohere `rerank-v5.0-fast`, each search against its own text. `search` keeps the top 5 by default and `ask` gives the model the top 6 (`DRUG_RAG_ANSWER_PASSAGES`); with several searches, each drug's best passages are taken in turn and then reranked against the question itself. Each rerank is a paid call; `DRUG_RAG_SKIPS_RERANK=true` keeps the fused order instead.
6. **Retry a weak search once.** A search whose best rerank score is under `DRUG_RAG_MIN_RERANK_SCORE` (or that found nothing) is tried once more with 100 candidates from each list (`DRUG_RAG_RETRY_CANDIDATES`) and no section limit, reusing its embedding. One that is still weak is dropped: in a multi-drug question the answer covers the drugs that were found and says "I couldn't find this in the Betanib label." for the rest, and when every search is dropped the question is refused without calling Claude. `DRUG_RAG_SKIPS_RETRIEVAL_RETRY=true` drops weak searches without the retry. `search` prints each retry and what it found.

`DRUG_RAG_SKIPS_QUERY_PLANNING=true` turns off step 1's classes, spelling fixes and section limits, step 2 and the planner, leaving the plain drug filter. That's for measuring what planning adds.

`search` prints each chunk with its drug, section, set ID, label version, score and whether vector search, BM25 or both found it. The flow is drawn in [architecture, retrieve](docs/architecture.md#4-retrieve).

### Keeping labels current

FDA labels change: a new boxed warning or dose change publishes a new version under the same set ID. `drug-rag refresh` compares each pinned label's version in `data/manifest.json` with the newest version published, and lists the labels that are stale, missing or unknown.

```bash
uv run drug-rag refresh           # list what changed; free, no keys needed
uv run drug-rag refresh --apply   # download only those labels and re-embed them; needs DRUG_RAG_COHERE_API_KEY
```

Versions come from DailyMed by default. `DRUG_RAG_USES_OPENFDA_SOURCE=true` checks openFDA's label API instead; the label download itself still comes from DailyMed. Commit the updated `data/manifest.json` after an `--apply` so everyone indexes the same versions.

### Asking a question

`drug-rag ask` retrieves the top passages and sends them to Claude (`claude-sonnet-5-5` by default) as search results with citations on, through the anthropic SDK. The answer is a typed `Answer(text, sentences, citations, refused, not_found)`, or a `Clarification(question, options)` when retrieval asked back (step 2 above):

- Every sentence carries its own citations. Each citation gives the drug, set ID, indexed label version and effective date, section, the quoted label text, and a DailyMed link for the set ID. Quotes come from the passages that were sent, so a quote can't be made up, and an answer with no valid citation becomes a refusal.
- Before it's returned, every answer is checked: each sentence cites a passage, each number and drug name in a sentence appears in what it cites, and a boxed warning that was found for the drug is cited. An answer that fails is asked for once more with the problems named, then refused. `DRUG_RAG_SKIPS_ANSWER_CHECKS=true` turns this off for debugging.
- When every search is a weak match even after its retry (step 6 above), it refuses without calling Claude. The default floor of 0 never does this; `drug-rag evals floor` suggests a value from the eval questions. In a multi-drug question, the answer must cite every drug that was found, and `Answer.not_found` lists the ones that weren't.
- A question that isn't answered within 60 seconds (`DRUG_RAG_REQUEST_DEADLINE_SECONDS`), retries included, is refused.
- It refuses when the passages don't answer the question, when the drug isn't one of the 50 (without calling Claude when the planner caught it), and when the question asks for advice about someone's own care.
- A boxed warning in the passages is mentioned first.
- Every answer, refused or not, ends with: "This comes from FDA prescribing labels and is not medical advice. Ask a doctor or pharmacist about your own care."

Question text isn't logged. How citations are built and checked: [architecture, answer](docs/architecture.md#5-answer).

### Running the API

`drug-rag serve` runs the async FastAPI app on `127.0.0.1:8000`:

| Endpoint | What it does |
|---|---|
| `POST /ask` | Body `{"question": "...", "drug": "Eliquis", "indication": "..."}` (`drug` and `indication` optional). Returns what `drug-rag ask` returns, told apart by `kind`: an `"answer"` (`text`, `sentences`, `citations`, `refused`, `searched_for`, `not_found`) or a `"clarification"` (`question`, `options`, each with the `drug` and `indication` to send back). An unknown drug is a 422. |
| `GET /labels` | The 50 labels by rank, with each one's pinned set ID and the version downloaded (null if none). |
| `GET /health` | `{"ok": true, "answers": true}`; `answers` is false when a key is missing, and `/ask` then returns 503. |

```bash
uv run drug-rag serve --port 8080
```

There is no authentication and every `/ask` makes paid Cohere and Anthropic calls, so the server listens only on this machine. Pass `--host 0.0.0.0` only behind something that adds auth and rate limits. Questions are capped at 2,000 characters and stay out of logs and traces. See [architecture, entry points](docs/architecture.md#6-entry-points-cli-and-api).

### Logs and tracing

Logs are structured (structlog) and go to stderr; `DRUG_RAG_LOGS_ARE_JSON=true` writes JSON lines. Logfire traces `ingest` (one span per label), `retrieve` (drug filter, candidates, chunk ids), `answer` (refused, sentences, citations), the model calls (the Anthropic answer call only with `DRUG_RAG_LOGS_PROMPTS=true`, since its spans hold the prompt) and DailyMed downloads.

- Traces leave your machine only when `DRUG_RAG_LOGFIRE_TOKEN` is set in `.env`.
- Question text and model prompts stay out of logs and traces unless `DRUG_RAG_LOGS_PROMPTS=true`. Spans record the question's length instead. See [architecture, tracing and privacy](docs/architecture.md#8-tracing-and-privacy).

### Evals

```bash
uv run drug-rag evals check                 # offline: every case loads and names a known drug
uv run drug-rag evals run --suite safety    # needs the index and DRUG_RAG_COHERE_API_KEY
uv run drug-rag evals run --suite answers   # also needs DRUG_RAG_ANTHROPIC_API_KEY
uv run drug-rag evals label                 # hand-label sampled answers for the faithfulness judge
```

Gates live in [`evals/thresholds.toml`](evals/thresholds.toml). The retrieval thresholds stay at 0 until a first baseline is measured. See [`evals/README.md`](evals/README.md) for every suite, dataset and the judge calibration steps, and [architecture, evals](docs/architecture.md#7-evals) for where each suite lives in the code.

## Testing and CI

Run the same checks as CI:

```bash
uv run pytest -q && uv run ty check && uv run ruff check . && uv run ruff format --check .
```

- **pytest, offline.** The [`tests/`](tests/) suite needs no network and no API keys. Fake models stand in for Claude and Cohere, and a free hashing embedder builds the test index. Golden parser tests on the real labels run in CI after downloading them from DailyMed, which needs no key.
- **Pydantic Evals.** Four suites in [`evals/`](evals/README.md):
  - *retrieval:* does the expected label section come back (hit rate, reciprocal rank)?
  - *safety:* for every boxed-warning question, does the boxed warning rank first? This gate is set to 100%.
  - *answers:* are citations real, are out-of-scope and personal-advice questions refused, are key facts mentioned, is the footer there?
  - *faithfulness:* an LLM judge checks that answers say only what their passages say. It only gates once it agrees with hand labels on 27 of 30, made with `drug-rag evals label` ([how calibration works](docs/architecture.md#calibrating-the-faithfulness-judge)).
- **CI.** [`checks.yml`](.github/workflows/checks.yml) runs pytest, ty, ruff, git-secrets, zizmor (a GitHub Actions security audit) and code-health on every pull request. [`evals.yml`](.github/workflows/evals.yml) runs the paid suites on pushes to `master`, nightly and by hand, only when the `evals` environment has the keys; until then it skips without spending anything. See [architecture, CI](docs/architecture.md#9-ci).

## Project layout

```
rag-drug-prescribing-info/
├── src/drug_rag/
│   ├── sources/        # labels.toml, DailyMed and openFDA clients, downloader, refresh
│   ├── parse/          # SPL XML section parser and chunker
│   ├── index/          # Cohere embedder and reranker, Chroma store, BM25 index, rank fusion, ingest, drug filter, retrieve
│   ├── answer/         # sentence-cited answers, citation checks (Answer, Citation, Answerer)
│   ├── evals/          # Pydantic Evals cases, evaluators, suites, labeling
│   ├── api.py          # FastAPI app
│   ├── cli.py          # the drug-rag command
│   └── wiring.py       # builds the real services for the CLI and API
├── tests/              # pytest, no network or keys
├── evals/              # datasets, thresholds.toml, how to run them
├── docs/               # architecture.md
├── data/manifest.json  # downloaded label versions (XML is gitignored)
├── top_50_drugs.md     # the 50 drugs ranked by 2024 sales, with indications
├── plan/, thoughts/    # notes on the removed PDF pipeline (historical)
└── chroma_db/          # local vector index, with the BM25 index in bm25/ (gitignored)
```

## Data sources

| Source | What it provides |
|--------|-----------------|
| [DailyMed (NIH/NLM)](https://dailymed.nlm.nih.gov/) | FDA-approved prescribing information, as SPL XML |
| [Drug Discovery Trends: 2024 blockbusters, top 50 by sales](https://www.drugdiscoverytrends.com/2024s-blockbusters-top-50-pharmaceuticals-by-sales/) | Full-year 2024 sales for 49 of the 50 |
| [Eli Lilly: full-year 2024 results](https://investor.lilly.com/node/51906) | Zepbound's 2024 sales |
| [Xtalks: Top 50 Best-Selling Drugs to Watch in 2025](https://xtalks.com/top-50-best-selling-drugs-to-watch-in-2025-insights-from-2024-sales-data-4343/) | Drug indications and therapeutic areas |

The drug list and sales come from 2024 reporting, collected February 2026. Sales and rank decide which drugs are included and never go into the index. Label versions are whatever `drug-rag download` fetched; see `data/manifest.json`.

## License

The code is [MIT](LICENSE). FDA label content comes from DailyMed and keeps its own terms.
