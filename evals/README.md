# Evals

Retrieval, safety and answer suites in Pydantic Evals 2.81.0. Retrieval and safety call `drug_rag.index.search.retrieve`, and answers calls `drug_rag.answer.Answerer`, the same code `drug-rag search` and `drug-rag ask` use.

| Suite | Cases | Evaluators | Gate |
|---|---|---|---|
| retrieval | every case | `SourceRank` (hit@1, hit@5, reciprocal rank), `MaxDuration(2 s)`, `RetrievalByCategory` report | `thresholds.toml` |
| safety | boxed-warning and confusable cases | `BoxedWarningFirst`, `DrugPrecision` | `boxed_warning_first` must be 1.0 |
| answers | `datasets/answers.yaml`, each run 3 times | `CitationsExist`, `HasFooter`, `RefusalCorrect`, `CitesExpectedSource`, `MustMention` | citations and footer 1.0, refusals 0.95 |
| faithfulness | answerable answer cases plus every retrieval question | `Faithful`, an LLM judge (`claude-haiku-5-5`) | `faithful` 0.9, only once the judge is calibrated |

Retrieval in every suite goes through the drug filter and the Cohere reranker, like the app does, so each case costs one embed and one rerank call. `DRUG_RAG_SKIPS_RERANK=true` measures vector order alone, which is how to see what the reranker adds.

## Datasets

- `datasets/handwritten.yaml`: questions a person wrote and checked, mostly confusable drugs (semaglutide, tirzepatide, SGLT2s, PD-1s), generic names, dosing and contraindications. Add `source_quote` and `label_version` when you check a case against the label.
- `datasets/generated.yaml`: one boxed-warning case per label that has one and one indications case per drug, built from the parsed labels. Rebuild it with `drug-rag evals generate` after downloading labels; don't edit it by hand.

- `datasets/answers.yaml`: 10 questions about drugs that aren't in the index and 10 that ask for personal medical advice (all should be refused), plus answerable questions with the section they should cite and facts they must mention. Answerable cases need checking against the downloaded labels before `cites_expected_source` gates anything.

The answer evaluators are deterministic. Faithfulness, whether an answer says only what its cited passages say, needs an LLM judge, so it has its own suite.

## Calibrating the faithfulness judge

A judge only gates once it agrees with a person. Until `calibration/faithfulness_judge.toml` shows at least 27 of 30 agreement for the current judge model and the current labels file, the faithfulness suite prints its scores and never fails a run.

1. `uv run drug-rag evals sample-faithfulness` answers 30 real questions and writes them, with the passages each one cites, to `calibration/faithfulness_labels.json`. Every `faithful` starts as `null`.
2. Read each answer against its passages. Set `faithful` to `true` when every claim is in the passages, or `false` when it adds, changes or drops something that matters, and add a `note` if it helps. Aim for some of each.
3. `uv run drug-rag evals calibrate` runs the judge on your labels and writes `calibration/faithfulness_judge.toml` with the agreement and the questions it got wrong. Commit both files.

Changing the labels or `DRUG_RAG_JUDGE_MODEL` stops the gate until you calibrate again.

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
uv run drug-rag evals calibrate
```

CI runs the offline check through pytest on every PR. The paid suites run in `.github/workflows/evals.yml` on pushes to master, nightly and by hand, only when the `evals` GitHub Environment has a `DRUG_RAG_COHERE_API_KEY` secret. The answers and faithfulness suites run only nightly and by hand, and only when that environment also has `DRUG_RAG_ANTHROPIC_API_KEY`.
