"""Vector store: a Protocol plus the Chroma implementation.

The collection records which embedding model and dimension built it, so a query
with a different model fails loudly instead of returning nonsense.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import chromadb
from chromadb.config import Settings as ChromaSettings
from chromadb.api.types import Where

from drug_rag.parse.chunk import Chunk, ChunkMetadata
from drug_rag.parse.spl import SectionKind


class EmbeddingModelMismatchError(RuntimeError):
    """The collection was built with another embedding model or dimension."""


@dataclass(frozen=True)
class SearchHit:
    id: str
    text: str
    metadata: ChunkMetadata
    distance: float


@dataclass(frozen=True)
class SectionFilter:
    """Limit a search to some label sections, by section-number prefix.

    ``"8"`` matches 8 and every 8.x subsection; ``"8.6"`` matches only 8.6. Prefixes
    work across labels, where LOINC codes don't: most subsections carry the
    unclassified code. Boxed warnings always pass, since they bear on every question
    about their drug, so an empty ``prefixes`` means boxed warnings only.
    """

    prefixes: tuple[str, ...]

    def matches(self, section_number: str | None) -> bool:
        if section_number is None:
            return False
        return any(
            section_number == p or section_number.startswith(f"{p}.")
            for p in self.prefixes
        )


@dataclass(frozen=True)
class OutlineEntry:
    """One section of an indexed label: its number and title."""

    section_number: str
    section_title: str


@dataclass(frozen=True)
class IndexedLabel:
    slug: str
    set_id: str
    versions: frozenset[int]
    chunks: int


@dataclass(frozen=True)
class StoreInfo:
    embed_model: str | None
    embed_dimension: int | None
    labels: dict[str, IndexedLabel]
    total_chunks: int


class VectorStore(Protocol):
    def fingerprints(self, set_id: str, version: int) -> dict[str, str]: ...

    def upsert(
        self, chunks: Sequence[Chunk], embeddings: Sequence[Sequence[float]]
    ) -> None: ...

    def delete_ids(self, ids: Sequence[str]) -> None: ...

    def delete_other_versions(self, set_id: str, version: int) -> None: ...

    def delete_slugs_except(self, keep: set[str]) -> None: ...

    def query(
        self,
        embedding: Sequence[float],
        *,
        k: int,
        slugs: Sequence[str] | None = None,
        sections: SectionFilter | None = None,
    ) -> list[SearchHit]: ...

    def outline(self, slug: str) -> list[OutlineEntry]: ...

    def chunks(self) -> list[Chunk]: ...

    def info(self) -> StoreInfo: ...


TEXT_SHA256 = "text_sha256"


def _slug_where(slugs: Sequence[str] | None) -> Where | None:
    if slugs is None or len(slugs) == 0:
        return None
    return {"slug": slugs[0]} if len(slugs) == 1 else {"slug": {"$in": list(slugs)}}


def _number_key(number: str) -> tuple[int, ...]:
    return tuple(int(p) if p.isdigit() else 0 for p in number.split("."))


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _flat(chunk: Chunk) -> dict[str, str | int | bool]:
    flat: dict[str, str | int | bool] = {
        k: v for k, v in chunk.metadata.model_dump(mode="json").items() if v is not None
    }
    flat[TEXT_SHA256] = text_sha256(chunk.text)
    return flat


class ChromaStore:
    """Persistent Chroma collection using cosine distance and our own embeddings."""

    def __init__(
        self,
        path: Path,
        *,
        collection_name: str,
        embed_model: str,
        rebuild: bool = False,
    ) -> None:
        self._client = chromadb.PersistentClient(
            path=path, settings=ChromaSettings(anonymized_telemetry=False)
        )
        if rebuild and collection_name in {
            c.name for c in self._client.list_collections()
        }:
            self._client.delete_collection(collection_name)
        self._collection = self._client.get_or_create_collection(
            collection_name,
            configuration={"hnsw": {"space": "cosine"}},
            metadata={"embed_model": embed_model},
            embedding_function=None,
        )
        stored = (self._collection.metadata or {}).get("embed_model")
        if stored != embed_model:
            raise EmbeddingModelMismatchError(
                f"collection {collection_name!r} was built with {stored!r}, "
                f"not {embed_model!r}; run `drug-rag ingest --rebuild`"
            )
        self._embed_model = embed_model

    def _metadata(self) -> dict[str, Any]:
        return dict(self._collection.metadata or {})

    def _check_dimension(self, dimension: int) -> None:
        stored = self._metadata().get("embed_dimension")
        if stored is None:
            self._collection.modify(
                metadata={
                    "embed_model": self._embed_model,
                    "embed_dimension": dimension,
                }
            )
        elif stored != dimension:
            raise EmbeddingModelMismatchError(
                f"collection stores {stored}-dimension vectors, got {dimension}"
            )

    def fingerprints(self, set_id: str, version: int) -> dict[str, str]:
        """Chunk id to the sha256 of its text, for one label version."""
        got = self._collection.get(
            where={"$and": [{"set_id": set_id}, {"version": version}]},
            include=["metadatas"],
        )
        metas: Sequence[Mapping[str, Any]] = got["metadatas"] or []
        return {
            i: str(m.get(TEXT_SHA256, ""))
            for i, m in zip(got["ids"], metas, strict=True)
        }

    def upsert(
        self, chunks: Sequence[Chunk], embeddings: Sequence[Sequence[float]]
    ) -> None:
        if not chunks:
            return
        if len(chunks) != len(embeddings):
            raise ValueError("chunks and embeddings differ in length")
        dims = {len(e) for e in embeddings}
        if len(dims) != 1:
            raise ValueError(f"mixed embedding dimensions: {sorted(dims)}")
        self._check_dimension(dims.pop())
        self._collection.upsert(
            ids=[c.id for c in chunks],
            embeddings=[list(e) for e in embeddings],
            documents=[c.text for c in chunks],
            metadatas=[_flat(c) for c in chunks],
        )

    def delete_ids(self, ids: Sequence[str]) -> None:
        if ids:
            self._collection.delete(ids=list(ids))

    def delete_other_versions(self, set_id: str, version: int) -> None:
        self._collection.delete(
            where={"$and": [{"set_id": set_id}, {"version": {"$ne": version}}]}
        )

    def delete_slugs_except(self, keep: set[str]) -> None:
        if keep:
            self._collection.delete(where={"slug": {"$nin": sorted(keep)}})

    def _section_numbers(self, slugs: Sequence[str] | None) -> set[str]:
        got = self._collection.get(where=_slug_where(slugs), include=["metadatas"])
        metas: Sequence[Mapping[str, Any]] = got["metadatas"] or []
        return {
            str(m["section_number"])
            for m in metas
            if m.get("section_number") is not None
        }

    def query(
        self,
        embedding: Sequence[float],
        *,
        k: int,
        slugs: Sequence[str] | None = None,
        sections: SectionFilter | None = None,
    ) -> list[SearchHit]:
        """The k closest chunks, only from these drugs' labels and sections when given.

        A section filter that matches no section of these labels is dropped, so a
        lexicon slip can't empty the search.
        """
        conditions: list[Any] = []
        by_slug = _slug_where(slugs)
        if by_slug is not None:
            conditions.append(by_slug)
        if sections is not None:
            numbers = sorted(
                n for n in self._section_numbers(slugs) if sections.matches(n)
            )
            if numbers or not sections.prefixes:
                boxed: Where = {"kind": SectionKind.BOXED_WARNING.value}
                conditions.append(
                    {"$or": [{"section_number": {"$in": numbers}}, boxed]}
                    if numbers
                    else boxed
                )
        where: Any = (
            None
            if not conditions
            else conditions[0]
            if len(conditions) == 1
            else {"$and": conditions}
        )
        result = self._collection.query(
            query_embeddings=[list(embedding)],
            n_results=k,
            where=where,
            include=["documents", "metadatas", "distances"],
        )
        ids = result["ids"][0]
        docs = (result["documents"] or [[]])[0]
        metas: Sequence[Mapping[str, Any]] = (result["metadatas"] or [[]])[0]
        dists = (result["distances"] or [[]])[0]
        return [
            SearchHit(
                id=i,
                text=d,
                metadata=ChunkMetadata.model_validate(dict(m)),
                distance=float(x),
            )
            for i, d, m, x in zip(ids, docs, metas, dists, strict=True)
        ]

    def outline(self, slug: str) -> list[OutlineEntry]:
        """The label's numbered sections, in section-number order, once each."""
        got = self._collection.get(where={"slug": slug}, include=["metadatas"])
        metas: Sequence[Mapping[str, Any]] = got["metadatas"] or []
        titles = {
            str(m["section_number"]): str(m.get("section_title", ""))
            for m in metas
            if m.get("section_number") is not None
        }
        return [
            OutlineEntry(number, titles[number])
            for number in sorted(titles, key=_number_key)
        ]

    def chunks(self) -> list[Chunk]:
        """Every chunk in the collection, in id order; what the keyword index is built from."""
        got = self._collection.get(include=["documents", "metadatas"])
        docs = got["documents"] or []
        metas: Sequence[Mapping[str, Any]] = got["metadatas"] or []
        rows = sorted(zip(got["ids"], docs, metas, strict=True))
        return [
            Chunk(
                id=i,
                text=d,
                metadata=ChunkMetadata.model_validate(dict(m)),
            )
            for i, d, m in rows
        ]

    def info(self) -> StoreInfo:
        got = self._collection.get(include=["metadatas"])
        metas: Sequence[Mapping[str, Any]] = got["metadatas"] or []
        counts: Counter[str] = Counter()
        set_ids: dict[str, str] = {}
        versions: dict[str, set[int]] = {}
        for raw in metas:
            m = ChunkMetadata.model_validate(dict(raw))
            counts[m.slug] += 1
            set_ids[m.slug] = str(m.set_id)
            versions.setdefault(m.slug, set()).add(m.version)
        meta = self._metadata()
        dimension = meta.get("embed_dimension")
        return StoreInfo(
            embed_model=meta.get("embed_model"),
            embed_dimension=int(dimension) if dimension is not None else None,
            labels={
                slug: IndexedLabel(slug, set_ids[slug], frozenset(versions[slug]), n)
                for slug, n in counts.items()
            },
            total_chunks=len(metas),
        )
