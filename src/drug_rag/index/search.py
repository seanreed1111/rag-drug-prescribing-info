"""Retrieval: limit to the drugs a question names, embed it, then rerank.

``retrieve`` is the function the app, ``drug-rag ask`` and the evals all call, so the
evals measure the real retrieval path:

1. Drug filter: if the question names indexed drugs (or the user picked one), search
   only their labels. A question that names none searches every label.
2. Vector search for ``candidates`` chunks.
3. Rerank those with Cohere and keep the top ``k``. Without a reranker, the ``k``
   closest chunks are kept as they are.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import logfire
from pydantic import BaseModel, ConfigDict, Field

from drug_rag.index.drugs import DrugMatcher, sorted_slugs
from drug_rag.index.embed import Embedder
from drug_rag.index.rerank import Reranker
from drug_rag.index.store import VectorStore
from drug_rag.parse.chunk import ChunkMetadata
from drug_rag.tracing import question_attrs


class Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    drug: str | None = Field(
        default=None,
        description="Limit the search to this brand or generic, if the user picked one.",
    )


class RetrievedChunk(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    text: str
    metadata: ChunkMetadata
    distance: float
    rerank_score: float | None = None


type RetrieveFn = Callable[[Question], Awaitable[RetrievalResult]]


class RetrievalResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    hits: list[RetrievedChunk]
    drug_filter: list[str] = Field(
        default_factory=list, description="Slugs the search was limited to, if any."
    )


def drug_filter(question: Question, drugs: DrugMatcher | None) -> list[str]:
    if drugs is None:
        return []
    if question.drug is not None:
        return sorted_slugs(drugs.named(question.drug))
    return sorted_slugs(drugs.mentioned(question.text))


async def retrieve(
    question: Question,
    embedder: Embedder,
    store: VectorStore,
    *,
    k: int = 5,
    drugs: DrugMatcher | None = None,
    reranker: Reranker | None = None,
    candidates: int = 30,
) -> RetrievalResult:
    with logfire.span("retrieve", k=k, **question_attrs(question.text)) as span:
        slugs = drug_filter(question, drugs)
        vector = await embedder.embed_query(question.text)
        pool = max(k, candidates) if reranker is not None else k
        found = store.query(vector, k=pool, slugs=slugs or None)
        hits = [
            RetrievedChunk(
                id=h.id, text=h.text, metadata=h.metadata, distance=h.distance
            )
            for h in found
        ]
        if reranker is not None and hits:
            ranked = await reranker.rerank(
                question.text, [h.text for h in hits], top_n=k
            )
            hits = [
                hits[r.index].model_copy(update={"rerank_score": r.score})
                for r in ranked
            ]
        hits = hits[:k]
        span.set_attributes(
            {
                "drug_filter": slugs,
                "candidates": len(found),
                "reranked": reranker is not None,
                "chunk_ids": [h.id for h in hits],
            }
        )
    return RetrievalResult(hits=hits, drug_filter=slugs)
