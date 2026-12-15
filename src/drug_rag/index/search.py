"""Retrieval: embed the question and return the closest chunks."""

from __future__ import annotations

from drug_rag.index.embed import Embedder
from drug_rag.index.store import SearchHit, VectorStore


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
