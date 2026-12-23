"""Drug filter and reranking on the retrieval path. No Cohere calls."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast

import cohere
import pytest
from cohere.errors import TooManyRequestsError

from drug_rag.index.drugs import DrugMatcher, UnknownDrugError
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.index.rerank import CohereReranker, Ranked
from drug_rag.index.search import Question, retrieve
from drug_rag.plan.aliases import Aliases, load_aliases
from drug_rag.plan.analyze import Analyzer
from drug_rag.settings import Settings
from drug_rag.sources.catalog import load_catalog
from tests.test_index import _catalog, _store, _write_label

CATALOG = load_catalog()


def _slugs_for(generic: str) -> set[str]:
    return {label.slug for label in CATALOG.labels if label.generic == generic}


@pytest.fixture(scope="module")
def drugs() -> DrugMatcher:
    return DrugMatcher(CATALOG)


def test_generic_names_every_brand_that_shares_it(drugs: DrugMatcher) -> None:
    semaglutide = _slugs_for("semaglutide")
    assert len(semaglutide) >= 2
    assert drugs.mentioned("Can semaglutide cause pancreatitis?") == semaglutide


def test_brand_matches_only_that_label(drugs: DrugMatcher) -> None:
    assert drugs.mentioned("What is OZEMPIC approved for?") == {"ozempic"}
    assert drugs.mentioned("Mounjaro or Ozempic?") == {"mounjaro", "ozempic"}


def test_ingredients_of_a_combination_count(drugs: DrugMatcher) -> None:
    entresto = {label.slug for label in CATALOG.labels if label.brand == "Entresto"}
    assert entresto <= drugs.mentioned("Is valsartan in this?")
    assert entresto <= drugs.mentioned("sacubitril/valsartan dosing")


def test_names_match_as_whole_words(drugs: DrugMatcher) -> None:
    assert drugs.mentioned("Ozempics and nonozempic things") == frozenset()
    assert drugs.mentioned("What are the side effects of lisinopril?") == frozenset()


def test_a_picked_drug_must_be_indexed(drugs: DrugMatcher) -> None:
    assert drugs.named("ozempic") == {"ozempic"}
    with pytest.raises(UnknownDrugError):
        drugs.named("lisinopril")


def test_picked_drug_wins_over_names_in_the_text() -> None:
    analyzer = Analyzer(CATALOG, load_aliases())
    got = analyzer.analyze("Ozempic versus Mounjaro?", drug="Mounjaro", indication=None)
    assert got.slugs == ("mounjaro",)


class FakeReranker:
    """Puts the chunks whose text has the word first, in their original order."""

    model = "fake-rerank"

    def __init__(self, word: str) -> None:
        self.word = word
        self.calls: list[int] = []

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]:
        self.calls.append(len(documents))
        order = sorted(
            range(len(documents)), key=lambda i: self.word not in documents[i]
        )
        return [
            Ranked(index=i, score=1.0 if self.word in documents[i] else 0.0)
            for i in order[:top_n]
        ]


async def test_rerank_reorders_a_larger_candidate_pool(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)
    reranker = FakeReranker("hematoma")

    result = await retrieve(
        Question(text="What is examplol used for?"),
        embedder,
        store,
        k=2,
        analyzer=Analyzer(_catalog("examplol"), Aliases(), skips_planning=True),
        reranker=reranker,
        candidates=10,
    )
    assert reranker.calls == [10]
    assert len(result.hits) == 2
    assert "hematoma" in result.hits[0].text
    assert result.hits[0].rerank_score == 1.0


async def test_without_a_reranker_order_is_vector_order(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)
    result = await retrieve(Question(text="dosage"), embedder, store, k=3)
    distances = [h.distance or 0.0 for h in result.hits]
    assert distances == sorted(distances)
    assert all(h.rerank_score is None for h in result.hits)
    assert result.drug_filter == []


class FakeCohereRerank:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.top_ns: list[int] = []

    async def rerank(self, **kw: Any) -> SimpleNamespace:
        if self.failures:
            self.failures -= 1
            raise TooManyRequestsError(body=None)
        self.top_ns.append(kw["top_n"])
        results = [
            SimpleNamespace(index=i, relevance_score=1.0 - i / 10)
            for i in reversed(range(kw["top_n"]))
        ]
        return SimpleNamespace(results=results)


async def test_cohere_reranker_retries_rate_limits_and_caps_top_n() -> None:
    fake = FakeCohereRerank(failures=2)
    reranker = CohereReranker(
        cast(cohere.AsyncClientV2, fake), model="rerank-v5.0-fast", max_wait_seconds=0
    )
    ranked = await reranker.rerank("q", ["a", "b", "c"], top_n=5)
    assert fake.top_ns == [3]
    assert [r.index for r in ranked] == [2, 1, 0]
    assert await reranker.rerank("q", [], top_n=5) == []
