"""The per-search floor, the one bounded retry and partial answers. No paid calls."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from drug_rag.answer import checks
from drug_rag.answer.answer import (
    FOOTER,
    NOT_FOUND_LINE,
    TIMED_OUT,
    WEAK_MATCH,
    Answerer,
)
from drug_rag.answer.citing import Reply, Source, Span
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.rerank import Ranked
from drug_rag.index.search import Question, RetrievalResult, retrieve
from drug_rag.plan.aliases import Aliases
from drug_rag.plan.analyze import Analyzer
from drug_rag.plan.planner import QueryPlan, SubQuery
from drug_rag.settings import Settings
from tests.fakes import Respond, ScriptedModel, ScriptedPlanner, answer
from tests.test_planner import TWO, CountingEmbedder, _two_label_store

ONE = "What does Alphamab say about serious infections?"
BOTH = "Compare the serious infections warnings of Alphamab and Betanib."


@dataclass
class StagedReranker:
    """Scores every document of a query with the next score for that query's drug.

    ``scores`` maps a brand (found in the query) to its score on each call in turn;
    the last score repeats. Records each call's query and how many documents it got.
    """

    scores: dict[str, list[float]]
    calls: list[tuple[str, int]] = field(default_factory=list)
    model: str = "staged"
    _seen: Counter[str] = field(default_factory=Counter)

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]:
        self.calls.append((query, len(documents)))
        brand = next((b for b in self.scores if query.startswith(f"{b}:")), None)
        if brand is None:
            brand = next((b for b in self.scores if b in query), "")
        steps = self.scores.get(brand, [0.9])
        score = steps[min(self._seen[brand], len(steps) - 1)]
        self._seen[brand] += 1
        n = min(top_n, len(documents))
        return [Ranked(index=i, score=score - i / 100) for i in range(n)]


async def _retrieve(
    settings: Settings,
    text: str,
    reranker: StagedReranker,
    *,
    retry_candidates: int | None = 50,
    planner: ScriptedPlanner | None = None,
) -> RetrievalResult:
    return await retrieve(
        Question(text=text),
        CountingEmbedder(),
        await _two_label_store(settings),
        k=4,
        analyzer=Analyzer(TWO, Aliases()),
        planner=planner,
        reranker=reranker,
        candidates=2,
        min_rerank_score=0.5,
        retry_candidates=retry_candidates,
    )


async def test_a_weak_search_is_retried_once_with_a_wider_pool(
    settings: Settings,
) -> None:
    embedder = CountingEmbedder()
    reranker = StagedReranker({"Alphamab": [0.2, 0.8]})
    got = await retrieve(
        Question(text=ONE),
        embedder,
        await _two_label_store(settings),
        k=1,
        analyzer=Analyzer(TWO, Aliases()),
        reranker=reranker,
        candidates=2,
        min_rerank_score=0.5,
        retry_candidates=50,
    )
    assert embedder.batches == [1]  # the retry reuses the query vector
    assert [n for _, n in reranker.calls] == [2, 4]  # 4 chunks is all Alphamab has
    assert got.search_scores == [0.2]
    (record,) = got.retries
    assert record.slugs == ["alphamab"] and record.reason == "weak"
    assert record.first_score == 0.2 and record.retry_score == 0.8
    assert record.candidates == 50 and record.rescued
    assert got.hits and not got.abstained and got.not_found == []


async def test_a_search_still_weak_after_its_retry_abstains(
    settings: Settings,
) -> None:
    reranker = StagedReranker({"Alphamab": [0.2, 0.3]})
    got = await _retrieve(settings, ONE, reranker)
    assert got.abstained and got.hits == []
    assert len(reranker.calls) == 2  # one retry, never a second
    assert not got.retries[0].rescued
    assert got.search_scores == [0.2]


async def test_without_a_retry_a_weak_search_is_dropped_at_once(
    settings: Settings,
) -> None:
    reranker = StagedReranker({"Alphamab": [0.2, 0.9]})
    got = await _retrieve(settings, ONE, reranker, retry_candidates=None)
    assert got.abstained and got.retries == []
    assert len(reranker.calls) == 1


async def test_a_strong_search_is_never_retried(settings: Settings) -> None:
    reranker = StagedReranker({"Alphamab": [0.9]})
    got = await _retrieve(settings, ONE, reranker)
    assert got.retries == [] and len(reranker.calls) == 1
    assert got.must_cite == []  # one drug: the usual checks are enough


async def test_a_drug_still_weak_after_its_retry_is_not_found(
    settings: Settings,
) -> None:
    reranker = StagedReranker({"Alphamab": [0.9], "Betanib": [0.1, 0.2]})
    got = await _retrieve(settings, BOTH, reranker)
    assert got.not_found == ["Betanib"]
    assert {h.metadata.slug for h in got.hits} == {"alphamab"}
    assert [r.slugs for r in got.retries] == [["betanib"]]
    assert got.must_cite == []
    assert not got.abstained


async def test_both_drugs_found_must_both_be_cited(settings: Settings) -> None:
    reranker = StagedReranker({"Alphamab": [0.9], "Betanib": [0.1, 0.8]})
    got = await _retrieve(settings, BOTH, reranker)
    assert got.retries[0].rescued
    assert got.must_cite == ["alphamab", "betanib"]
    assert got.not_found == []


async def test_a_retry_drops_the_section_filter(settings: Settings) -> None:
    question = "What do the Alphamab and Betanib labels say about pregnancy?"
    plan = QueryPlan(
        sub_queries=[
            SubQuery(drug="alphamab", sections=["8"], facet="pregnancy"),
            SubQuery(drug="betanib", sections=["8"], facet="pregnancy"),
        ]
    )
    reranker = StagedReranker({"Alphamab": [0.9], "Betanib": [0.1, 0.8]})
    got = await _retrieve(settings, question, reranker, planner=ScriptedPlanner(plan))
    (record,) = got.retries
    assert record.dropped_section_filter
    betanib = [n for q, n in reranker.calls if q.startswith("Betanib:")]
    assert betanib == [2, 4]  # section 8 and the boxed warning, then every chunk


def _cite(slugs: Sequence[str]) -> Respond:
    """Replies with one sentence per drug, citing that drug's first passage."""

    def respond(sources: Sequence[Source], question: str) -> Reply:
        pieces: list[tuple[str, Span]] = []
        for slug in slugs:
            i = next(
                i for i, s in enumerate(sources) if s.title.lower().startswith(slug)
            )
            pieces.append((f"The {slug.title()} label covers this. ", Span(i, 0, 1)))
        return answer(*pieces)

    return respond


