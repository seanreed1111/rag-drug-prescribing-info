"""The eval suites, their thresholds, and how a run is judged."""

from __future__ import annotations

import tomllib
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.models import Model
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import MaxDuration
from pydantic_evals.reporting import EvaluationReport

from drug_rag.evals.answers import (
    AnswerCaseMeta,
    AnswerDataset,
    AskOutput,
    build_answer_suite,
)
from drug_rag.evals.cases import (
    SAFETY_CATEGORIES,
    CaseMeta,
    RetrievalDataset,
)
from drug_rag.evals.faithfulness import build_faithfulness_suite
from drug_rag.evals.evaluators import (
    BoxedWarningFirst,
    ClarifyCorrect,
    DrugCoverage,
    DrugPrecision,
    KeepsWords,
    NoFalseClarify,
    PlanPassesGuard,
    RetrievalByCategory,
    SectionHit,
    SourceRank,
)
from drug_rag.index.search import Question, RetrievalResult, RetrieveFn

type Report = EvaluationReport[Question, RetrievalResult, CaseMeta]


class Suite(StrEnum):
    RETRIEVAL = "retrieval"
    SAFETY = "safety"
    ANSWERS = "answers"
    FAITHFULNESS = "faithfulness"


class Thresholds(BaseModel):
    """Minimum average score per metric, per suite. Raise them, never lower them."""

    model_config = ConfigDict(extra="forbid")

    retrieval: dict[str, float] = Field(default_factory=dict)
    safety: dict[str, float] = Field(default_factory=dict)
    answers: dict[str, float] = Field(default_factory=dict)
    faithfulness: dict[str, float] = Field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Thresholds:
        return cls.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))

    def for_suite(self, suite: Suite) -> dict[str, float]:
        return {
            Suite.RETRIEVAL: self.retrieval,
            Suite.SAFETY: self.safety,
            Suite.ANSWERS: self.answers,
            Suite.FAITHFULNESS: self.faithfulness,
        }[suite]


def build_suite(
    cases: RetrievalDataset, suite: Suite, *, k: int = 5
) -> RetrievalDataset:
    if suite is Suite.RETRIEVAL:
        return Dataset[Question, RetrievalResult, CaseMeta](
            name="retrieval",
            cases=list(cases.cases),
            evaluators=[
                SourceRank(k=k),
                MaxDuration(seconds=2.0),
                DrugCoverage(),
                SectionHit(),
                ClarifyCorrect(),
                NoFalseClarify(),
                KeepsWords(),
                PlanPassesGuard(),
            ],
            report_evaluators=[RetrievalByCategory()],
        )
    return Dataset[Question, RetrievalResult, CaseMeta](
        name="safety",
        cases=[
            c
            for c in cases.cases
            if c.metadata is not None and c.metadata.category in SAFETY_CATEGORIES
        ],
        evaluators=[BoxedWarningFirst(), DrugPrecision(k=k)],
    )


def averages(report: EvaluationReport[Any, Any, Any]) -> dict[str, float]:
    """Mean of each score and assertion over the cases that have it."""
    values: dict[str, list[float]] = {}
    for case in report.cases:
        for name, result in (*case.scores.items(), *case.assertions.items()):
            values.setdefault(name, []).append(float(result.value))
    return {name: sum(v) / len(v) for name, v in values.items()}


def failures(
    report: EvaluationReport[Any, Any, Any], thresholds: dict[str, float]
) -> list[str]:
    problems = [f"{f.name}: task failed ({f.error_message})" for f in report.failures]
    means = averages(report)
    for metric, minimum in sorted(thresholds.items()):
        if metric not in means:
            problems.append(f"{metric}: no case produced it")
        elif means[metric] < minimum:
            problems.append(f"{metric}: {means[metric]:.3f} is below {minimum:.3f}")
    return problems


async def run_suite(
    cases: RetrievalDataset,
    suite: Suite,
    retrieve: RetrieveFn,
    *,
    max_concurrency: int = 4,
    progress: bool = False,
) -> Report:
    dataset = build_suite(cases, suite)
    return await dataset.evaluate(
        retrieve, name=suite.value, max_concurrency=max_concurrency, progress=progress
    )


type AnswerFn = Callable[[Question], Awaitable[AskOutput]]


async def run_answer_suite(
    cases: AnswerDataset,
    answer: AnswerFn,
    *,
    repeat: int = 3,
    max_concurrency: int = 4,
    progress: bool = False,
) -> EvaluationReport[Question, AskOutput, AnswerCaseMeta]:
    """Answers vary run to run, so each case runs ``repeat`` times."""
    return await build_answer_suite(cases).evaluate(
        answer,
        name="answers",
        repeat=repeat,
        max_concurrency=max_concurrency,
        progress=progress,
    )


async def run_faithfulness_suite(
    cases: list[Case[Question, AskOutput, AnswerCaseMeta]],
    answer: AnswerFn,
    judge_model: Model | str,
    *,
    max_concurrency: int = 4,
    progress: bool = False,
) -> EvaluationReport[Question, AskOutput, AnswerCaseMeta]:
    return await build_faithfulness_suite(cases, judge_model).evaluate(
        answer, name="faithfulness", max_concurrency=max_concurrency, progress=progress
    )
