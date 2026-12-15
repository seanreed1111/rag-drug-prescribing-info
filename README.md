# Drug Prescribing Information Dataset

A collection of FDA-approved prescribing information (package inserts) for 50 of the best-selling drugs (by 2024 sales) with US labels, intended for use in retrieval-augmented generation (RAG) experiments.

## Directory Structure

```
drug-prescribing-info/
├── README.md                  # This file
├── top_50_drugs.md            # Ranked list of the top 50 drugs with sales data and indications
├── pyproject.toml             # drug-rag project (uv + hatchling)
├── chroma_db/                 # ChromaDB vector store (local, gitignored)
├── data/                      # SPL XML labels (gitignored) and manifest.json
├── src/drug_rag/              # drug-rag package and CLI
│   ├── answer/                # sentence-cited answers via Anthropic search results (Answer, Citation, Answerer)
│   ├── evals/                 # Pydantic Evals case models, evaluators and suites
│   ├── index/                 # Cohere embedder, Chroma store, ingest and search
│   ├── parse/                 # SPL XML section parser and chunker
│   └── sources/               # labels.toml, DailyMed client, downloader
├── tests/                     # drug-rag tests (no network, no keys)
├── evals/                     # eval datasets, thresholds.toml, how to run them
├── docs/                      # architecture.md: how the pipeline fits together
├── plan/                      # Feb 2026 plans for the old PDF pipeline (historical)
└── thoughts/                  # Feb 2026 research notes (historical)
```

## Data Contents

- **top_50_drugs.md** -- The 50 drugs ranked by full-year 2024 sales, with brand name, generic name, manufacturer and a summary of approved indications. Sales and rank are reference only and never go into the index.
- **Labels** -- The full FDA-approved prescribing information (package insert) for each drug, downloaded as DailyMed SPL XML with `drug-rag download` into `data/spl/`. `data/manifest.json` records which version of each label you have. The repo no longer ships PDFs: they were a mix of label versions, and one (Darzalex) was the wrong product. They are still in git history before this change.

## Data Sources

