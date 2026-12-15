"""Faithfulness judge, calibration and gating. No real model is called."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_evals import Case

from drug_rag.answer.answer import Answer, Draft
from drug_rag.evals.answers import AnswerCaseMeta, load_answer_cases
from drug_rag.evals.cases import HANDWRITTEN, load_cases
from drug_rag.evals.faithfulness import (
    Calibration,
    Judge,
    LabeledAnswer,
    UnlabeledError,
    Verdict,
    calibrate,
    faithfulness_cases,
    judge_prompt,
    labels_sha256,
    load_labels,
    save_labels,
    to_label,
)
from drug_rag.evals.suites import averages, run_faithfulness_suite
from drug_rag.index.search import Question
from drug_rag.settings import Settings
from tests.test_answer import _answerer, _cite_boxed_warning, scripted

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
        question="q", answer=answer, passages={"c": "passage"}, faithful=faithful
    )


async def test_faithfulness_suite_judges_answers_and_skips_refusals(
    settings: Settings, examplol_xml: bytes
) -> None:
    def model(prompt: str) -> Draft:
        if "should I" in prompt:
            return Draft(text="", refused=True, refusal_reason="Ask your doctor.")
        text = "Examplol is a tablet."
        if "grapefruit" in prompt:
            text = f"{text} {INVENTED}"
        return Draft(text=text, cited=[1])

    answerer = await _answerer(settings, examplol_xml, scripted(model))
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
    report = await run_faithfulness_suite(cases, answerer, scripted(_judge))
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
        labels, Judge(scripted(_judge)), judge_model="judge", labels_sha="abc"
    )
    assert (result.agreed, result.total) == (2, 3)
    assert result.disagreements == ["q"]


async def test_calibrate_needs_every_answer_labeled() -> None:
    with pytest.raises(UnlabeledError):
        await calibrate(
            [_label("Fine.", None)],
            Judge(scripted(_judge)),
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


def test_labels_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "labels.json"
    labels = [_label("Fine.", None), _label("Also fine.", True)]
    save_labels(labels, path)
    assert load_labels(path) == labels
    assert len(labels_sha256(path)) == 64


async def test_to_label_keeps_cited_passages(
    settings: Settings, examplol_xml: bytes
) -> None:
    answerer = await _answerer(settings, examplol_xml, scripted(_cite_boxed_warning))
    question = Question(text="What is the boxed warning?")
    label = to_label(await answerer.answer(question), question)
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
