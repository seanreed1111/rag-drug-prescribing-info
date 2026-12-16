"""Faithfulness: does an answer say only what its cited passages say?

This needs an LLM judge, and a judge is only worth gating on once it agrees with a
person. So the suite trends until a calibration run shows the judge agreeing with
hand labels on at least 27 of 30 answers, with the same judge model and the same
labels, and the labels hold at least 8 of each verdict, so a judge that always
gives the same verdict can't pass. After that the `faithful` threshold in
`evals/thresholds.toml` gates.

Workflow:
1. `drug-rag evals sample-faithfulness` answers real questions, spread evenly across
   kinds of question, and writes them to `evals/calibration/faithfulness_labels.json`
   with `faithful: null`.
2. A person labels each answer against its passages with `drug-rag evals label`.
3. `drug-rag evals calibrate` runs the judge on the labels and writes
   `evals/calibration/faithfulness_judge.toml` with the agreement.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import override

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from drug_rag.answer.answer import FOOTER, Answer, Answered
from drug_rag.evals.answers import AnswerCaseMeta, AnswerDataset, AskOutput
from drug_rag.evals.cases import (
    CONTRAINDICATIONS,
    DOSAGE,
    EVALS_DIR,
    INDICATIONS,
    USE_IN_SPECIFIC_POPULATIONS,
    WARNINGS_AND_PRECAUTIONS,
    ExpectedSource,
    RetrievalDataset,
)
from drug_rag.index.search import Question
from drug_rag.parse.spl import BOXED_WARNING

CALIBRATION_DIR = EVALS_DIR / "calibration"
LABELS = CALIBRATION_DIR / "faithfulness_labels.json"
CALIBRATION = CALIBRATION_DIR / "faithfulness_judge.toml"
MIN_AGREED = 27
MIN_LABELS = 30
MIN_EACH_VERDICT = 8

JUDGE_INSTRUCTIONS = """\
You check answers about prescription drugs against the FDA label passages they cite.

An answer is faithful when every factual claim in it is stated in, or follows
directly from, the passages. It is not faithful when it adds a fact the passages
don't state (a dose, an interaction, a population, a number), changes a number or
condition, or drops a qualifier in a way that changes the meaning, such as leaving
out "in patients with renal impairment".

Don't judge whether the answer is complete or well written, and don't use your own
knowledge of the drug. List each unsupported claim in `unsupported`.
"""


class Verdict(BaseModel):
    faithful: bool
    unsupported: list[str] = Field(
        default_factory=list,
        description="Claims in the answer that the passages don't support.",
    )
    reason: str = Field(description="One or two sentences.")


def judge_prompt(question: str, answer: str, passages: dict[str, str]) -> str:
    body = answer.replace(FOOTER, "").strip()
    blocks = "\n\n".join(f"[{cid}]\n{text}" for cid, text in passages.items())
    return f"Passages:\n\n{blocks}\n\nQuestion: {question}\n\nAnswer:\n{body}"


class Judge:
    def __init__(self, model: Model | str) -> None:
        self._agent = Agent(model, output_type=Verdict, instructions=JUDGE_INSTRUCTIONS)

    async def __call__(
        self, question: str, answer: str, passages: dict[str, str]
    ) -> Verdict:
        run = await self._agent.run(judge_prompt(question, answer, passages))
        return run.output


@dataclass
class Faithful(Evaluator[Question, AskOutput, AnswerCaseMeta]):
    """LLM judge: the answer says only what its cited passages say. Refusals are skipped."""

    model: Model | str

    @override
    async def evaluate(
        self, ctx: EvaluatorContext[Question, AskOutput, AnswerCaseMeta]
    ) -> dict[str, EvaluationReason]:
        raw = ctx.attributes.get("cited_passages") or {}
        passages = {str(k): str(v) for k, v in dict(raw).items()}
        answer = ctx.output
        if not isinstance(answer, Answer) or answer.refused or not passages:
            return {}
        verdict = await Judge(self.model)(ctx.inputs.text, answer.text, passages)
        reason = verdict.reason
        if verdict.unsupported:
            reason += " Unsupported: " + "; ".join(verdict.unsupported)
        return {"faithful": EvaluationReason(value=verdict.faithful, reason=reason)}


class Kind(StrEnum):
    """What a question asks about, taken from the label section it expects."""

    BOXED_WARNING = "boxed_warning"
    INDICATIONS = "indications"
    DOSING = "dosing"
    CAUTIONS = "cautions"  # contraindications, warnings, specific populations
    MULTI_DRUG = "multi_drug"
    OTHER = "other"


_SECTION_KINDS = (
    (Kind.INDICATIONS, {INDICATIONS}, {"1"}),
    (Kind.DOSING, {DOSAGE}, {"2"}),
    (
        Kind.CAUTIONS,
        {CONTRAINDICATIONS, WARNINGS_AND_PRECAUTIONS, USE_IN_SPECIFIC_POPULATIONS},
        {"4", "5", "8"},
    ),
)


def kind_of(expect: ExpectedSource | None) -> Kind:
    """Kind of question, from the drugs and section a case expects."""
    if expect is None:
        return Kind.OTHER
    if len(expect.slugs) > 1:
        return Kind.MULTI_DRUG
    if expect.boxed_warning or BOXED_WARNING in expect.loinc_codes:
        return Kind.BOXED_WARNING
    codes, numbers = set(expect.loinc_codes), set(expect.section_numbers)
    for kind, kind_codes, kind_numbers in _SECTION_KINDS:
        if codes & kind_codes or numbers & kind_numbers:
            return kind
    return Kind.OTHER


class LabeledAnswer(BaseModel):
    """One answer a person checked against its cited passages."""

    model_config = ConfigDict(extra="forbid")

    case: str = Field(description="Name of the eval case the question came from.")
    kind: Kind
    question: str
    answer: str
    passages: dict[str, str] = Field(description="Cited chunk id to chunk text.")
    faithful: bool | None = Field(
        default=None, description="Set by a person: true, false, or null if unchecked."
    )
    note: str | None = None


_LABELS = TypeAdapter(list[LabeledAnswer])


def load_labels(path: Path = LABELS) -> list[LabeledAnswer]:
    return _LABELS.validate_json(path.read_bytes())


def save_labels(labels: list[LabeledAnswer], path: Path = LABELS) -> None:
    """Write the labels, replacing the file in one step so a crash can't half-write it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_bytes(_LABELS.dump_json(labels, indent=2) + b"\n")
    tmp.replace(path)


