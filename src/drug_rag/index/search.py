"""Retrieval: embed the question and return the closest chunks.

``retrieve`` is the function both the app and the evals call, so the evals
measure the real retrieval path.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from drug_rag.index.embed import Embedder
from drug_rag.index.store import SearchHit, VectorStore
from drug_rag.parse.chunk import ChunkMetadata


class Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    brand: str | None = Field(
        default=None,
        description="Limit the search to this brand, if the user picked one.",
    )


class RetrievedChunk(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    text: str
    metadata: ChunkMetadata
    distance: float


class RetrievalResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    hits: list[RetrievedChunk]


async def search(
    question: str,
    embedder: Embedder,
    store: VectorStore,
    *,
    k: int = 5,
    brand: str | None = None,
) -> list[SearchHit]:
    vector = await embedder.embed_query(question)
    return store.query(vector, k=k, brand=brand)


async def retrieve(
    question: Question, embedder: Embedder, store: VectorStore, *, k: int = 5
) -> RetrievalResult:
    hits = await search(question.text, embedder, store, k=k, brand=question.brand)
    return RetrievalResult(
        hits=[
            RetrievedChunk(
                id=h.id, text=h.text, metadata=h.metadata, distance=h.distance
            )
            for h in hits
        ]
    )
