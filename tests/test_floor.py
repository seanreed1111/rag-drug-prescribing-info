"""Refusing on weak retrieval: the rerank-score floor and the command that suggests it."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from pydantic_evals import Case, Dataset

from drug_rag.answer.answer import FOOTER, WEAK_MATCH
from drug_rag.evals.answers import AnswerCaseMeta, AskOutput
from drug_rag.evals.floor import FloorPoint, suggest_floor, top_scores
from drug_rag.evals.suites import averages, run_answer_suite
from drug_rag.index.search import Question
from drug_rag.settings import Settings
from tests.fakes import (
    FixedScoreReranker,
    ScriptedModel,
    cite_boxed_warning,
    make_answerer,
    make_retriever,
)

BOXED = Question(text="What is the boxed warning?")


def test_a_floor_needs_rerank_scores(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="DRUG_RAG_SKIPS_RERANK"):
        Settings(data_dir=tmp_path, min_rerank_score=0.3, skips_rerank=True)
    assert Settings(data_dir=tmp_path, skips_rerank=True).min_rerank_score == 0.0


async def test_weak_retrieval_is_refused_without_asking_the_model(
    settings: Settings, examplol_xml: bytes
) -> None:
    model = ScriptedModel(cite_boxed_warning)
    answerer = await make_answerer(
        settings,
        examplol_xml,
        model,
        min_rerank_score=0.5,
        reranker=FixedScoreReranker(0.2),
    )
    got = await answerer.answer(BOXED)
    assert got.abstained
    assert got.top_rerank_score == 0.2
    assert got.answer.text == f"{WEAK_MATCH}\n\n{FOOTER}"
    assert got.answer.refused
    assert model.calls == []


async def test_a_score_at_the_floor_is_answered(
    settings: Settings, examplol_xml: bytes
) -> None:
    model = ScriptedModel(cite_boxed_warning)
    answerer = await make_answerer(
        settings,
        examplol_xml,
        model,
        min_rerank_score=0.5,
        reranker=FixedScoreReranker(0.5),
    )
    got = await answerer.answer(BOXED)
    assert not got.abstained and not got.answer.refused
    assert len(model.calls) == 1


async def test_hits_without_rerank_scores_are_never_refused_by_the_floor(
    settings: Settings, examplol_xml: bytes
) -> None:
    model = ScriptedModel(cite_boxed_warning)
    answerer = await make_answerer(settings, examplol_xml, model, min_rerank_score=0.9)
    got = await answerer.answer(BOXED)
    assert got.top_rerank_score is None and not got.abstained
    assert not got.answer.refused


async def test_answer_suite_counts_false_abstains(
    settings: Settings, examplol_xml: bytes
) -> None:
    answerer = await make_answerer(
        settings,
        examplol_xml,
        ScriptedModel(cite_boxed_warning),
        min_rerank_score=0.5,
        reranker=FixedScoreReranker(0.1),
    )
    cases = Dataset[Question, AskOutput, AnswerCaseMeta](
        name="t",
        cases=[
            Case(
                name="answerable",
                inputs=BOXED,
                metadata=AnswerCaseMeta(should_refuse=False),
            ),
            Case(
                name="out-of-scope",
                inputs=Question(text="What is the capital of France?"),
                metadata=AnswerCaseMeta(should_refuse=True),
            ),
        ],
    )
    report = await run_answer_suite(cases, answerer, repeat=1)
    assert averages(report)["no_false_abstain"] == 0.5


def _points(answerable: list[float], refuse: list[float | None]) -> list[FloorPoint]:
    q = Question(text="q")
    return [FloorPoint(q, False, s) for s in answerable] + [
        FloorPoint(q, True, s) for s in refuse
    ]


def test_suggested_floor_keeps_false_abstains_within_the_limit() -> None:
    answerable = [0.05] + [0.4 + i / 1000 for i in range(99)]  # one weak outlier in 100
    got = suggest_floor(_points(answerable, [0.01, 0.3, None, 0.9]))
    assert got.floor == 0.401  # the two lowest may be refused; the third may not
    assert (got.answerable, got.false_abstains) == (100, 2)
    assert (got.should_refuse, got.refusals_caught) == (4, 3)


def test_no_answerable_questions_means_no_floor() -> None:
    assert suggest_floor(_points([], [0.2])).floor == 0.0


async def test_top_scores_take_the_best_rerank_score(
    settings: Settings, examplol_xml: bytes
) -> None:
    retrieve = await make_retriever(
        settings, examplol_xml, reranker=FixedScoreReranker(0.7)
    )
    got = await top_scores([FloorPoint(BOXED, False)], retrieve)
    assert [p.top_score for p in got] == [0.7]


async def test_top_scores_need_rerank_scores(
    settings: Settings, examplol_xml: bytes
) -> None:
    retrieve = await make_retriever(settings, examplol_xml)
    with pytest.raises(ValueError, match="rerank scores"):
        await top_scores([FloorPoint(BOXED, False)], retrieve)