| Source | What it provides |
|--------|-----------------|
| [Drug Discovery Trends -- 2024 blockbusters: Top 50 by sales](https://www.drugdiscoverytrends.com/2024s-blockbusters-top-50-pharmaceuticals-by-sales/) | Full-year 2024 sales for 49 of the 50 |
| [Eli Lilly -- full-year 2024 results](https://investor.lilly.com/node/51906) | Zepbound's 2024 sales |
| [Xtalks -- Top 50 Best-Selling Drugs to Watch in 2025](https://xtalks.com/top-50-best-selling-drugs-to-watch-in-2025-insights-from-2024-sales-data-4343/) | Drug indications and therapeutic areas |
| [DailyMed (NIH/NLM)](https://dailymed.nlm.nih.gov/) | FDA-approved prescribing information, as SPL XML |

## Downloading the labels

Labels come from DailyMed as SPL XML, the structured format FDA publishes, not PDFs. Each of the 50 drugs is pinned to one reviewed DailyMed set ID in `src/drug_rag/sources/labels.toml`, so a download never takes whichever label a search happens to return first.

```bash
uv sync
uv run drug-rag resolve          # suggest set IDs for labels that have none
uv run drug-rag resolve --write  # also pin the suggestions with one clear match; review the diff
uv run drug-rag download         # fetch every pinned label to data/spl/ and update data/manifest.json
uv run drug-rag download --only eliquis,keytruda
```

`data/manifest.json` records each label's set ID, version, effective date, title and sha256. Settings use the `DRUG_RAG_` prefix (for example `DRUG_RAG_DATA_DIR`, `DRUG_RAG_DOWNLOAD_CONCURRENCY`, `DRUG_RAG_LOGS_ARE_JSON`) and can live in `.env`.

## Building the search index

`drug-rag ingest` parses each downloaded label, chunks it by section and embeds the chunks with Cohere (`embed-v5.0-pro` by default) into a local Chroma collection in `chroma_db/`. Chunk ids are `{set_id}:{version}:{section}:{part}`, so a re-run only embeds labels whose version changed and drops the old version's chunks. The run ends with a completeness check (all 50 labels present, chunk counts in range, one version per label, embedding model and dimension recorded on the collection) and fails if any of it is off.

Embedding costs money, so put your key in `.env` (see `.env.example`), never in your shell profile or CI:

```bash
uv run drug-rag ingest --dry-run   # parse and chunk all 50 labels, print the chunk count; free
uv run drug-rag ingest             # embed and index; needs DRUG_RAG_COHERE_API_KEY
uv run drug-rag ingest --rebuild   # start over, e.g. after changing DRUG_RAG_EMBED_MODEL
uv run drug-rag search "What is the boxed warning for Eliquis?"
uv run drug-rag search "What is the starting dose?" --drug semaglutide
```

Rate limits (HTTP 429) and Cohere outages are retried with exponential backoff; other errors stop the run.

`search`, `ask` and the evals share one retrieval path:

1. **Drug filter:** when the question names any of the 50 drugs, by brand, generic or one ingredient of a combination, only those labels are searched. A question about semaglutide sees every semaglutide label and never tirzepatide's. `--drug` picks one yourself.
2. **Vector search** for 30 candidate chunks (`DRUG_RAG_RERANK_CANDIDATES`).
3. **Rerank** with Cohere `rerank-v5.0-fast` and keep the top 5. Each rerank is a paid call; `DRUG_RAG_SKIPS_RERANK=true` keeps vector order instead.

`search` prints each chunk with its drug, section, set ID, label version and score.

## Keeping labels current

FDA labels change: a new boxed warning or dose change publishes a new version under the same set ID. `drug-rag refresh` compares each pinned label's version in `data/manifest.json` with the newest version published, and lists the labels that are stale (a newer version exists), missing (pinned but never downloaded) or unknown (the source has no such set ID).

```bash
uv run drug-rag refresh           # list what changed; free, no keys needed
uv run drug-rag refresh --apply   # download only those labels and re-embed them; needs DRUG_RAG_COHERE_API_KEY
```

Versions come from DailyMed by default. `DRUG_RAG_USES_OPENFDA_SOURCE=true` checks openFDA's label API instead, which is useful where DailyMed is unreachable; the label download itself still comes from DailyMed. Commit the updated `data/manifest.json` after an `--apply` so everyone indexes the same versions.

## Asking a question

`drug-rag ask` retrieves the top passages and sends them to Claude (`claude-sonnet-5-5` by default) as search results with citations on, through the anthropic SDK. The answer is a typed `Answer(text, sentences, citations, refused)`:

- Every sentence carries its own citations. Each citation gives the drug, set ID, indexed label version and effective date, section, the quoted label text, and a DailyMed link for the set ID. Quotes come from the passages that were sent, so a quote can't be made up, and an answer with no valid citation becomes a refusal.
- Before it's returned, every answer is checked: each sentence cites a passage, each number and drug name in a sentence appears in what it cites, and a boxed warning that was found for the drug is cited. An answer that fails is asked for once more with the problems named, then refused. `DRUG_RAG_SKIPS_ANSWER_CHECKS=true` turns this off for debugging.
- When even the best passage is a weak match (its rerank score is below `DRUG_RAG_MIN_RERANK_SCORE`), it refuses without calling Claude. The default of 0 never does this; `drug-rag evals floor` suggests a value from the eval questions.
- It refuses when the passages don't answer the question, when the drug isn't one of the 50, and when the question asks for advice about someone's own care.
- A boxed warning in the passages is mentioned first.
- Every answer, refused or not, ends with: "This comes from FDA prescribing labels and is not medical advice. Ask a doctor or pharmacist about your own care."

```bash
uv run drug-rag ask "What is the boxed warning for Eliquis?"   # needs both keys in .env
```

Question text isn't logged.

## Running the API

`drug-rag serve` runs an async FastAPI app (FastAPI 0.168.1, uvicorn 0.56.0) on `127.0.0.1:8000`:

| Endpoint | What it does |
|---|---|
| `POST /ask` | Body `{"question": "...", "drug": "Eliquis"}` (`drug` optional). Returns the same `Answer` as `drug-rag ask`: `text`, `citations`, `refused`. An unknown drug is a 422. |
| `GET /labels` | The 50 labels by rank, with each one's pinned set ID and the version downloaded (null if none). |
| `GET /health` | `{"ok": true, "answers": true}`; `answers` is false when a key is missing, and `/ask` then returns 503. |

```bash
uv run drug-rag serve                 # http://127.0.0.1:8000/docs for the OpenAPI page
uv run drug-rag serve --port 8080
```

There is no authentication and every `/ask` makes paid Cohere and Anthropic calls, so the server listens only on this machine. Pass `--host 0.0.0.0` only behind something that adds auth and rate limits. Questions are capped at 2,000 characters and, like the CLI, stay out of logs and traces.

## Logs and tracing

Logs are structured (structlog) and go to stderr; `DRUG_RAG_LOGS_ARE_JSON=true` writes JSON lines. Logfire 6.2.0 traces `ingest` (one span per label), `retrieve` (drug filter, candidates, chunk ids), `answer` (refused, sentences, citations), the model calls (the Anthropic answer call only with `DRUG_RAG_LOGS_PROMPTS=true`, since its spans hold the prompt) and DailyMed downloads.

- Traces leave your machine only when `DRUG_RAG_LOGFIRE_TOKEN` is set in `.env`.
- Questions can hold health details, so question text and model prompts stay out of logs and traces unless `DRUG_RAG_LOGS_PROMPTS=true`. Spans record the question's length instead.

## Evals

Retrieval and safety suites in Pydantic Evals check that the right drug and section come back, and that every boxed warning ranks first for a safety question. The answers suite checks that citations are real, refusals happen when they should, key facts are mentioned and the footer is always there. The faithfulness suite has an LLM judge check that answers say only what their passages say, and gates only after the judge agrees with your own labels on 27 of 30, which you make with `drug-rag evals label`. See [`evals/README.md`](evals/README.md).

## Date Collected

The drug list and sales are from 2024 reporting, collected February 2026. Label versions and dates are whatever `drug-rag download` fetched; see `data/manifest.json`.
