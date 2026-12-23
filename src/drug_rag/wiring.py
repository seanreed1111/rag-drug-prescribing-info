"""Builds the real clients from settings: Cohere, Chroma, BM25, the retrieval path and the answerer.

The CLI and the API both get their dependencies here, so they search and answer the
same way. Each function raises MissingApiKeyError when the key it needs isn't set.
"""

from __future__ import annotations

import cohere
from anthropic import AsyncAnthropic
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from drug_rag.answer.answer import Answerer
from drug_rag.answer.citing import AnthropicCitingModel
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.embed import CohereEmbedder
from drug_rag.index.keyword import Bm25Index
from drug_rag.index.rerank import CohereReranker
from drug_rag.index.search import Question, RetrievalResult, RetrieveFn, retrieve
from drug_rag.index.store import ChromaStore
from drug_rag.plan.aliases import load_aliases
from drug_rag.plan.analyze import Analyzer
from drug_rag.plan.planner import HaikuPlanner
from drug_rag.settings import Settings
from drug_rag.sources.catalog import load_catalog


class MissingApiKeyError(RuntimeError):
    """The command needs a key that isn't set."""


def cohere_client(settings: Settings) -> cohere.AsyncClientV2:
    if settings.cohere_api_key is None:
        raise MissingApiKeyError(
            "set DRUG_RAG_COHERE_API_KEY in .env (or use `drug-rag ingest --dry-run`)"
        )
    return cohere.AsyncClientV2(
        api_key=settings.cohere_api_key.get_secret_value(),
        timeout=settings.http_timeout_seconds,
        max_retries=0,  # the embedder and reranker retry rate limits themselves
    )


def cohere_embedder(settings: Settings) -> CohereEmbedder:
    return CohereEmbedder(
        cohere_client(settings),
        model=settings.embed_model,
        batch_size=settings.embed_batch_size,
    )


def analyzer(settings: Settings, store: ChromaStore) -> Analyzer:
    return Analyzer(
        load_catalog(),
        load_aliases(),
        outline=store.outline,
        skips_planning=settings.skips_query_planning,
    )


def planner(settings: Settings) -> HaikuPlanner | None:
    """The search planner, or None when planning is off or there's no Anthropic key.

    Without it, questions about several drugs still get one search per drug.
    """
    if settings.skips_query_planning or settings.anthropic_api_key is None:
        return None
    return HaikuPlanner(anthropic_model(settings, settings.planner_model))


def keyword_index(settings: Settings) -> Bm25Index | None:
    """The BM25 index `drug-rag ingest` built, or None when DRUG_RAG_SKIPS_BM25 is set.

    Raises KeywordIndexMissingError, naming the fix, when there is no index yet.
    """
    if settings.skips_bm25:
        return None
    return Bm25Index.load(settings.bm25_dir)


def retriever(settings: Settings, *, k: int, calibrating: bool = False) -> RetrieveFn:
    """The retrieval path every command uses: analyze, plan, vector + BM25 search, fuse, rerank.

    ``calibrating`` turns the floor and the retry off, so `drug-rag evals floor`
    sees each search's first-pass score and pays for no retries.
    """
    embedder = cohere_embedder(settings)
    store = chroma_store(settings)
    keyword = keyword_index(settings)
    reader = analyzer(settings, store)
    search_planner = planner(settings)
    reranker = (
        None
        if settings.skips_rerank
        else CohereReranker(cohere_client(settings), model=settings.rerank_model)
    )

    async def run(question: Question) -> RetrievalResult:
        return await retrieve(
            question,
            embedder,
            store,
            k=k,
            analyzer=reader,
            planner=search_planner,
            reranker=reranker,
            keyword=keyword,
            candidates=settings.rerank_candidates,
            min_rerank_score=0.0 if calibrating else settings.min_rerank_score,
            retry_candidates=(
                None
                if calibrating or settings.skips_retrieval_retry
                else settings.retry_candidates
            ),
        )

    return run


def answerer(settings: Settings) -> Answerer:
    if settings.anthropic_api_key is None:
        raise MissingApiKeyError("set DRUG_RAG_ANTHROPIC_API_KEY in .env")
    return Answerer(
        retriever(settings, k=settings.answer_passages),
        AnthropicCitingModel(
            AsyncAnthropic(
                api_key=settings.anthropic_api_key.get_secret_value(),
                timeout=settings.http_timeout_seconds,
            ),
            model=settings.answer_model,
        ),
        drugs=DrugMatcher(load_catalog()),
        skips_checks=settings.skips_answer_checks,
        deadline_seconds=settings.request_deadline_seconds,
    )


def anthropic_model(settings: Settings, model: str) -> AnthropicModel:
    """A pydantic-ai model, for the planner and the faithfulness judge. Answers use ``answerer``."""
    if settings.anthropic_api_key is None:
        raise MissingApiKeyError("set DRUG_RAG_ANTHROPIC_API_KEY in .env")
    return AnthropicModel(
        model,
        provider=AnthropicProvider(
            api_key=settings.anthropic_api_key.get_secret_value()
        ),
    )


def chroma_store(settings: Settings, *, rebuild: bool = False) -> ChromaStore:
    return ChromaStore(
        settings.chroma_dir,
        collection_name=settings.collection_name,
        embed_model=settings.embed_model,
        rebuild=rebuild,
    )
