# Changelog

All notable changes to this project will be documented in this file.

---

## [0.2.0] — unreleased

### Breaking

- `top_50_drugs.md` ranks all 50 drugs by full-year 2024 sales; it mixed H1 2025 sales for ranks 1-20 with 2024 sales for 21-50, and listed Ocrevus twice. Ranks in `labels.toml` follow it, so `GET /labels` and `data/manifest.json` order changes.
- The 50 PDFs in `prescribing_info/` (78 MB) are removed from the repo; get labels with `drug-rag download`. History was not rewritten, so old commits still have them. For a smaller clone use `git clone --filter=blob:none`.
- The PDF pipeline (`packages/parser-v1`, LlamaIndex, `ingest_pdfs.py`, `query.py`) is gone. Labels come from DailyMed SPL XML and are indexed with `drug-rag ingest`; search with `drug-rag search`.
- The Cohere key is now `DRUG_RAG_COHERE_API_KEY` (was `COHERE_API_KEY`), read from `.env`.
- `Question.brand` is now `Question.drug` and takes a brand or a generic; `search --brand` is now `search --drug`. An unknown drug is an error.
- `VectorStore.query` filters by `slugs` instead of `brand`, and the `search()` helper is gone; use `retrieve()`.
- Retrieval reranks with Cohere `rerank-v5.0-fast` by default, which costs a call per question. Set `DRUG_RAG_SKIPS_RERANK=true` to skip it.
- `Answerer.answer()` returns an `Answered` with the retrieved and cited chunks; calling the `Answerer` still returns the `Answer`.
- `RetrievedChunk` now carries the chunk text, and eval `ExpectedSource` matching goes through `matches_section`.
- The default embedding model is `embed-v5.0-pro` (was `embed-v4.0`), so an old `chroma_db/` must be rebuilt: `drug-rag ingest --rebuild`.
- Faithfulness labels: each item in `evals/calibration/faithfulness_labels.json` now needs `case` and `kind`, so a labels file from before won't load; sample it again. `to_label()` takes the eval `Case` instead of the `Question`.
- `drug-rag evals sample-faithfulness` takes questions one kind at a time (boxed warning, indications, dosing, cautions, two drugs), shuffled by `--seed`, instead of the first answers in file order, and collects 36 by default (was 30).
- The faithfulness gate also needs at least 8 faithful and 8 unfaithful labels. `faithfulness_judge.toml` gains `labeled_faithful` and `labeled_unfaithful`, so a file from before won't load; run `drug-rag evals calibrate` again.
- Retrieval is hybrid: every search takes 30 candidates from vector search and 30 from BM25 and fuses them by reciprocal rank (k = 60) into the 30 the reranker sees, so search results change. Run `drug-rag evals floor` again before setting `DRUG_RAG_MIN_RERANK_SCORE`, since each search's best rerank score is now taken over different candidates. `DRUG_RAG_SKIPS_BM25=true` searches by vector alone.
- `search`, `ask` and `serve` need the BM25 index and stop with `KeywordIndexMissingError` without it; run `drug-rag ingest` once (free when no label changed). There is no silent vector-only fallback.
- `RetrievedChunk.distance` is `None` for a chunk only BM25 found, and `RetrievedChunk` gains a required `fused_score` and an optional `keyword_score`. Without a reranker, hits are ordered by `fused_score` instead of `distance`. `retrieve()` takes `keyword` and `fuser`.
- Eval `Category` gains `exact_term`, which `section_hit_at_3` scores; `handwritten_schema.json` changes to match.
- `drug-rag ingest` now also builds a BM25 keyword index in `chroma_db/bm25/`, and its completeness check fails until that index matches Chroma. Run `drug-rag ingest` once on an existing index; unchanged labels aren't embedded again, so it costs nothing. `check_completeness` takes `keyword_dir`, and the `VectorStore` Protocol gains `chunks()`.

### New

