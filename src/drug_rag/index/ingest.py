"""Build the search index from the downloaded labels.

For each label in the manifest: check the file's hash, parse, chunk, embed and
upsert under ids keyed by set ID and version. A label whose chunks for that
version are already in the index with the same text is skipped, so re-runs only
pay for what changed. Older versions of a label, and labels no longer in the manifest, are
removed. Then the BM25 keyword index is rebuilt from every chunk in the vector store
(it costs no API calls and takes about a second), so the two always hold the same
chunks. The run ends with a completeness check that fails the ingest.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import logfire
import structlog

from drug_rag.index.embed import Embedder
from drug_rag.index.keyword import (
    Bm25Index,
    KeywordIndexMissingError,
    index_digest,
)
from drug_rag.index.store import VectorStore, text_sha256
from drug_rag.parse.chunk import Chunk, chunk_label
from drug_rag.parse.spl import parse_spl
from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog
from drug_rag.sources.manifest import Manifest, ManifestEntry, sha256_hex

log = structlog.get_logger(__name__)

MIN_CHUNKS_PER_LABEL = 5
MAX_CHUNKS_PER_LABEL = 1500


class MissingLabelsError(RuntimeError):
    """Labels in labels.toml have not been downloaded yet."""


class LabelFileChangedError(RuntimeError):
    """A label file on disk no longer matches the hash in the manifest."""


class DuplicateChunkIdError(RuntimeError):
    """Chunking produced the same id twice."""


class IncompleteIndexError(RuntimeError):
    """The finished index failed the completeness check."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("index is incomplete:\n- " + "\n- ".join(problems))
        self.problems = problems


@dataclass
class IngestReport:
    embedded: dict[str, int] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    planned: dict[str, int] = field(default_factory=dict)
    keyword_chunks: int | None = None
    """Chunks in the BM25 index when it was rebuilt; None when it was already current."""


def _entries(
    catalog: Catalog, manifest: Manifest, only: frozenset[str]
) -> list[ManifestEntry]:
    wanted = only or frozenset(label.slug for label in catalog.labels)
    unknown = wanted - {label.slug for label in catalog.labels}
    if unknown:
        raise KeyError(f"not in labels.toml: {', '.join(sorted(unknown))}")
    missing = sorted(wanted - manifest.entries.keys())
    if missing:
        raise MissingLabelsError(
            f"{len(missing)} labels are not downloaded yet ({', '.join(missing[:5])}"
            f"{', ...' if len(missing) > 5 else ''}); run `drug-rag download` first"
        )
    return [manifest.entries[slug] for slug in sorted(wanted)]


def chunks_for(entry: ManifestEntry, settings: Settings) -> list[Chunk]:
    xml = (settings.data_dir / entry.path).read_bytes()
    if sha256_hex(xml) != entry.sha256:
        raise LabelFileChangedError(
            f"{entry.path} does not match manifest.json; run `drug-rag download "
            f"--only {entry.slug}`"
        )
    chunks = chunk_label(
        parse_spl(xml), slug=entry.slug, brand=entry.brand, generic=entry.generic
    )
    duplicates = [i for i, n in Counter(c.id for c in chunks).items() if n > 1]
    if duplicates:
        raise DuplicateChunkIdError(f"{entry.slug}: {duplicates[:3]}")
    return chunks


async def ingest(
    catalog: Catalog,
    manifest: Manifest,
    settings: Settings,
    embedder: Embedder,
    store: VectorStore,
    *,
    only: frozenset[str] = frozenset(),
) -> IngestReport:
    report = IngestReport()
    with logfire.span("ingest", embed_model=embedder.model, only=sorted(only)):
        for entry in _entries(catalog, manifest, only):
            with logfire.span(
                "ingest {slug}", slug=entry.slug, version=entry.version
            ) as span:
                chunks = chunks_for(entry, settings)
                set_id = str(entry.set_id)
                wanted = {c.id: text_sha256(c.text) for c in chunks}
                indexed = store.fingerprints(set_id, entry.version)
                if indexed == wanted:
                    report.skipped.append(entry.slug)
                    log.info("label_unchanged", slug=entry.slug, chunks=len(chunks))
                else:
                    vectors = await embedder.embed_documents([c.text for c in chunks])
                    store.upsert(chunks, vectors)
                    store.delete_ids(sorted(indexed.keys() - wanted.keys()))
                    report.embedded[entry.slug] = len(chunks)
                    log.info("label_indexed", slug=entry.slug, chunks=len(chunks))
                store.delete_other_versions(set_id, entry.version)
                span.set_attributes(
                    {"chunks": len(chunks), "embedded": entry.slug in report.embedded}
                )
        if not only:
            store.delete_slugs_except({label.slug for label in catalog.labels})
        report.keyword_chunks = rebuild_keyword_index(store, settings.bm25_dir)
        if not only:
            check_completeness(
                catalog,
                manifest,
                store,
                embed_model=embedder.model,
                keyword_dir=settings.bm25_dir,
            )
    return report


