"""Ingest and search with the free hashing embedder and a throwaway Chroma folder."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from uuid import UUID

import cohere
import pytest
from cohere.errors import BadRequestError, TooManyRequestsError

from drug_rag.index.embed import CohereEmbedder, HashingEmbedder
from drug_rag.index.ingest import (
    IncompleteIndexError,
    LabelFileChangedError,
    MissingLabelsError,
    check_completeness,
    ingest,
    plan,
)
from drug_rag.plan.aliases import Aliases
from drug_rag.plan.analyze import Analyzer
from drug_rag.index.search import Question, retrieve
from drug_rag.index.store import ChromaStore, EmbeddingModelMismatchError
from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog
from drug_rag.sources.manifest import Manifest, ManifestEntry, sha256_hex

SET_ID = UUID("0f0e0d0c-0b0a-4909-8807-060504030201")


class CountingEmbedder(HashingEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.documents_embedded = 0

    @override
    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.documents_embedded += len(texts)
        return await super().embed_documents(texts)


def _catalog(*slugs: str) -> Catalog:
    return Catalog.model_validate(
        {
            "label": [
                {"slug": s, "brand": s.title(), "generic": "examplomab", "rank": i}
                for i, s in enumerate(slugs, start=1)
            ]
        }
    )


def _write_label(data_dir: Path, xml: bytes, *, version: int = 27) -> Manifest:
    path = data_dir / "spl" / "examplol.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(xml)
    entry = ManifestEntry(
        slug="examplol",
        brand="Examplol",
        generic="examplomab",
        rank=1,
        set_id=SET_ID,
        version=version,
        effective_date=dt.date(2026, 2, 12),
        title="EXAMPLOL",
        sha256=sha256_hex(xml),
        path="spl/examplol.xml",
        downloaded_at=dt.datetime(2026, 12, 15, tzinfo=dt.UTC),
    )
    return Manifest(entries={"examplol": entry})


def _store(settings: Settings, model: str = "hashing-256", **kw: Any) -> ChromaStore:
    return ChromaStore(
        settings.chroma_dir, collection_name="test", embed_model=model, **kw
    )


async def test_ingest_indexes_label_and_passes_completeness(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = CountingEmbedder()
    store = _store(settings)
    report = await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    info = store.info()
    assert report.embedded == {"examplol": info.total_chunks}
    assert info.embed_dimension == 256
    assert info.labels["examplol"].versions == {27}


async def test_rerun_skips_unchanged_labels(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = CountingEmbedder()
    await ingest(_catalog("examplol"), manifest, settings, embedder, _store(settings))
    first = embedder.documents_embedded

    report = await ingest(
        _catalog("examplol"), manifest, settings, embedder, _store(settings)
    )
    assert report.skipped == ["examplol"]
    assert embedder.documents_embedded == first


async def test_new_version_replaces_old_chunks(
    settings: Settings, examplol_xml: bytes
) -> None:
    store = _store(settings)
    embedder = HashingEmbedder()
    manifest = _write_label(settings.data_dir, examplol_xml)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    newer = examplol_xml.replace(
        b'<versionNumber value="27"', b'<versionNumber value="28"'
    )
    assert newer != examplol_xml
    manifest = _write_label(settings.data_dir, newer, version=28)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    assert store.info().labels["examplol"].versions == {28}


async def test_search_puts_boxed_warning_first(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    result = await retrieve(
        Question(
            text="boxed warning spinal epidural hematoma premature discontinuation",
            drug="Examplol",
        ),
        embedder,
        store,
        k=3,
        analyzer=Analyzer(_catalog("examplol"), Aliases()),
    )
    hits = result.hits
    assert result.drug_filter == ["examplol"]
    assert hits[0].metadata.loinc_code == "34066-1"
    assert hits[0].text.startswith("Examplol (examplomab) > WARNING")


async def test_completeness_reports_missing_labels(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    store = _store(settings)
    await ingest(
        _catalog("examplol", "missingol"),
        manifest,
        settings,
        HashingEmbedder(),
        store,
        only=frozenset({"examplol"}),
    )
    with pytest.raises(IncompleteIndexError) as caught:
        check_completeness(
            _catalog("examplol", "missingol"),
            manifest,
            store,
            embed_model="hashing-256",
            keyword_dir=settings.bm25_dir,
        )
    assert caught.value.problems == ["missingol: no chunks in the index"]


async def test_ingest_refuses_labels_not_downloaded(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    with pytest.raises(MissingLabelsError, match="missingol"):
        await ingest(
            _catalog("examplol", "missingol"),
            manifest,
            settings,
            HashingEmbedder(),
            _store(settings),
        )


def test_changed_file_is_refused(settings: Settings, examplol_xml: bytes) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    (settings.data_dir / "spl" / "examplol.xml").write_bytes(examplol_xml + b"\n")
    with pytest.raises(LabelFileChangedError):
        plan(_catalog("examplol"), manifest, settings)


def test_dry_run_counts_chunks_without_embedding(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    report = plan(_catalog("examplol"), manifest, settings)
    assert report.planned["examplol"] > 5
    assert not report.embedded


def test_collection_refuses_another_embedding_model(settings: Settings) -> None:
    _store(settings)
    with pytest.raises(EmbeddingModelMismatchError):
        _store(settings, model="embed-v5.0-pro")
    _store(settings, model="embed-v5.0-pro", rebuild=True)


class FakeCohere:
    def __init__(self, failures: list[Exception]) -> None:
        self.failures = failures
        self.calls: list[int] = []

    async def embed(self, *, texts: list[str], **_: Any) -> SimpleNamespace:
        self.calls.append(len(texts))
        if self.failures:
            raise self.failures.pop(0)
        return SimpleNamespace(
            embeddings=SimpleNamespace(float_=[[1.0, 0.0] for _ in texts])
        )


def _cohere(fake: FakeCohere) -> CohereEmbedder:
    return CohereEmbedder(
        cast(cohere.AsyncClientV2, fake), model="embed-v5.0-pro", max_wait_seconds=0
    )


async def test_cohere_retries_rate_limits_and_batches() -> None:
    fake = FakeCohere([TooManyRequestsError(body=None)])
    vectors = await _cohere(fake).embed_documents(["x"] * 200)
    assert len(vectors) == 200
    assert fake.calls == [96, 96, 96, 8]  # first batch retried once


async def test_cohere_does_not_retry_bad_requests() -> None:
    fake = FakeCohere([BadRequestError(body=None)])
    with pytest.raises(BadRequestError):
        await _cohere(fake).embed_queries(["x"])
    assert fake.calls == [1]


async def test_rerun_reembeds_when_chunk_text_changes(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = CountingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    edited = examplol_xml.replace(b"Bleeding Risk", b"Bleeding Hazard")
    assert edited != examplol_xml
    manifest = _write_label(settings.data_dir, edited)  # same version, new text
    report = await ingest(_catalog("examplol"), manifest, settings, embedder, store)
    assert report.embedded
    result = await retrieve(Question(text="bleeding hazard"), embedder, store, k=1)
    assert "5.1 Bleeding Hazard" in result.hits[0].text
