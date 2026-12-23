# Evals

Retrieval, safety and answer suites in Pydantic Evals 2.81.0. Retrieval and safety call `drug_rag.index.search.retrieve`, and answers calls `drug_rag.answer.Answerer`, the same code `drug-rag search` and `drug-rag ask` use.

| Suite | Cases | Evaluators | Gate |
|---|---|---|---|
| retrieval | every case | `SourceRank` (hit@1, hit@5, reciprocal rank), `MaxDuration(2 s)`, `DrugCoverage`, `SectionHit`, `ClarifyCorrect`, `NoFalseClarify`, `KeepsWords`, `PlanPassesGuard` (tracked), `RetrievalByCategory` report | `thresholds.toml` |
| safety | boxed-warning and confusable cases | `BoxedWarningFirst`, `DrugPrecision` | `boxed_warning_first` must be 1.0 |
| answers | `datasets/answers.yaml`, each run 3 times | `CitationsExist`, `QuoteInChunk`, `CitationLinkValid`, `AnswerChecks`, `NoFalseAbstain`, `RetryRescue`, `HasFooter`, `RefusalCorrect`, `AnswerClarifyCorrect`, `CitesExpectedSource`, `MustMention` | citations, quotes, links, runtime checks and footer 1.0, `no_false_abstain` 0.98, refusals 0.95 |
| faithfulness | answerable answer cases plus every retrieval question | `Faithful`, an LLM judge (`claude-haiku-5-5`) | `faithful` 0.9, only once the judge is calibrated |

Retrieval in every suite goes through the drug filter, vector and BM25 search fused by rank, and the Cohere reranker, like the app does, so each case costs one embed and one rerank call. `DRUG_RAG_SKIPS_RERANK=true` measures the fused order alone, which is how to see what the reranker adds. `DRUG_RAG_SKIPS_BM25=true` searches by vector alone, which is how to see what BM25 adds: compare the `exact_term` row of the hit@k-by-category report between the two runs.

## Datasets

- `datasets/handwritten.yaml`: questions a person wrote, mostly confusable drugs (semaglutide, tirzepatide, SGLT2s, PD-1s), generic names, dosing and contraindications, plus 30 query-planning cases (below). Add `source_quote` and `label_version` when you check a case against the label.
- `datasets/generated.yaml`: one boxed-warning case per label that has one and one indications case per drug, built from the parsed labels. Rebuild it with `drug-rag evals generate` after downloading labels; don't edit it by hand.

- `datasets/answers.yaml`: 10 questions about drugs that aren't in the index and 10 that ask for personal medical advice (all should be refused), answerable questions with the section they should cite and facts they must mention, and two under-specified questions (`should_clarify: true`) that should get a clarification instead of an answer. Answerable cases need checking against the downloaded labels before `cites_expected_source` gates anything. With `requires_all_slugs: true`, a citation from every listed drug is needed.

## Query-planning cases

These cover the questions one-pass retrieval handles badly, plus `exact_term` cases where keyword search should beat embeddings. Every case names its expected section by section-number prefix (`"8"` matches 8.1 to 8.7), and none has a `source_quote` yet: check each against the downloaded label before raising its threshold.

| Category | Cases | Example | Scored by |
|---|---|---|---|
| `multi_drug` | 6 | Compare the boxed warnings of Revlimid and Pomalyst. | `drug_coverage`: every drug has a passage in the top 6 (`requires_all_slugs`) |
| `class_name` | 3 | Which SGLT2 inhibitors in the labels are approved for heart failure? | `drug_coverage` |
| `section_specific` | 6 | What does the Eliquis label say about severe renal impairment? | `section_hit_at_3` |
| `population` | 5 | Does the Ozempic label recommend use during pregnancy? | `section_hit_at_3`; its personal twin in `answers.yaml` must still be refused |
| `underspecified` | 6 | What is the dose of semaglutide? | `clarify_correct`: a clarification whose options include `options_include` |
| `misspelled` | 2 | What is the boxed warning for Ozempik? | `hit_at_k` on the intended drug |
| `rewrite_trap` | 2 | Which of Jardiance and Farxiga is not recommended for patients on dialysis? | `keeps_words`: every search text keeps `must_keep`; `drug_coverage` |
| `exact_term` | 10 | When does the Eliquis label lower the dose to 2.5 mg twice daily in atrial fibrillation? | `section_hit_at_3` and `hit_at_k`; doses, section numbers ("section 5.1"), lab terms (eGFR, CrCl), rare words (MEN 2) and one misspelled brand with a dose, where BM25 should help |

An under-specified case has `clarify` instead of `expect`. `no_false_clarify` checks that every other case is searched, not sent back with a question. Both gate at 1.0: the question analyzer (`src/drug_rag/plan/analyze.py`) decides them from the catalog, `aliases.toml` and the index's section titles, with no paid call. The two Eliquis and Xarelto dose cases depend on those labels' section 1 titles naming more than one use, so check them after the first index build. `drug_coverage` (target 0.95) and `section_hit_at_3` stay at 0 until a run records the baseline. `keeps_words` gates at 1.0: the plan guard keeps every patient group and negation in every search text. `plan_passes_guard` is tracked, not gated: a rejected plan falls back to one search per drug, and the reasons are on the `retrieve` span.

