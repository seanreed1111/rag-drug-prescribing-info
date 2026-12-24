"""Hybrid retrieval: BM25 and vector candidates fused by reciprocal rank before the rerank."""

from __future__ import annotations

from collections.abc import Sequence
from typing import override

import pytest

from drug_rag import wiring
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.fuse import ReciprocalRankFusion
from drug_rag.index.ingest import ingest
from drug_rag.index.keyword import Bm25Index, KeywordIndexMissingError
from drug_rag.index.rerank import Ranked
from drug_rag.index.search import Question, retrieve
from drug_rag.index.store import ChromaStore
from drug_rag.settings import Settings
from tests.test_index import _catalog, _write_label

WORD = "bruising"


class MisleadingEmbedder(HashingEmbedder):
    """Puts every passage that has WORD as far from every query as it can be.

    It stands in for an embedding that misses an exact term: vector search alone
    never finds the one passage that answers the question.
    """

    def _point(self, far: bool) -> list[float]:
        vector = [0.0] * 256
        vector[1 if far else 0] = 1.0
        return vector

    @override
    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._point(WORD in t) for t in texts]

    @override
    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._point(False) for _ in texts]


class WordReranker:
    """Scores a passage 0.9 when it has WORD, else 0.1."""

    model = "word"

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]:
        ranked = sorted(
            (
                Ranked(index=i, score=0.9 if WORD in d else 0.1)
                for i, d in enumerate(documents)
            ),
            key=lambda r: r.score,
            reverse=True,
        )
        return ranked[:top_n]


async def _indexed(settings: Settings, xml: bytes) -> tuple[ChromaStore, Bm25Index]:
    manifest = _write_label(settings.data_dir, xml)
    store = ChromaStore(
        settings.chroma_dir, collection_name="test", embed_model="hashing-256"
    )
    await ingest(_catalog("examplol"), manifest, settings, MisleadingEmbedder(), store)
    return store, Bm25Index.load(settings.bm25_dir)


def test_rrf_rewards_agreement_and_keeps_single_list_hits() -> None:
    fused = ReciprocalRankFusion(k=60).fuse([["a", "b", "c"], ["c", "d"]])
    assert [f.id for f in fused] == ["c", "a", "b", "d"]  # b and d tie; b came first
    assert fused[0].score == pytest.approx(1 / 63 + 1 / 61)


def test_rrf_ties_keep_the_first_list_first() -> None:
    assert [f.id for f in ReciprocalRankFusion().fuse([["v"], ["w"]])] == ["v", "w"]


def test_rrf_counts_a_repeated_id_once_per_list() -> None:
    fused = ReciprocalRankFusion(k=0).fuse([["a", "a", "b"]])
    assert [(f.id, f.score) for f in fused] == [("a", 1.0), ("b", 0.5)]


async def test_keyword_search_finds_what_vector_search_misses(
    settings: Settings, examplol_xml: bytes
) -> None:
    store, keyword = await _indexed(settings, examplol_xml)
    question = Question(text=f"Does examplol cause {WORD}?")
    embedder = MisleadingEmbedder()

    vector_only = await retrieve(question, embedder, store, k=3)
    assert all(WORD not in h.text for h in vector_only.hits)

    hybrid = await retrieve(question, embedder, store, k=3, keyword=keyword)
    found = [h for h in hybrid.hits if WORD in h.text]
    assert len(found) == 1
    assert found[0].distance is None
    assert found[0].keyword_score is not None and found[0].keyword_score > 0
    assert [h.fused_score for h in hybrid.hits] == sorted(
        (h.fused_score for h in hybrid.hits), reverse=True
    )


async def test_reranker_sees_fused_candidates(
    settings: Settings, examplol_xml: bytes
) -> None:
    store, keyword = await _indexed(settings, examplol_xml)
    result = await retrieve(
        Question(text=f"Does examplol cause {WORD}?"),
        MisleadingEmbedder(),
        store,
        k=2,
        reranker=WordReranker(),
        keyword=keyword,
        candidates=4,
    )
    assert WORD in result.hits[0].text
    assert result.hits[0].rerank_score == 0.9
    assert result.hits[0].metadata.section_number == "6"


async def test_found_by_both_keeps_both_scores(
    settings: Settings, examplol_xml: bytes
) -> None:
    store, keyword = await _indexed(settings, examplol_xml)
    # Every passage without WORD sits at the same point, so the vector order among
    # them is arbitrary. Ask for more than the label has, so the vector list holds
    # all of them and the test doesn't depend on which ones Chroma returns first.
    k = store.info().total_chunks + 5
    result = await retrieve(
        Question(text="pretend thrombosis"),
        MisleadingEmbedder(),
        store,
        k=k,
        keyword=keyword,
    )
    both = [
        h for h in result.hits if h.distance is not None and h.keyword_score is not None
    ]
    assert both, "a passage near the query vector that also has the words"


def test_wiring_loads_the_index_unless_skipped(settings: Settings) -> None:
    with pytest.raises(KeywordIndexMissingError, match="drug-rag ingest"):
        wiring.keyword_index(settings)
    skipped = settings.model_copy(update={"skips_bm25": True})
    assert wiring.keyword_index(skipped) is None
