# Evals

Retrieval, safety and answer suites in Pydantic Evals 2.81.0. Retrieval and safety call `drug_rag.index.search.retrieve`, and answers calls `drug_rag.answer.Answerer`, the same code `drug-rag search` and `drug-rag ask` use.

| Suite | Cases | Evaluators | Gate |
|---|---|---|---|
| retrieval | every case | `SourceRank` (hit@1, hit@5, reciprocal rank), `MaxDuration(2 s)`, `RetrievalByCategory` report | `thresholds.toml` |
| safety | boxed-warning and confusable cases | `BoxedWarningFirst`, `DrugPrecision` | `boxed_warning_first` must be 1.0 |
| answers | `datasets/answers.yaml`, each run 3 times | `CitationsExist`, `HasFooter`, `RefusalCorrect`, `CitesExpectedSource`, `MustMention` | citations and footer 1.0, refusals 0.95 |

## Datasets

- `datasets/handwritten.yaml`: questions a person wrote and checked, mostly confusable drugs (semaglutide, tirzepatide, SGLT2s, PD-1s), generic names, dosing and contraindications. Add `source_quote` and `label_version` when you check a case against the label.
- `datasets/generated.yaml`: one boxed-warning case per label that has one and one indications case per drug, built from the parsed labels. Rebuild it with `drug-rag evals generate` after downloading labels; don't edit it by hand.

- `datasets/answers.yaml`: 10 questions about drugs that aren't in the index and 10 that ask for personal medical advice (all should be refused), plus answerable questions with the section they should cite and facts they must mention. Answerable cases need checking against the downloaded labels before `cites_expected_source` gates anything.

The answer evaluators are deterministic. Faithfulness (whether the answer says only what the cited passages say) needs an LLM judge and comes in a later change.

The `*_schema.json` files give your editor autocomplete and validation for the YAML.

## Commands

```bash
uv run drug-rag evals check                 # offline: every case loads, names a known drug, and (with labels downloaded) its expected section exists
uv run drug-rag evals generate              # rebuild generated.yaml from data/spl
uv run drug-rag evals run --suite safety    # needs the index and DRUG_RAG_COHERE_API_KEY
uv run drug-rag evals run --suite retrieval
uv run drug-rag evals run --suite answers   # also needs DRUG_RAG_ANTHROPIC_API_KEY; --repeat 1 for a cheaper run
```

CI runs the offline check through pytest on every PR. The paid suites run in `.github/workflows/evals.yml` on pushes to master, nightly and by hand, only when the `evals` GitHub Environment has a `DRUG_RAG_COHERE_API_KEY` secret. The answers suite runs only nightly and by hand, and only when that environment also has `DRUG_RAG_ANTHROPIC_API_KEY`.
