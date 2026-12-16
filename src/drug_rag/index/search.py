"""Retrieval: read the question, embed it, search, then rerank.

``retrieve`` is the function the app, ``drug-rag ask`` and the evals all call, so the
evals measure the real retrieval path:

1. Analyze (``drug_rag.plan.analyze``): which labels and sections to search, or a
   clarification to send back instead of searching. Without an analyzer every label
   is searched.
2. Vector search for ``candidates`` chunks, inside those labels and sections. A
   section filter that finds nothing is dropped and the search runs again.
3. Rerank those with Cohere against the search text and keep the top ``k``. Without
   a reranker, the ``k`` closest chunks are kept as they are.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import logfire
from pydantic_evals import set_eval_attribute
from pydantic import BaseModel, ConfigDict, Field

from drug_rag.index.embed import Embedder
from drug_rag.index.rerank import Reranker
from drug_rag.index.store import VectorStore
from drug_rag.parse.chunk import ChunkMetadata
from drug_rag.plan.analyze import Analysis, Analyzer
from drug_rag.plan.clarify import Clarification
from drug_rag.tracing import question_attrs


class Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    drug: str | None = Field(
        default=None,
        description="Limit the search to this brand or generic, if the user picked one.",
    )
    indication: str | None = Field(
        default=None,
        description="What the drug is for, when the user picked one from a clarification.",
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
    section_filter: list[str] | None = Field(
        default=None,
        description="Section-number prefixes the search was limited to; boxed warnings always pass.",
    )
    searched_for: list[str] = Field(
        default_factory=list, description="Drug names a misspelling was corrected to."
    )
    clarification: Clarification | None = Field(
        default=None,
        description="Asked instead of searching; hits is empty when this is set.",
    )


async def retrieve(
    question: Question,
    embedder: Embedder,
    store: VectorStore,
    *,
    k: int = 5,
    analyzer: Analyzer | None = None,
    reranker: Reranker | None = None,
    candidates: int = 30,
) -> RetrievalResult:
    with logfire.span("retrieve", k=k, **question_attrs(question.text)) as span:
        analysis = (
            analyzer.analyze(
                question.text, drug=question.drug, indication=question.indication
            )
            if analyzer is not None
            else Analysis(
                slugs=(),
                search_text=(
                    f"{question.text} ({question.indication})"
                    if question.indication is not None
                    else question.text
                ),
            )
        )
        if analysis.clarification is not None:
            span.set_attributes(
                {"clarified": True, "drug_filter": list(analysis.slugs)}
            )
            return RetrievalResult(
                hits=[],
                drug_filter=list(analysis.slugs),
                clarification=analysis.clarification,
            )
        set_eval_attribute("search_texts", [analysis.search_text])
        slugs = list(analysis.slugs)
        sections = analysis.sections
        vector = await embedder.embed_query(analysis.search_text)
        pool = max(k, candidates) if reranker is not None else k
        found = store.query(vector, k=pool, slugs=slugs or None, sections=sections)
        if not found and sections is not None:
            sections = None
            found = store.query(vector, k=pool, slugs=slugs or None)
        hits = [
            RetrievedChunk(
                id=h.id, text=h.text, metadata=h.metadata, distance=h.distance
            )
            for h in found
        ]
        if reranker is not None and hits:
            ranked = await reranker.rerank(
                analysis.search_text, [h.text for h in hits], top_n=k
            )
            hits = [
                hits[r.index].model_copy(update={"rerank_score": r.score})
                for r in ranked
            ]
        hits = hits[:k]
        span.set_attributes(
            {
                "drug_filter": slugs,
                "section_filter": list(sections.prefixes) if sections else [],
                "section_filtered": sections is not None,
                "searched_for": list(analysis.searched_for),
                "drug_classes": list(analysis.classes),
                "candidates": len(found),
                "reranked": reranker is not None,
                "chunk_ids": [h.id for h in hits],
            }
        )
    return RetrievalResult(
        hits=hits,
        drug_filter=slugs,
        section_filter=list(sections.prefixes) if sections is not None else None,
        searched_for=list(analysis.searched_for),
    )
