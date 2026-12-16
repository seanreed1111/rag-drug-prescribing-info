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

from drug_rag.evals.cases import (
    SECTION_CATEGORIES,
    CaseMeta,
    Category,
)
from drug_rag.index.search import Question, RetrievalResult

type Ctx = EvaluatorContext[Question, RetrievalResult, CaseMeta]


@dataclass
class SourceRank(Evaluator[Question, RetrievalResult, CaseMeta]):
    """hit@1, hit@k and reciprocal rank of the first expected chunk."""

    k: int = 5

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, float]:
        if ctx.metadata is None or ctx.metadata.expect is None:
            return {}
        expect = ctx.metadata.expect
        rank = next(
            (
                i
                for i, hit in enumerate(ctx.output.hits[: self.k], start=1)
                if expect.matches(hit)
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
        meta = ctx.metadata
        if (
            meta is None
            or meta.expect is None
            or meta.category is not Category.CONFUSABLE
        ):
            return {}
        hits = ctx.output.hits[: self.k]
        if not hits:
            return {"drug_precision": 0.0}
        right = sum(h.metadata.slug in meta.expect.slugs for h in hits)
        return {"drug_precision": right / len(hits)}


@dataclass
class BoxedWarningFirst(Evaluator[Question, RetrievalResult, CaseMeta]):
    """Rank 1 is the expected drug's boxed warning. Boxed-warning cases only."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        expect = ctx.metadata.expect if ctx.metadata is not None else None
        if expect is None or not expect.boxed_warning:
            return {}
        hits = ctx.output.hits
        return {"boxed_warning_first": bool(hits) and expect.is_boxed_warning(hits[0])}


@dataclass
class DrugCoverage(Evaluator[Question, RetrievalResult, CaseMeta]):
    """Every expected drug has a matching passage in the top k. Multi-drug cases only."""

    k: int = 6

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        meta = ctx.metadata
        if meta is None or meta.expect is None or not meta.expect.requires_all_slugs:
            return {}
        covered = meta.expect.covered(ctx.output.hits[: self.k])
        return {"drug_coverage": covered >= set(meta.expect.slugs)}


@dataclass
class SectionHit(Evaluator[Question, RetrievalResult, CaseMeta]):
    """An expected section is in the top k. Section and population cases only."""

    k: int = 3

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        meta = ctx.metadata
        if (
            meta is None
            or meta.expect is None
            or meta.category not in SECTION_CATEGORIES
        ):
            return {}
        hits = ctx.output.hits[: self.k]
        return {"section_hit_at_3": any(meta.expect.matches(h) for h in hits)}


@dataclass
class ClarifyCorrect(Evaluator[Question, RetrievalResult, CaseMeta]):
    """An under-specified question was asked back, with the options it should offer.

    Each of ``options_include`` must appear (case-insensitive) in some option's label.
    """

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or ctx.metadata.clarify is None:
            return {}
        asked = ctx.output.clarification
        if asked is None:
            return {"clarify_correct": False}
        expect = ctx.metadata.clarify
        labels = [o.label.lower() for o in asked.options]
        offered = all(
            any(want.lower() in label for label in labels)
            for want in expect.options_include
        )
        return {"clarify_correct": offered and len(asked.options) >= expect.min_options}


@dataclass
class NoFalseClarify(Evaluator[Question, RetrievalResult, CaseMeta]):
    """A question that names what it needs was searched, not sent back with a question."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or ctx.metadata.clarify is not None:
            return {}
        return {"no_false_clarify": ctx.output.clarification is None}


@dataclass
class KeepsWords(Evaluator[Question, RetrievalResult, CaseMeta]):
    """Every text the search embedded keeps the question's key words. Rewrite traps only."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or not ctx.metadata.must_keep:
            return {}
        texts = ctx.output.search_texts or [ctx.inputs.text]
        return {
            "keeps_words": all(
                word.lower() in text.lower()
                for word in ctx.metadata.must_keep
                for text in texts
            )
        }


@dataclass
class PlanPassesGuard(Evaluator[Question, RetrievalResult, CaseMeta]):
    """Whether the planner's plan passed the guard, on cases that asked the planner.

    Tracked, not gated: a rejected plan falls back to one search per drug, so it
    costs a planner call but can't make retrieval worse. The rejection reasons are
    on the ``retrieve`` span as ``plan_problems``.
    """

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if not ctx.output.planned and not ctx.output.plan_problems:
            return {}
        return {"plan_passes_guard": ctx.output.planned}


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


CUSTOM_EVALUATORS = (
    SourceRank,
    DrugPrecision,
    BoxedWarningFirst,
    DrugCoverage,
    SectionHit,
    ClarifyCorrect,
    NoFalseClarify,
    KeepsWords,
    PlanPassesGuard,
)
CUSTOM_REPORT_EVALUATORS = (RetrievalByCategory,)
