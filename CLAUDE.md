# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RAG (Retrieval-Augmented Generation) dataset of FDA-approved prescribing information for the top 50 best-selling drugs in the United States. The PDFs in `prescribing_info/` are the primary data assets; everything else supports collecting and working with them.

## Key Commands

```bash
# Labels: pinned set IDs in src/drug_rag/sources/labels.toml
uv run drug-rag resolve           # suggest set IDs for unpinned labels
uv run drug-rag download          # SPL XML to data/spl/, versions in data/manifest.json
uv run drug-rag ingest --dry-run  # parse + chunk, no cost; drop --dry-run to embed (needs DRUG_RAG_COHERE_API_KEY in .env)
uv run drug-rag search "question" --drug Eliquis
uv run drug-rag ask "question"    # needs DRUG_RAG_COHERE_API_KEY and DRUG_RAG_ANTHROPIC_API_KEY
uv run drug-rag evals check       # offline eval dataset check; `evals run --suite safety` needs the index + key

# Checks (same as CI)
uv run pytest -q && uv run ty check && uv run ruff check . && uv run ruff format --check .

# Manage dependencies
uv add <package>
uv sync
```

## Important: Package Management

- NEVER modify pyproject.toml to add new dependencies to a project.
- **Always use `uv add <package>`** to add new dependencies instead. This ensures you get the latest compatible versions.
- Run `date -Iseconds` to check the current date before suggesting Python packages or versions.
- Do not assume package versions do not exist based on training data—always verify against `uv.lock` and `pyproject.toml` in the repository, which reflect actually working versions.


## Architecture

- **`prescribing_info/`** — 50 FDA prescribing information PDFs (~78 MB), one per drug, named `{brand}_prescribing_info.pdf`
- **`top_50_drugs.md`** — Reference table mapping rank, brand/generic names, manufacturers, sales figures, and indications
- **`src/drug_rag/sources/`** — `labels.toml` (reviewed DailyMed set IDs), an async httpx2 DailyMed client, the downloader that writes SPL XML plus `data/manifest.json`, and `refresh.py` (`check_freshness` against a `VersionSource`: DailyMed, or `OpenFdaClient` in `openfda.py` when `DRUG_RAG_USES_OPENFDA_SOURCE=true`).
- **`src/drug_rag/parse/`** — `spl.py` parses SPL XML by LOINC section code (boxed warning, Highlights and Recent Major Changes kept as their own sections); `chunk.py` turns sections into chunks with a `Brand (generic) > section > subsection` header, splitting only above ~1,500 tokens and never inside a table.
- **`src/drug_rag/index/`** — `Embedder` and `VectorStore` Protocols with Cohere (`embed.py`) and Chroma (`store.py`) implementations, `ingest.py` (skip unchanged labels, drop old versions, completeness check) `drugs.py` (`DrugMatcher`: which indexed drugs a question names), `rerank.py` (`Reranker` Protocol, `CohereReranker`) and `search.py` (`retrieve`: drug filter, vector search for candidates, rerank to k). `HashingEmbedder` is the free offline embedder for tests.
- **`src/drug_rag/wiring.py`** — builds the real Cohere, Chroma, retriever and answerer objects from settings; the CLI and the API both use it, so they behave the same.
- **`src/drug_rag/api.py`** — FastAPI app: `create_app(ask=..., catalog=..., manifest_path=...)` takes its dependencies (tests pass fakes through httpx2's `ASGITransport`), `build_app(settings)` wires the real ones and turns `/ask` off with a 503 when a key is missing. Run with `drug-rag serve`.
- **`src/drug_rag/tracing.py`** — Logfire setup (exports only with `DRUG_RAG_LOGFIRE_TOKEN`) and `question_attrs()`, which leaves question text out of spans unless `DRUG_RAG_LOGS_PROMPTS=true`. Never put question text in a log or span any other way.
- **`src/drug_rag/answer/`** — `Answerer`: retrieve, then a pydantic-ai agent returns a `Draft` with numbered citations; invented citations are dropped, no valid citation means a refusal, and `FOOTER` is always appended. Tests drive it with `FunctionModel`, never a real model.
- **`src/drug_rag/evals/` and `evals/`** — Pydantic Evals retrieval and safety suites: case models, evaluators (`SourceRank`, `DrugPrecision`, `BoxedWarningFirst`, `RetrievalByCategory`; answers: `CitationsExist`, `CitesExpectedSource`, `RefusalCorrect`, `MustMention`, `HasFooter`; faithfulness: `Faithful` LLM judge in `faithfulness.py`, gated only by a calibration in `evals/calibration/`), datasets in `evals/datasets/*.yaml`, gates in `evals/thresholds.toml`. See `evals/README.md`.
- **`tests/`** — pytest suite for `drug_rag`; no network or API keys needed.

## Data Sources

- Drug rankings/sales: Drug Discovery Trends (H1 2025 + 2024 annual)
- Drug indications: Xtalks
- Prescribing info PDFs: DailyMed (NIH/NLM)