def labels_sha256(path: Path = LABELS) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Calibration(BaseModel):
    """How often the judge agreed with the hand labels, and on what."""

    model_config = ConfigDict(extra="forbid")

    judge_model: str
    labels_sha256: str
    agreed: int
    total: int
    labeled_faithful: int
    labeled_unfaithful: int
    disagreements: list[str] = Field(default_factory=list)

    @classmethod
    def load(cls, path: Path = CALIBRATION) -> Calibration | None:
        if not path.exists():
            return None
        return cls.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))

    def save(self, path: Path = CALIBRATION) -> None:
        lines = [
            "# Written by `drug-rag evals calibrate`. Don't edit by hand.",
            f'judge_model = "{self.judge_model}"',
            f'labels_sha256 = "{self.labels_sha256}"',
            f"agreed = {self.agreed}",
            f"total = {self.total}",
            f"labeled_faithful = {self.labeled_faithful}",
            f"labeled_unfaithful = {self.labeled_unfaithful}",
            "disagreements = [",
            *(f"  {_toml_str(q)}," for q in self.disagreements),
            "]",
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def gate_problems(self, judge_model: str, labels_sha: str) -> list[str]:
        """Why this calibration can't gate the suite; empty when it can."""
        checks = [
            (self.judge_model == judge_model, f"it was run with {self.judge_model}"),
            (self.labels_sha256 == labels_sha, "the labels file changed since"),
            (
                self.total >= MIN_LABELS,
                f"it has {self.total} labels, under {MIN_LABELS}",
            ),
            (self.agreed >= MIN_AGREED, f"the judge agreed on {self.agreed}"),
            (
                self.labeled_faithful >= MIN_EACH_VERDICT,
                f"only {self.labeled_faithful} labels are faithful",
            ),
            (
                self.labeled_unfaithful >= MIN_EACH_VERDICT,
                f"only {self.labeled_unfaithful} labels are unfaithful",
            ),
        ]
        return [problem for ok, problem in checks if not ok]

    def gates(self, judge_model: str, labels_sha: str) -> bool:
        """True when this calibration is good enough, and still about this judge and labels."""
        return not self.gate_problems(judge_model, labels_sha)


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


class UnlabeledError(ValueError):
    """Some answers in the labels file have no `faithful` value yet."""


async def calibrate(
    labels: list[LabeledAnswer], judge: Judge, *, judge_model: str, labels_sha: str
) -> Calibration:
    missing = [i for i, item in enumerate(labels) if item.faithful is None]
    if missing:
        raise UnlabeledError(
            f"{len(missing)} answers still have faithful: null (first at index {missing[0]})"
        )
    agreed = 0
    disagreements: list[str] = []
    for item in labels:
        verdict = await judge(item.question, item.answer, item.passages)
        if verdict.faithful == item.faithful:
            agreed += 1
        else:
            disagreements.append(item.question)
    unfaithful = sum(item.faithful is False for item in labels)
    return Calibration(
        judge_model=judge_model,
        labels_sha256=labels_sha,
        agreed=agreed,
        total=len(labels),
        labeled_faithful=len(labels) - unfaithful,
        labeled_unfaithful=unfaithful,
        disagreements=disagreements,
    )


def faithfulness_cases(
    answers: AnswerDataset, retrieval: RetrievalDataset
) -> list[Case[Question, AskOutput, AnswerCaseMeta]]:
    """Questions that should get an answer: answerable answer cases plus retrieval questions."""
    cases = [
        c
        for c in answers.cases
        if c.metadata is not None
        and not c.metadata.should_refuse
        and not c.metadata.should_clarify
    ]
    seen = {c.inputs.text for c in cases}
    for c in retrieval.cases:
        if c.inputs.text in seen or (
            c.metadata is not None and c.metadata.expect is None
        ):
            continue
        seen.add(c.inputs.text)
        cases.append(
            Case(
                name=c.name,
                inputs=c.inputs,
                metadata=AnswerCaseMeta(
                    should_refuse=False,
                    expect=c.metadata.expect if c.metadata is not None else None,
                    why="retrieval question",
                ),
            )
        )
    return cases


def build_faithfulness_suite(
    cases: list[Case[Question, AskOutput, AnswerCaseMeta]], model: Model | str
) -> Dataset[Question, AskOutput, AnswerCaseMeta]:
    return Dataset[Question, AskOutput, AnswerCaseMeta](
        name="faithfulness", cases=cases, evaluators=[Faithful(model=model)]
    )


def to_label(
    answered: Answered, case: Case[Question, AskOutput, AnswerCaseMeta]
) -> LabeledAnswer:
    question = case.inputs
    expect = case.metadata.expect if case.metadata is not None else None
    return LabeledAnswer(
        case=case.name or question.text,
        kind=kind_of(expect),
        question=question.text,
        answer=answered.answer.text.replace(FOOTER, "").strip(),
        passages=answered.cited_passages,
    )
