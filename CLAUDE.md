# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RAG (Retrieval-Augmented Generation) dataset of FDA-approved prescribing information for 50 of the best-selling drugs (by 2024 sales) with US labels. Labels are downloaded from DailyMed as SPL XML (`drug-rag download`, pinned set IDs in `src/drug_rag/sources/labels.toml`); the repo holds no label files. Don't add PDFs or downloaded XML to git.

## Key Commands

```bash
# Labels: pinned set IDs in src/drug_rag/sources/labels.toml
uv run drug-rag resolve           # suggest set IDs for unpinned labels
uv run drug-rag download          # SPL XML to data/spl/, versions in data/manifest.json
uv run drug-rag refresh           # labels with a newer version; --apply downloads and re-embeds them
uv run drug-rag ingest --dry-run  # parse + chunk, no cost; drop --dry-run to embed (needs DRUG_RAG_COHERE_API_KEY in .env)
uv run drug-rag search "question" --drug Eliquis
uv run drug-rag ask "question"    # needs DRUG_RAG_COHERE_API_KEY and DRUG_RAG_ANTHROPIC_API_KEY
uv run drug-rag serve             # FastAPI on 127.0.0.1:8000: POST /ask, GET /labels, GET /health
uv run drug-rag evals check       # offline eval dataset check; `evals run --suite safety` needs the index + key
uv run drug-rag evals label       # hand-label faithfulness answers from `evals sample-faithfulness`, then `evals calibrate`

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

See `docs/architecture.md` for the pipeline with diagrams and `file::line` references. `plan/` and `thoughts/` describe the removed PDF pipeline and are historical only; don't follow their paths or commands.


- **`top_50_drugs.md`** — reference table of the 50 drugs ranked by full-year 2024 sales, with brand/generic names, makers and indications. Keep sales and rank out of chunks and their metadata.
- **`src/drug_rag/sources/`** — `labels.toml` (reviewed DailyMed set IDs), an async httpx2 DailyMed client, the downloader that writes SPL XML plus `data/manifest.json`, and `refresh.py` (`check_freshness` against a `VersionSource`: DailyMed, or `OpenFdaClient` in `openfda.py` when `DRUG_RAG_USES_OPENFDA_SOURCE=true`).
- **`src/drug_rag/parse/`** — `spl.py` parses SPL XML by LOINC section code (boxed warning, Highlights and Recent Major Changes kept as their own sections); `chunk.py` turns sections into chunks with a `Brand (generic) > section > subsection` header, splitting only above ~1,500 tokens and never inside a table.
- **`src/drug_rag/index/`** — `Embedder` and `VectorStore` Protocols with Cohere (`embed.py`) and Chroma (`store.py`) implementations, `ingest.py` (skip unchanged labels, drop old versions, completeness check) `drugs.py` (`DrugMatcher`: which indexed drugs a question names), `keyword.py` (`KeywordIndex` Protocol, `Bm25Index` on bm25s, rebuilt from the Chroma chunks at the end of every ingest and saved in `chroma_db/bm25/`), `fuse.py` (`Fuser` Protocol, `ReciprocalRankFusion`), `rerank.py` (`Reranker` Protocol, `CohereReranker`) and `search.py` (`retrieve`: analyze the question, plan its searches, one embed call, vector + BM25 candidates fused by rank and a rerank per search, merge with a per-drug quota). `DRUG_RAG_SKIPS_BM25=true` searches by vector alone. `HashingEmbedder` is the free offline embedder for tests.
- **`src/drug_rag/plan/`** — `Analyzer` reads a question before search: drugs and drug classes (`aliases.toml`), one-letter brand misspellings, sections the words point at, and a `Clarification` when a dose question needs a product or an indication. It only resolves what the question says; it never rewrites it. `searches.py` turns a question into searches (one per drug for two to six labels); `planner.py` is the `Planner` Protocol and `HaikuPlanner` (pydantic-ai, claude-haiku-5-5) for multi-drug, class and no-drug questions; `guard.py` (`check_plan`) rejects a plan that adds a drug, number, word or patient group or drops a negation, and the per-drug searches run instead. Tests use `ScriptedPlanner` from `tests/fakes.py`. `DRUG_RAG_SKIPS_QUERY_PLANNING=true` leaves the plain drug filter.
- **`src/drug_rag/wiring.py`** — builds the real Cohere, Chroma, retriever and answerer objects from settings; the CLI and the API both use it, so they behave the same.
- **`src/drug_rag/api.py`** — FastAPI app: `create_app(ask=..., catalog=..., manifest_path=...)` takes its dependencies (tests pass fakes through httpx2's `ASGITransport`), `build_app(settings)` wires the real ones and turns `/ask` off with a 503 when a key is missing. Run with `drug-rag serve`.
- **`src/drug_rag/tracing.py`** — Logfire setup (exports only with `DRUG_RAG_LOGFIRE_TOKEN`) and `question_attrs()`, which leaves question text out of spans unless `DRUG_RAG_LOGS_PROMPTS=true`. Never put question text in a log or span any other way.
- **`src/drug_rag/answer/`** — `Answerer`: retrieve, send each chunk as an Anthropic search result (one text block per paragraph), parse the `STATUS:` line and per-sentence citations, take quotes from what was sent, and always append `FOOTER`. No sentence citation means a refusal. `checks.py` then checks every sentence's numbers and drug names against what it cites and that a retrieved boxed warning is cited; a failing answer is retried once with the problems, then refused; a multi-drug answer must cite every drug in `RetrievalResult.must_cite`, and gets a code-written "couldn't find" line for each of `not_found`. Retrieval applies `DRUG_RAG_MIN_RERANK_SCORE` per search with one wider retry; when it abstains (every search weak), the question is refused before the model is called. `DRUG_RAG_REQUEST_DEADLINE_SECONDS` bounds the whole request. `CitingModel` is the seam; tests use `ScriptedModel` from `tests/fakes.py`, never a real model.
- **`src/drug_rag/evals/` and `evals/`** — Pydantic Evals retrieval and safety suites: case models, evaluators (`SourceRank`, `DrugPrecision`, `BoxedWarningFirst`, `RetrievalByCategory`, `DrugCoverage`, `SectionHit`, `ClarifyCorrect`, `NoFalseClarify`, `KeepsWords`, `PlanPassesGuard`; answers: `CitationsExist`, `AnswerChecks`, `NoFalseAbstain`, `RetryRescue`, `CitesExpectedSource`, `RefusalCorrect`, `MustMention`, `HasFooter`; faithfulness: `Faithful` LLM judge in `faithfulness.py`, gated only by a calibration in `evals/calibration/`), datasets in `evals/datasets/*.yaml`, gates in `evals/thresholds.toml`. See `evals/README.md`.
- **`tests/`** — pytest suite for `drug_rag`; no network or API keys needed.

## Data Sources

- Drug rankings/sales: Drug Discovery Trends 2024 annual (Zepbound from Eli Lilly's 2024 results)
- Drug indications: Xtalks
- Prescribing information: DailyMed (NIH/NLM) SPL XML; versions from DailyMed or openFDA