def _answerer(
    settings: Settings,
    reranker: StagedReranker,
    model: ScriptedModel,
    *,
    deadline_seconds: float | None = None,
) -> Answerer:
    async def retriever(question: Question) -> RetrievalResult:
        return await _retrieve(settings, question.text, reranker)

    return Answerer(
        retriever,
        model,
        drugs=DrugMatcher(TWO),
        deadline_seconds=deadline_seconds,
    )


async def test_an_answer_says_which_drug_it_couldnt_find(settings: Settings) -> None:
    reranker = StagedReranker({"Alphamab": [0.9], "Betanib": [0.1, 0.2]})
    model = ScriptedModel(_cite(["alphamab"]))
    got = await _answerer(settings, reranker, model).answer(Question(text=BOTH))
    assert not got.answer.refused
    assert got.answer.not_found == ["Betanib"]
    line = NOT_FOUND_LINE.format(brand="Betanib")
    assert got.answer.text.endswith(f"{line}\n\n{FOOTER}")
    assert got.retrieval_retried


async def test_an_answer_that_skips_a_found_drug_is_retried(
    settings: Settings,
) -> None:
    reranker = StagedReranker({"Alphamab": [0.9], "Betanib": [0.9]})
    replies = iter([["alphamab"], ["alphamab", "betanib"]])
    model = ScriptedModel(lambda s, q: _cite(next(replies))(s, q))
    got = await _answerer(settings, reranker, model).answer(Question(text=BOTH))
    assert [p.kind for p in got.first_try] == [checks.ProblemKind.DRUG_NOT_COVERED]
    assert "Betanib" in (model.feedback[1] or "")
    assert not got.answer.refused and got.problems == []


async def test_abstaining_refuses_without_asking_the_model(
    settings: Settings,
) -> None:
    reranker = StagedReranker({"Alphamab": [0.2, 0.3]})
    model = ScriptedModel(_cite(["alphamab"]))
    got = await _answerer(settings, reranker, model).answer(Question(text=ONE))
    assert got.abstained and got.answer.text == f"{WEAK_MATCH}\n\n{FOOTER}"
    assert got.top_rerank_score == 0.2
    assert model.calls == []


async def test_a_request_past_its_deadline_is_refused(settings: Settings) -> None:
    async def slow(question: Question) -> RetrievalResult:
        await asyncio.sleep(1)
        raise AssertionError("not reached")

    answerer = Answerer(
        slow,
        ScriptedModel(_cite([])),
        drugs=DrugMatcher(TWO),
        deadline_seconds=0.01,
    )
    got = await answerer.answer(Question(text=ONE))
    assert got.timed_out and got.answer.refused
    assert got.answer.text == f"{TIMED_OUT}\n\n{FOOTER}"


def test_settings_turn_the_retry_off_and_set_the_deadline(
    settings: Settings,
) -> None:
    assert settings.skips_retrieval_retry is False
    assert settings.retry_candidates == 100
    assert settings.request_deadline_seconds == 60.0
