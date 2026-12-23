"""The BM25 keyword index: tokenizing, filters, saving, and staying in step with Chroma."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from uuid import UUID

import pytest

from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import IncompleteIndexError, check_completeness, ingest
from drug_rag.index.keyword import (
    Bm25Index,
    KeywordIndexMissingError,
    tokenize,
)
from drug_rag.index.store import ChromaStore, SectionFilter
from drug_rag.parse.chunk import Chunk, ChunkMetadata
from drug_rag.parse.spl import SectionKind
from drug_rag.settings import Settings
from tests.test_index import _catalog, _write_label


def _chunk(
    slug: str,
    number: str | None,
    text: str,
    *,
    kind: SectionKind = SectionKind.SECTION,
) -> Chunk:
    meta = ChunkMetadata(
        slug=slug,
        brand=slug.title(),
        generic=f"{slug}ine",
        set_id=UUID(int=len(slug)),
        version=1,
        effective_date=dt.date(2026, 1, 1),
        section_id=f"{slug}-{number}",
        loinc_code="42229-5",
        kind=kind,
        section_number=number,
        section_title=f"Section {number}",
        is_boxed_warning=kind is SectionKind.BOXED_WARNING,
        part=1,
        parts=1,
    )
    return Chunk(id=f"{slug}:{number or kind.value}", text=text, metadata=meta)


CHUNKS = [
    _chunk(
        "eliquis", "2.1", "Eliquis > 2.1 Recommended Dosage\n\nTake 5 mg twice daily."
    ),
    _chunk(
        "eliquis",
        "2.2",
        "Eliquis > 2.2 Dose Adjustments\n\nReduce to 2.5 mg twice daily in patients "
        "with at least two of: age 80 years or older, body weight 60 kg or less.",
    ),
    _chunk(
        "eliquis", "5.1", "Eliquis > 5.1 Bleeding Risk\n\nEliquis increases bleeding."
    ),
    _chunk(
        "eliquis",
        None,
        "Eliquis > WARNING\n\nPremature discontinuation increases thrombotic risk.",
        kind=SectionKind.BOXED_WARNING,
    ),
    _chunk(
        "xarelto", "2.1", "Xarelto > 2.1 Dosage\n\nTake 20 mg once daily with food."
    ),
    _chunk(
        "jardiance",
        "2.1",
        "Jardiance > 2.1 Dosage\n\nThe dose is 10 mcg, not 1,000 mg.",
    ),
]


def test_tokenize_keeps_doses_section_numbers_and_drug_names() -> None:
    assert tokenize("Reduce Eliquis® to 2.5mg (see 5.1) in 1,000 patients") == [
        "reduce",
        "eliquis",
        "2.5",
        "mg",
        "see",
        "5.1",
        "1000",
        "patients",
    ]
    assert tokenize("sacubitril/valsartan 24/26 mg") == [
        "sacubitril",
        "valsartan",
        "24",
        "26",
        "mg",
    ]
    assert tokenize("10 µg or 10 μg or 10 mcg") == [
        "10",
        "mcg",
        "10",
        "mcg",
        "10",
        "mcg",
    ]


def test_tokenize_drops_question_words_but_keeps_negation() -> None:
    assert tokenize("What is the dose of Xarelto when not taken with food?") == [
        "dose",
        "xarelto",
        "not",
        "taken",
        "with",
        "food",
    ]


def test_exact_dose_ranks_first() -> None:
    index = Bm25Index.build(CHUNKS)
    hits = index.query("2.5 mg dose", k=3)
    assert hits[0].id == "eliquis:2.2"
    assert all(h.score > 0 for h in hits)


def test_query_respects_drug_filter() -> None:
    index = Bm25Index.build(CHUNKS)
    hits = index.query("mg daily", k=10, slugs=["xarelto"])
    assert [h.id for h in hits] == ["xarelto:2.1"]


def test_section_filter_keeps_boxed_warnings_like_chroma() -> None:
    index = Bm25Index.build(CHUNKS)
    hits = index.query(
        "Eliquis bleeding thrombotic dosage",
        k=10,
        slugs=["eliquis"],
        sections=SectionFilter(("5",)),
    )
    assert {h.id for h in hits} == {"eliquis:5.1", "eliquis:boxed_warning"}


def test_section_filter_matching_nothing_is_dropped() -> None:
    index = Bm25Index.build(CHUNKS)
    hits = index.query("mg", k=10, slugs=["eliquis"], sections=SectionFilter(("17",)))
    assert {h.id for h in hits} == {"eliquis:2.1", "eliquis:2.2"}


def test_unknown_words_find_nothing() -> None:
    index = Bm25Index.build(CHUNKS)
    assert index.query("what is the", k=5) == []
    assert index.query("zzzunknown", k=5) == []


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    index = Bm25Index.build(CHUNKS)
    index.save(tmp_path / "bm25")
    loaded = Bm25Index.load(tmp_path / "bm25")
    assert loaded.digest == index.digest
    assert [h.id for h in loaded.query("2.5 mg", k=2)] == [
        h.id for h in index.query("2.5 mg", k=2)
    ]
    assert not (tmp_path / "bm25.tmp").exists()


def test_load_refuses_missing_or_old_tokenizer(tmp_path: Path) -> None:
    with pytest.raises(KeywordIndexMissingError, match="drug-rag ingest"):
        Bm25Index.load(tmp_path / "bm25")
    Bm25Index.build(CHUNKS).save(tmp_path / "bm25")
    meta = tmp_path / "bm25" / "drug_rag.json"
    meta.write_text(json.dumps(json.loads(meta.read_text()) | {"tokenizer_version": 0}))
    with pytest.raises(KeywordIndexMissingError, match="tokenizer"):
        Bm25Index.load(tmp_path / "bm25")


def _store(settings: Settings) -> ChromaStore:
    return ChromaStore(
        settings.chroma_dir, collection_name="test", embed_model="hashing-256"
    )


async def test_ingest_builds_keyword_index_then_skips_it(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    store = _store(settings)
    first = await ingest(
        _catalog("examplol"), manifest, settings, HashingEmbedder(), store
    )
    assert first.keyword_chunks == store.info().total_chunks
    index = Bm25Index.load(settings.bm25_dir)
    assert index.query("pretend bruising", k=1)[0].metadata.section_number == "6"

    again = await ingest(
        _catalog("examplol"), manifest, settings, HashingEmbedder(), store
    )
    assert again.keyword_chunks is None


async def test_completeness_fails_when_keyword_index_is_stale(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, HashingEmbedder(), store)
    Bm25Index.build(CHUNKS).save(settings.bm25_dir)
    with pytest.raises(IncompleteIndexError) as caught:
        check_completeness(
            _catalog("examplol"),
            manifest,
            store,
            embed_model="hashing-256",
            keyword_dir=settings.bm25_dir,
        )
    assert caught.value.problems == [
        "keyword index holds other chunks than the vector store"
    ]
