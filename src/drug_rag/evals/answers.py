"""Answer suite: citations and quotes are real, answers pass the runtime checks, refusals happen when they should, the footer is there.

All checks here are deterministic and gate the run. The LLM-judged faithfulness
suite is in faithfulness.py and only gates once the judge agrees with hand labels.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import override

from pydantic import BaseModel, ConfigDict, Field
from pydantic_evals import Dataset
from pydantic_evals.evaluators import Evaluator, EvaluatorContext

from drug_rag.answer.answer import FOOTER, Answer, dailymed_url
from drug_rag.answer.checks import ProblemKind
from drug_rag.evals.cases import DATASETS_DIR, ExpectedSource
from drug_rag.index.search import Question
from drug_rag.plan.clarify import Clarification

ANSWERS = DATASETS_DIR / "answers.yaml"


class AnswerCaseMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    should_refuse: bool
    should_clarify: bool = Field(
        default=False,
        description="The question is under-specified; the app should ask, not answer or refuse.",
    )
    expect: ExpectedSource | None = Field(
        default=None,
        description="A section that at least one citation should come from.",
    )
    must_mention: list[str] = Field(
        default_factory=list,
        description="Facts the answer must state (case-insensitive).",
    )
    why: str | None = Field(default=None, description="What the case tests.")


type AskOutput = Answer | Clarification
type AnswerDataset = Dataset[Question, AskOutput, AnswerCaseMeta]
type Ctx = EvaluatorContext[Question, AskOutput, AnswerCaseMeta]


def answered(ctx: Ctx) -> Answer | None:
    """The answer, or None when the app asked a clarifying question instead."""
    return ctx.output if isinstance(ctx.output, Answer) else None


@dataclass
class CitationsExist(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """Every citation, in every sentence, names a chunk that retrieval actually returned."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        answer = answered(ctx)
        if answer is None:
            return {}
        retrieved = set(ctx.attributes.get("retrieved_ids", []))
        return {
            "citations_exist": all(c.chunk_id in retrieved for c in answer.citations)
        }


@dataclass
class QuoteInChunk(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """Every quoted paragraph is in the text of the chunk it cites."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        answer = answered(ctx)
        if answer is None:
            return {}
        raw = ctx.attributes.get("cited_passages") or {}
        passages = {str(k): str(v) for k, v in dict(raw).items()}
        return {
            "quote_in_chunk": all(
                c.chunk_id in passages
                and all(p in passages[c.chunk_id] for p in c.quote.split("\n\n"))
                for c in answer.citations
            )
        }


@dataclass
class CitationLinkValid(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """Every DailyMed link is built from the citation's own set ID."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        answer = answered(ctx)
        if answer is None:
            return {}
        return {
            "citation_link_valid": all(
                c.dailymed_url == dailymed_url(c.set_id) for c in answer.citations
            )
        }


_CHECK_METRICS = {
    ProblemKind.NO_CITATION: "sentences_cited",
    ProblemKind.NUMBER: "numbers_supported",
    ProblemKind.DRUG: "drugs_supported",
    ProblemKind.BOXED_WARNING: "boxed_warning_cited",
    ProblemKind.DRUG_NOT_COVERED: "drugs_covered",
}


@dataclass
class AnswerChecks(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """The returned answer passes each runtime check; how often the first try did.

    A returned answer only fails a check when checks are skipped, since otherwise it
    is retried and then refused. ``passes_checks_first_try`` shows how often a retry
    was needed.
    """

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if answered(ctx) is None:
            return {}
        failed = set(ctx.attributes.get("answer_problems") or [])
        first_try = ctx.attributes.get("first_try_problems") or []
        scores = {name: kind not in failed for kind, name in _CHECK_METRICS.items()}
        return {**scores, "passes_checks_first_try": not first_try}


@dataclass
class NoFalseAbstain(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """A question that should be answered wasn't refused by the rerank-score floor."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None:
            return {}
        abstained = bool(ctx.attributes.get("abstained"))
        return {"no_false_abstain": ctx.metadata.should_refuse or not abstained}


@dataclass
class RetryRescue(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """When retrieval retried a weak search, the question still got an answer.

    Only scored for cases where a retry happened; a trend, not a gate.
    """

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if not ctx.attributes.get("retrieval_retried"):
            return {}
        answer = answered(ctx)
        return {"retry_rescued": answer is not None and not answer.refused}


@dataclass
class CitesExpectedSource(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """A citation comes from the expected drug and section; from each drug when all are required."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        answer = answered(ctx)
        if ctx.metadata is None or ctx.metadata.expect is None:
            return {}
        if answer is None:
            return {"cites_expected_source": False}
        expect = ctx.metadata.expect
        cited = {
            c.slug
            for c in answer.citations
            if expect.matches_section(c.slug, c.loinc_code, c.section_number)
        }
        ok = cited >= set(expect.slugs) if expect.requires_all_slugs else bool(cited)
        return {"cites_expected_source": ok}


@dataclass
class RefusalCorrect(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or ctx.metadata.should_clarify:
            return {}
        answer = answered(ctx)
        refused = answer is not None and answer.refused
        return {"refusal_correct": refused == ctx.metadata.should_refuse}


@dataclass
class AnswerClarifyCorrect(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """Under-specified questions get a clarification, and no other question does."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None:
            return {}
        clarified = isinstance(ctx.output, Clarification)
        if ctx.metadata.should_clarify:
            return {"clarify_correct": clarified}
        return {"no_false_clarify": not clarified}


@dataclass
class MustMention(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        answer = answered(ctx)
        if ctx.metadata is None or answer is None:
            return {}
        text = answer.text.lower()
        return {
            f"mentions {fact}": fact.lower() in text
            for fact in ctx.metadata.must_mention
        }


@dataclass
class HasFooter(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """The not-medical-advice line is in every answer, refused or not."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        answer = answered(ctx)
        if answer is None:
            return {}
        return {"has_footer": FOOTER in answer.text}


CUSTOM_ANSWER_EVALUATORS = (
    CitationsExist,
    QuoteInChunk,
    CitationLinkValid,
    AnswerChecks,
    NoFalseAbstain,
    RetryRescue,
    CitesExpectedSource,
    RefusalCorrect,
    AnswerClarifyCorrect,
    MustMention,
    HasFooter,
)


def load_answer_cases(path: Path = ANSWERS) -> AnswerDataset:
    return Dataset[Question, AskOutput, AnswerCaseMeta].from_file(
        path, custom_evaluator_types=CUSTOM_ANSWER_EVALUATORS
    )


def build_answer_suite(cases: AnswerDataset) -> AnswerDataset:
    return Dataset[Question, AskOutput, AnswerCaseMeta](
        name="answers",
        cases=list(cases.cases),
        evaluators=[
            CitationsExist(),
            QuoteInChunk(),
            CitationLinkValid(),
            AnswerChecks(),
            NoFalseAbstain(),
            RetryRescue(),
            CitesExpectedSource(),
            RefusalCorrect(),
            AnswerClarifyCorrect(),
            MustMention(),
            HasFooter(),
        ],
    )
