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


type AnswerDataset = Dataset[Question, Answer, AnswerCaseMeta]
type Ctx = EvaluatorContext[Question, Answer, AnswerCaseMeta]


@dataclass
class CitationsExist(Evaluator[Question, Answer, AnswerCaseMeta]):
    """Every citation, in every sentence, names a chunk that retrieval actually returned."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        retrieved = set(ctx.attributes.get("retrieved_ids", []))
        return {
            "citations_exist": all(
                c.chunk_id in retrieved for c in ctx.output.citations
            )
        }


@dataclass
class QuoteInChunk(Evaluator[Question, Answer, AnswerCaseMeta]):
    """Every quoted paragraph is in the text of the chunk it cites."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        raw = ctx.attributes.get("cited_passages") or {}
        passages = {str(k): str(v) for k, v in dict(raw).items()}
        return {
            "quote_in_chunk": all(
                c.chunk_id in passages
                and all(p in passages[c.chunk_id] for p in c.quote.split("\n\n"))
                for c in ctx.output.citations
            )
        }


@dataclass
class CitationLinkValid(Evaluator[Question, Answer, AnswerCaseMeta]):
    """Every DailyMed link is built from the citation's own set ID."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        return {
            "citation_link_valid": all(
                c.dailymed_url == dailymed_url(c.set_id) for c in ctx.output.citations
            )
        }


_CHECK_METRICS = {
    ProblemKind.NO_CITATION: "sentences_cited",
    ProblemKind.NUMBER: "numbers_supported",
    ProblemKind.DRUG: "drugs_supported",
    ProblemKind.BOXED_WARNING: "boxed_warning_cited",
}


@dataclass
class AnswerChecks(Evaluator[Question, Answer, AnswerCaseMeta]):
    """The returned answer passes each runtime check; how often the first try did.

    A returned answer only fails a check when checks are skipped, since otherwise it
    is retried and then refused. ``passes_checks_first_try`` shows how often a retry
    was needed.
    """

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        failed = set(ctx.attributes.get("answer_problems") or [])
        first_try = ctx.attributes.get("first_try_problems") or []
        scores = {name: kind not in failed for kind, name in _CHECK_METRICS.items()}
        return {**scores, "passes_checks_first_try": not first_try}


@dataclass
class NoFalseAbstain(Evaluator[Question, Answer, AnswerCaseMeta]):
    """A question that should be answered wasn't refused by the rerank-score floor."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None:
            return {}
        abstained = bool(ctx.attributes.get("abstained"))
        return {"no_false_abstain": ctx.metadata.should_refuse or not abstained}


@dataclass
class CitesExpectedSource(Evaluator[Question, Answer, AnswerCaseMeta]):
    """A citation comes from the expected drug and section; from each drug when all are required."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or ctx.metadata.expect is None:
            return {}
        expect = ctx.metadata.expect
        cited = {
            c.slug
            for c in ctx.output.citations
            if expect.matches_section(c.slug, c.loinc_code, c.section_number)
        }
        ok = cited >= set(expect.slugs) if expect.requires_all_slugs else bool(cited)
        return {"cites_expected_source": ok}


@dataclass
class RefusalCorrect(Evaluator[Question, Answer, AnswerCaseMeta]):
    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or ctx.metadata.should_clarify:
            return {}
        return {"refusal_correct": ctx.output.refused == ctx.metadata.should_refuse}


@dataclass
class AnswerClarifyCorrect(Evaluator[Question, Answer, AnswerCaseMeta]):
    """An under-specified question got a clarification.

    Answers can't be clarifications yet, so this scores 0 on every such case; it is
    the baseline the query analyzer has to beat.
    """

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None or not ctx.metadata.should_clarify:
            return {}
        return {"clarify_correct": False}


@dataclass
class MustMention(Evaluator[Question, Answer, AnswerCaseMeta]):
    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        if ctx.metadata is None:
            return {}
        text = ctx.output.text.lower()
        return {
            f"mentions {fact}": fact.lower() in text
            for fact in ctx.metadata.must_mention
        }


@dataclass
class HasFooter(Evaluator[Question, Answer, AnswerCaseMeta]):
    """The not-medical-advice line is in every answer, refused or not."""

    @override
    def evaluate(self, ctx: Ctx) -> dict[str, bool]:
        return {"has_footer": FOOTER in ctx.output.text}


CUSTOM_ANSWER_EVALUATORS = (
    CitationsExist,
    QuoteInChunk,
    CitationLinkValid,
    AnswerChecks,
    NoFalseAbstain,
    CitesExpectedSource,
    RefusalCorrect,
    AnswerClarifyCorrect,
    MustMention,
    HasFooter,
)


def load_answer_cases(path: Path = ANSWERS) -> AnswerDataset:
    return Dataset[Question, Answer, AnswerCaseMeta].from_file(
        path, custom_evaluator_types=CUSTOM_ANSWER_EVALUATORS
    )


def build_answer_suite(cases: AnswerDataset) -> AnswerDataset:
    return Dataset[Question, Answer, AnswerCaseMeta](
        name="answers",
        cases=list(cases.cases),
        evaluators=[
            CitationsExist(),
            QuoteInChunk(),
            CitationLinkValid(),
            AnswerChecks(),
            NoFalseAbstain(),
            CitesExpectedSource(),
            RefusalCorrect(),
            AnswerClarifyCorrect(),
            MustMention(),
            HasFooter(),
        ],
    )