- Hybrid retrieval: BM25 and vector candidates fused by reciprocal rank before the Cohere rerank (`src/drug_rag/index/fuse.py`, `Fuser` Protocol). `drug-rag search` shows whether vector search, BM25 or both found each chunk.
- 10 `exact_term` retrieval eval cases (doses, section numbers, lab terms, a rare word, a misspelled brand with a dose) for measuring what BM25 adds against `DRUG_RAG_SKIPS_BM25=true`.
- BM25 keyword index (bm25s 0.3.17) built at ingest from the Chroma chunks, with a tokenizer that keeps doses, units and section numbers whole. See `src/drug_rag/index/keyword.py`.
- `docs/architecture.md`: the pipeline with mermaid diagrams and `file::line` references.
- `.claude/settings.local.json` files are no longer tracked; each machine keeps its own.

- `drug-rag serve`: an async FastAPI app with `POST /ask`, `GET /labels` and `GET /health`, on 127.0.0.1 by default.
- An empty key in `.env` (`DRUG_RAG_COHERE_API_KEY=`) now counts as unset instead of an empty key.
- `drug-rag refresh` lists labels with a newer published version (or never downloaded); `--apply` downloads and re-embeds only those. Versions come from DailyMed, or openFDA with `DRUG_RAG_USES_OPENFDA_SOURCE=true`.

- Logfire tracing for ingest, retrieval, answers, model calls and downloads, sent only when `DRUG_RAG_LOGFIRE_TOKEN` is set. Question text stays out of logs and traces unless `DRUG_RAG_LOGS_PROMPTS=true`.

- Retrieval only searches the labels of the drugs a question names (brand, generic or ingredient), then reranks 30 candidates down to the top 5.

- `drug-rag ask`: answers from retrieved passages only, with citations to label sections, refusals for out-of-scope or personal-advice questions and a not-medical-advice footer. Needs `DRUG_RAG_ANTHROPIC_API_KEY`.
- Answers eval suite (`drug-rag evals run --suite answers`).
- Faithfulness eval suite with an LLM judge (`claude-haiku-5-5`), plus `drug-rag evals sample-faithfulness` and `drug-rag evals calibrate`. It gates only after the judge agrees with hand labels on 27 of 30.
- `drug-rag evals label`: label the sampled answers at the keyboard, with the cited passages shown first, unsupported numbers and drugs flagged, a save after every answer and the faithful/unfaithful count by kind.

## [0.1.0] — 2026-02-20

### New Features

- **PDF Ingestion Pipeline**: Ingest FDA prescribing information PDFs into a ChromaDB vector store with `scripts/ingest_pdfs.py`. Supports structured section-level chunking for higher-quality retrieval.
- **RAG Query Interface**: Query the vector store with natural language using `scripts/query.py`. Returns relevant prescribing information passages with source attribution.
- **PDF Section Parser**: Automatically detects and extracts standard FDA label sections (Indications, Dosage, Warnings, etc.) from prescribing information PDFs.
- **Drug Metadata Extraction**: Extracts structured metadata (brand name, generic name, manufacturer, drug class) from PDF filenames and content for richer search context.

### Improvements

- Added `chroma_db/` and `.env` to `.gitignore` to keep vector database files and secrets out of version control.
- Added package management guidelines to `CLAUDE.md` to ensure reproducible dependency installation via `uv add`.
- Updated `README.md` with project overview, architecture description, and usage instructions.

---

## [0.1.0] — 2026-02-20 — Initial Release

### New Features

- **50 FDA Prescribing Information PDFs**: Downloaded from DailyMed (NIH/NLM) for the top 50 best-selling drugs in the US (~78 MB).
- **Download Scripts**: `scripts/download_prescribing_info.py` (drugs 1–20) and `scripts/download_remaining.py` (drugs 21–50) fetch PDFs via the DailyMed REST API with automatic fallback to XML.
- **Drug Reference Table**: `top_50_drugs.md` maps rank, brand/generic names, manufacturers, sales figures, and indications for all 50 drugs.
- **Project Scaffolding**: Full `uv`-managed Python project with `pyproject.toml`, Claude Code tooling (commands, agents, skills), and CI-ready structure.
