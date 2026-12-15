# Evals

Retrieval and safety suites in Pydantic Evals 2.81.0. Both call `drug_rag.index.search.retrieve`, the same function the app uses.

| Suite | Cases | Evaluators | Gate |
|---|---|---|---|
| retrieval | every case | `SourceRank` (hit@1, hit@5, reciprocal rank), `MaxDuration(2 s)`, `RetrievalByCategory` report | `thresholds.toml` |
| safety | boxed-warning and confusable cases | `BoxedWarningFirst`, `DrugPrecision` | `boxed_warning_first` must be 1.0 |

## Datasets

- `datasets/handwritten.yaml`: questions a person wrote and checked, mostly confusable drugs (semaglutide, tirzepatide, SGLT2s, PD-1s), generic names, dosing and contraindications. Add `source_quote` and `label_version` when you check a case against the label.
- `datasets/generated.yaml`: one boxed-warning case per label that has one and one indications case per drug, built from the parsed labels. Rebuild it with `drug-rag evals generate` after downloading labels; don't edit it by hand.

The `*_schema.json` files give your editor autocomplete and validation for the YAML.

## Commands

```bash
uv run drug-rag evals check                 # offline: every case loads, names a known drug, and (with labels downloaded) its expected section exists
uv run drug-rag evals generate              # rebuild generated.yaml from data/spl
uv run drug-rag evals run --suite safety    # needs the index and DRUG_RAG_COHERE_API_KEY
uv run drug-rag evals run --suite retrieval
```

CI runs the offline check through pytest on every PR. The paid suites run in `.github/workflows/evals.yml` on pushes to master, nightly and by hand, only when the `evals` GitHub Environment has a `DRUG_RAG_COHERE_API_KEY` secret.