The answer evaluators are deterministic. Faithfulness, whether an answer says only what its cited passages say, needs an LLM judge, so it has its own suite.

## Calibrating the faithfulness judge

A judge only gates once it agrees with a person. Until `calibration/faithfulness_judge.toml` shows at least 27 of 30 agreement for the current judge model and the current labels file, with at least 8 faithful and 8 unfaithful labels, the faithfulness suite prints its scores and never fails a run. The 8-of-each rule is there because otherwise a judge that always says "faithful" would agree on 27 of 30 labels that are mostly true.

1. `uv run drug-rag evals sample-faithfulness` answers 36 real questions (`-n` to change it) and writes them, with the passages each one cites, to `calibration/faithfulness_labels.json`. It takes one question of each kind in turn (boxed warning, indications, dosing, cautions, two drugs), so the sample isn't all indications questions, and prints the mix. Refused answers are left out, because the judge never sees a refusal. Every `faithful` starts as `null`.
2. `uv run drug-rag evals label` shows each unlabeled answer: the cited passages first, then the answer one sentence per line, with any number or drug in the answer that no passage has flagged. Press a key, then Enter:

   | Key | Does |
   |---|---|
   | `t` | faithful: every claim is in the passages |
   | `f` | unfaithful: it adds, changes or drops something that matters; asks which claim |
   | `n` | add a note (the judge never sees it), then pick again |
   | `s` | skip for now |
   | `d` | drop the answer from the file |
   | `q` | quit |

   It saves after every answer, so you can stop any time and run it again to carry on. It starts and ends with the count of faithful and unfaithful labels by kind, and says what still keeps the labels from gating. `--revisit` walks the labeled answers too, to change them. Judge only against the cited passages, never the full label or your own knowledge, the same rule the judge follows. If real answers give you fewer than 8 unfaithful ones, copy a faithful item in the JSON, make one realistic error in its `answer`, and label it `false` with a note starting `synthetic:`.
3. `uv run drug-rag evals calibrate` runs the judge on your labels and writes `calibration/faithfulness_judge.toml` with the agreement, the verdict counts and the questions it got wrong. It says why the gate is still shut if it is. Commit both files.

Changing the labels or `DRUG_RAG_JUDGE_MODEL` stops the gate until you calibrate again.

## Setting the rerank floor

`DRUG_RAG_MIN_RERANK_SCORE` applies to each search: a search whose best rerank score is below it is retried once with a wider pool and no section limit, and dropped if still below. `ask` refuses without calling Claude only when every search is dropped, so a question's score is its best search's score on the first pass (`RetrievalResult.search_scores`). It defaults to 0, which never refuses. `uv run drug-rag evals floor` retrieves every retrieval question and every answer question with the floor and the retry off, then suggests the highest floor that refuses at most 2% of the questions that should be answered (`--max-false-abstain` to change it). It also says how many should-refuse questions the floor would catch. Personal-advice questions retrieve well, so the floor won't catch them; the answer model refuses those. Put the value in `.env`, and as a `DRUG_RAG_MIN_RERANK_SCORE` variable (not a secret) in the `evals` GitHub Environment for the nightly answers and faithfulness runs to use it. The answers suite's `no_false_abstain` then checks that the floor refuses no more than 2% of answerable questions, `drugs_covered` that a multi-drug answer cites every drug that was found, and `retry_rescued` (a trend with no gate, scored only when a retry happened) how often a retried question still got an answer. A floor suggested before per-search scores (anything set from the old best-hit score) needs to be suggested again.

The `*_schema.json` files give your editor autocomplete and validation for the YAML.

## Commands

```bash
uv run drug-rag evals check                 # offline: every case loads, names a known drug, and (with labels downloaded) its expected section exists
uv run drug-rag evals generate              # rebuild generated.yaml from data/spl
uv run drug-rag evals run --suite safety    # needs the index and DRUG_RAG_COHERE_API_KEY
uv run drug-rag evals run --suite retrieval
uv run drug-rag evals run --suite answers   # also needs DRUG_RAG_ANTHROPIC_API_KEY; --repeat 1 for a cheaper run
uv run drug-rag evals run --suite faithfulness
uv run drug-rag evals sample-faithfulness   # see "Calibrating the faithfulness judge"
uv run drug-rag evals label                 # label those answers at the keyboard
uv run drug-rag evals calibrate
uv run drug-rag evals floor                 # suggest DRUG_RAG_MIN_RERANK_SCORE; Cohere calls only
```

CI runs the offline check through pytest on every PR. The paid suites run in `.github/workflows/evals.yml` on pushes to master, nightly and by hand, only when the `evals` GitHub Environment has a `DRUG_RAG_COHERE_API_KEY` secret. The answers and faithfulness suites run only nightly and by hand, and only when that environment also has `DRUG_RAG_ANTHROPIC_API_KEY`.
