"""Faithfulness judge, calibration and gating. No real model is called."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_evals import Case

from collections.abc import Sequence

from drug_rag.answer.answer import Answer
from drug_rag.answer.citing import Reply, Source, Span
from drug_rag.evals.answers import AnswerCaseMeta, load_answer_cases
from drug_rag.evals.cases import (
    CONTRAINDICATIONS,
    DOSAGE,
    HANDWRITTEN,
    INDICATIONS,
    USE_IN_SPECIFIC_POPULATIONS,
    ExpectedSource,
    load_cases,
)
from drug_rag.evals.faithfulness import (
    MIN_EACH_VERDICT,
    Calibration,
    Judge,
    Kind,
    LabeledAnswer,
    UnlabeledError,
    Verdict,
    calibrate,
    faithfulness_cases,
    judge_prompt,
    kind_of,
    labels_sha256,
    load_labels,
    save_labels,
    to_label,
)
from drug_rag.evals.suites import averages, run_faithfulness_suite
from drug_rag.index.search import Question
from drug_rag.parse.spl import BOXED_WARNING
from drug_rag.settings import Settings
from tests.fakes import (
    ScriptedModel,
    answer,
    cite_boxed_warning,
    make_answerer,
    refuse,
    scripted_agent,
)

INVENTED = "Take it with grapefruit."


def _judge(prompt: str) -> Verdict:
    """Unfaithful exactly when the answer carries the invented sentence."""
    if INVENTED in prompt:
        return Verdict(
            faithful=False, unsupported=[INVENTED], reason="Not in passages."
        )
    return Verdict(faithful=True, reason="Every claim is in the passages.")


def _label(answer: str, faithful: bool | None) -> LabeledAnswer:
    return LabeledAnswer(
        case="c",
        kind=Kind.OTHER,
        question="q",
        answer=answer,
        passages={"c": "passage"},
        faithful=faithful,
    )


async def test_faithfulness_suite_judges_answers_and_skips_refusals(
    settings: Settings, examplol_xml: bytes
) -> None:
    def model(sources: Sequence[Source], question: str) -> Reply:
        if "should I" in question:
            return refuse("Ask your doctor.")
        if "grapefruit" in question:
            return answer(("Examplol is a tablet. ", Span(0, 0, 1)), INVENTED)
        return answer(("Examplol is a tablet.", Span(0, 0, 1)))

    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(model), skips_checks=True
    )
    meta = AnswerCaseMeta(should_refuse=False)
    cases: list[Case[Question, Answer, AnswerCaseMeta]] = [
        Case(
            name="ok", inputs=Question(text="What is the boxed warning?"), metadata=meta
        ),
        Case(
            name="bad",
            inputs=Question(text="Can I take it with grapefruit?"),
            metadata=meta,
        ),
        Case(
            name="refused",
            inputs=Question(text="Missed a dose, should I double up?"),
            metadata=meta,
        ),
    ]
    report = await run_faithfulness_suite(cases, answerer, scripted_agent(_judge))
    assert report.failures == []
    assert averages(report) == {"faithful": 0.5}
    by_name = {c.name: c for c in report.cases}
    assert by_name["refused"].assertions == {}
    reason = by_name["bad"].assertions["faithful"].reason
    assert reason is not None and INVENTED in reason


def test_judge_prompt_leaves_out_the_footer() -> None:
    from drug_rag.answer.answer import FOOTER

    prompt = judge_prompt("q", f"An answer.\n\n{FOOTER}", {"c1": "text"})
    assert FOOTER not in prompt
    assert "[c1]\ntext" in prompt


async def test_calibrate_counts_agreement() -> None:
    labels = [
        _label("Fine.", True),
        _label(f"Fine. {INVENTED}", False),
        _label("Fine.", False),  # the person disagrees with the judge here
    ]
    result = await calibrate(
        labels, Judge(scripted_agent(_judge)), judge_model="judge", labels_sha="abc"
    )
    assert (result.agreed, result.total) == (2, 3)
    assert (result.labeled_faithful, result.labeled_unfaithful) == (1, 2)
    assert result.disagreements == ["q"]


async def test_calibrate_needs_every_answer_labeled() -> None:
    with pytest.raises(UnlabeledError):
        await calibrate(
            [_label("Fine.", None)],
            Judge(scripted_agent(_judge)),
            judge_model="judge",
            labels_sha="abc",
        )


def test_calibration_gates_only_when_current_and_good_enough(tmp_path: Path) -> None:
    path = tmp_path / "judge.toml"
    Calibration(
        judge_model="claude-haiku-5-5",
        labels_sha256="abc",
        agreed=27,
        total=30,
        labeled_faithful=22,
        labeled_unfaithful=8,
        disagreements=['has "quotes"', "and\nnewlines"],
    ).save(path)
    loaded = Calibration.load(path)
    assert loaded is not None
    assert loaded.disagreements == ['has "quotes"', "and newlines"]
    assert loaded.gates("claude-haiku-5-5", "abc")
    assert not loaded.gates("claude-haiku-5-5", "changed-labels")
    assert not loaded.gates("another-model", "abc")
    assert not loaded.model_copy(update={"agreed": 26}).gates("claude-haiku-5-5", "abc")
    assert not loaded.model_copy(update={"total": 29}).gates("claude-haiku-5-5", "abc")
    assert Calibration.load(tmp_path / "missing.toml") is None


@pytest.mark.parametrize("field", ["labeled_faithful", "labeled_unfaithful"])
def test_calibration_needs_enough_of_each_verdict(field: str) -> None:
    """A judge that always says the same thing must not open the gate."""
    calibration = Calibration(
        judge_model="m",
        labels_sha256="abc",
        agreed=30,
        total=30,
        labeled_faithful=MIN_EACH_VERDICT,
        labeled_unfaithful=MIN_EACH_VERDICT,
    )
    assert calibration.gates("m", "abc")
    short = calibration.model_copy(update={field: MIN_EACH_VERDICT - 1})
    assert not short.gates("m", "abc")
    (problem,) = short.gate_problems("m", "abc")
    assert f"only {MIN_EACH_VERDICT - 1} labels" in problem


def test_gate_problems_name_every_reason() -> None:
    calibration = Calibration(
        judge_model="old",
        labels_sha256="abc",
        agreed=20,
        total=25,
        labeled_faithful=25,
        labeled_unfaithful=0,
    )
    problems = calibration.gate_problems("new", "changed")
    assert len(problems) == 5
    assert "it was run with old" in problems


def test_labels_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "labels.json"
    labels = [_label("Fine.", None), _label("Also fine.", True)]
    save_labels(labels, path)
    assert load_labels(path) == labels
    assert len(labels_sha256(path)) == 64


async def test_to_label_keeps_cited_passages(
    settings: Settings, examplol_xml: bytes
) -> None:
    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(cite_boxed_warning)
    )
    question = Question(text="What is the boxed warning?")
    case: Case[Question, Answer, AnswerCaseMeta] = Case(
        name="examplol-boxed-warning",
        inputs=question,
        metadata=AnswerCaseMeta(
            should_refuse=False,
            expect=ExpectedSource(slugs=["examplol"], boxed_warning=True),
        ),
    )
    label = to_label(await answerer.answer(question), case)
    assert (label.case, label.kind) == ("examplol-boxed-warning", Kind.BOXED_WARNING)
    assert label.faithful is None
    assert label.answer == "Spinal/epidural hematoma can occur."
    assert len(label.passages) == 1
    assert "WARNING" in next(iter(label.passages.values()))


def test_faithfulness_cases_are_answerable_and_unique() -> None:
    cases = faithfulness_cases(load_answer_cases(), load_cases(HANDWRITTEN))
    texts = [c.inputs.text for c in cases]
    assert len(texts) == len(set(texts))
    assert all(c.metadata is not None and not c.metadata.should_refuse for c in cases)
    assert len(cases) >= 4 + 16 - 1
    # retrieval cases keep their expected source, so they can be sorted by kind
    assert all(c.metadata is not None and c.metadata.expect for c in cases)


@pytest.mark.parametrize(
    ("expect", "kind"),
    [
        (None, Kind.OTHER),
        (ExpectedSource(slugs=["a", "b"], loinc_codes=[DOSAGE]), Kind.MULTI_DRUG),
        (ExpectedSource(slugs=["a"], boxed_warning=True), Kind.BOXED_WARNING),
        (ExpectedSource(slugs=["a"], loinc_codes=[BOXED_WARNING]), Kind.BOXED_WARNING),
        (ExpectedSource(slugs=["a"], loinc_codes=[INDICATIONS]), Kind.INDICATIONS),
        (ExpectedSource(slugs=["a"], section_numbers=["2"]), Kind.DOSING),
        (ExpectedSource(slugs=["a"], loinc_codes=[CONTRAINDICATIONS]), Kind.CAUTIONS),
        (
            ExpectedSource(slugs=["a"], loinc_codes=[USE_IN_SPECIFIC_POPULATIONS]),
            Kind.CAUTIONS,
        ),
        (ExpectedSource(slugs=["a"], section_numbers=["12"]), Kind.OTHER),
        (ExpectedSource(slugs=["a"]), Kind.OTHER),
    ],
)
def test_kind_of(expect: ExpectedSource | None, kind: Kind) -> None:
    assert kind_of(expect) is kind