def _store_digest(store: VectorStore) -> tuple[str, list[Chunk]]:
    chunks = store.chunks()
    return index_digest((c.id, text_sha256(c.text)) for c in chunks), chunks


def rebuild_keyword_index(store: VectorStore, path: Path) -> int | None:
    """Rebuild the BM25 index at ``path`` from the store's chunks, unless it already matches.

    Returns the number of chunks indexed, or None when the saved index was current.
    """
    with logfire.span("keyword index") as span:
        digest, chunks = _store_digest(store)
        try:
            if Bm25Index.load(path).digest == digest:
                span.set_attribute("rebuilt", False)
                log.info("keyword_index_unchanged", chunks=len(chunks))
                return None
        except KeywordIndexMissingError:
            pass
        Bm25Index.build(chunks).save(path)
        span.set_attributes({"rebuilt": True, "chunks": len(chunks)})
        log.info("keyword_index_built", chunks=len(chunks))
        return len(chunks)


def plan(
    catalog: Catalog,
    manifest: Manifest,
    settings: Settings,
    *,
    only: frozenset[str] = frozenset(),
) -> IngestReport:
    """Parse and chunk without embedding: what an ingest would send, at no cost."""
    report = IngestReport()
    for entry in _entries(catalog, manifest, only):
        chunks = chunks_for(entry, settings)
        problems = _chunk_count_problem(entry.slug, len(chunks))
        if problems is not None:
            raise IncompleteIndexError([problems])
        report.planned[entry.slug] = len(chunks)
    return report


def _chunk_count_problem(slug: str, n: int) -> str | None:
    if not MIN_CHUNKS_PER_LABEL <= n <= MAX_CHUNKS_PER_LABEL:
        return (
            f"{slug}: {n} chunks, expected {MIN_CHUNKS_PER_LABEL} to "
            f"{MAX_CHUNKS_PER_LABEL}"
        )
    return None


def check_completeness(
    catalog: Catalog,
    manifest: Manifest,
    store: VectorStore,
    *,
    embed_model: str,
    keyword_dir: Path,
) -> None:
    info = store.info()
    problems: list[str] = []
    try:
        if Bm25Index.load(keyword_dir).digest != _store_digest(store)[0]:
            problems.append("keyword index holds other chunks than the vector store")
    except KeywordIndexMissingError as error:
        problems.append(str(error))
    if info.embed_model != embed_model:
        problems.append(f"collection model is {info.embed_model}, not {embed_model}")
    if info.embed_dimension is None:
        problems.append("collection has no embedding dimension recorded")
    expected = {label.slug for label in catalog.labels}
    for slug in sorted(expected - info.labels.keys()):
        problems.append(f"{slug}: no chunks in the index")
    for slug in sorted(info.labels.keys() - expected):
        problems.append(f"{slug}: in the index but not in labels.toml")
    for slug, indexed in sorted(info.labels.items()):
        entry = manifest.entries.get(slug)
        if entry is None:
            continue
        if indexed.set_id != str(entry.set_id):
            problems.append(f"{slug}: indexed set ID {indexed.set_id} != manifest")
        if indexed.versions != {entry.version}:
            problems.append(
                f"{slug}: indexed versions {sorted(indexed.versions)}, "
                f"manifest has {entry.version}"
            )
        count_problem = _chunk_count_problem(slug, indexed.chunks)
        if count_problem is not None:
            problems.append(count_problem)
    if problems:
        raise IncompleteIndexError(problems)
    log.info("index_complete", labels=len(info.labels), chunks=info.total_chunks)
