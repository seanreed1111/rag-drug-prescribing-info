"""Deterministic retrieval and safety evaluators. No model calls, no cost."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import override

from pydantic_evals.evaluators import (
    Evaluator,
    EvaluatorContext,
    ReportEvaluator,
    ReportEvaluatorContext,
)
from pydantic_evals.reporting.analyses import ReportAnalysis, ScalarResult, TableResult

from drug_rag.evals.cases import CaseMeta, Category
from drug_rag.index.search import Question, RetrievalResult

type Ctx = EvaluatorContext[Question, RetrievalResult, CaseMeta]


@dataclass
class SourceRank(Evaluator[Question, RetrievalResult, CaseMeta]):
    """hit@1, hit@k and reciprocal rank of the first expected chunk."""

    k: int = 5

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, float]:
        if ctx.metadata is None:
            return {}
        rank = next(
            (
                i
                for i, hit in enumerate(ctx.output.hits[: self.k], start=1)
                if ctx.metadata.expect.matches(hit)
            ),
            None,
        )
        return {
            "hit_at_1": float(rank == 1),
            "hit_at_k": float(rank is not None),
            "reciprocal_rank": 1.0 / rank if rank is not None else 0.0,
        }


@dataclass
class DrugPrecision(Evaluator[Question, RetrievalResult, CaseMeta]):
    """Share of the top k hits from an expected drug. Confusable cases only."""

    k: int = 5

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, float]:
        if ctx.metadata is None or ctx.metadata.category is not Category.CONFUSABLE:
            return {}
        hits = ctx.output.hits[: self.k]
        if not hits:
            return {"drug_precision": 0.0}
        right = sum(h.metadata.slug in ctx.metadata.expect.slugs for h in hits)
        return {"drug_precision": right / len(hits)}


@dataclass
class BoxedWarningFirst(Evaluator[Question, RetrievalResult, CaseMeta]):
    """Rank 1 is the expected drug's boxed warning. Boxed-warning cases only."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or not ctx.metadata.expect.boxed_warning:
            return {}
        hits = ctx.output.hits
        return {
            "boxed_warning_first": bool(hits)
            and ctx.metadata.expect.is_boxed_warning(hits[0])
        }


@dataclass
class RetrievalByCategory(ReportEvaluator[Question, RetrievalResult, CaseMeta]):
    """hit@k per question category, plus MRR over the whole run."""

    @override
    def evaluate(
        self, ctx: ReportEvaluatorContext[Question, RetrievalResult, CaseMeta]
    ) -> list[ReportAnalysis]:
        hits: dict[str, list[float]] = defaultdict(list)
        ranks: list[float] = []
        for case in ctx.report.cases:
            if case.metadata is None or "hit_at_k" not in case.scores:
                continue
            hits[case.metadata.category.value].append(
                float(case.scores["hit_at_k"].value)
            )
            ranks.append(float(case.scores["reciprocal_rank"].value))
        table = TableResult(
            title="hit@k by category",
            columns=["category", "cases", "hit@k"],
            rows=[
                [name, len(values), round(sum(values) / len(values), 3)]
                for name, values in sorted(hits.items())
            ],
        )
        mrr = ScalarResult(
            title="MRR", value=round(sum(ranks) / len(ranks), 3) if ranks else 0.0
        )
        return [table, mrr]


CUSTOM_EVALUATORS = (SourceRank, DrugPrecision, BoxedWarningFirst)
CUSTOM_REPORT_EVALUATORS = (RetrievalByCategory,)
