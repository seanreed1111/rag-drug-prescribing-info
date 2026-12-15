"""Balanced sampling and keyboard labeling for the faithfulness labels. No real model."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest
from pydantic_evals import Case
from pydantic_settings import CliApp

from drug_rag import cli
from drug_rag.answer.answer import Answer
from drug_rag.answer.citing import Reply, Source, Span
from drug_rag.evals.answers import AnswerCaseMeta
from drug_rag.evals.cases import DOSAGE, INDICATIONS, ExpectedSource
from drug_rag.evals.faithfulness import (
    MIN_EACH_VERDICT,
    Kind,
    LabeledAnswer,
    load_labels,
    save_labels,
)
from drug_rag.evals.labeling import (
    KEYS,
    Tally,
    balanced_order,
    label_answers,
    render,
    sample_labels,
    sentences,
)
from drug_rag.answer.checks import unsupported_drugs, unsupported_numbers
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.search import Question
from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog
from tests.fakes import ScriptedModel, answer, make_answerer, refuse

type AnswerCase = Case[Question, Answer, AnswerCaseMeta]

EXPECT = {
    Kind.BOXED_WARNING: ExpectedSource(slugs=["examplol"], boxed_warning=True),
    Kind.INDICATIONS: ExpectedSource(slugs=["examplol"], loinc_codes=[INDICATIONS]),
    Kind.DOSING: ExpectedSource(slugs=["examplol"], loinc_codes=[DOSAGE]),
    Kind.MULTI_DRUG: ExpectedSource(slugs=["examplol", "other"]),
}


def _case(name: str, kind: Kind, text: str | None = None) -> AnswerCase:
    return Case(
        name=name,
        inputs=Question(text=text or f"Question {name}?"),
        metadata=AnswerCaseMeta(should_refuse=False, expect=EXPECT[kind]),
    )


def _item(
    case: str = "c",
    *,
    kind: Kind = Kind.OTHER,
    faithful: bool | None = None,
    answer: str = "Fine.",
    note: str | None = None,
) -> LabeledAnswer:
    return LabeledAnswer(
        case=case,
        kind=kind,
        question=f"question {case}",
        answer=answer,
        passages={"set:1:sec:0": "Examplol (examplomab) > Dosage\n\nTake 10 mg daily."},
        faithful=faithful,
        note=note,
    )


def _keys(*keys: str) -> tuple[list[str], Callable[[str], str]]:
    """A fake ``input`` that returns ``keys`` in order, then raises EOFError."""
    prompts: list[str] = []
    it: Iterator[str] = iter(keys)

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None

    return prompts, ask


def _write(tmp_path: Path, items: list[LabeledAnswer]) -> Path:
    path = tmp_path / "labels.json"
    save_labels(items, path)
    return path


# --- sampling ------------------------------------------------------------


def test_balanced_order_takes_one_of_each_kind_in_turn() -> None:
    cases = [_case(f"ind{i}", Kind.INDICATIONS) for i in range(5)]
    cases += [_case("dose", Kind.DOSING), _case("bw0", Kind.BOXED_WARNING)]
    cases += [_case("bw1", Kind.BOXED_WARNING), _case("two", Kind.MULTI_DRUG)]
    order = balanced_order(cases, seed=0)
    assert sorted(c.name or "" for c in order) == sorted(c.name or "" for c in cases)
    first_round = [c.name or "" for c in order[:4]]
    assert first_round[0].startswith("bw")
    assert first_round[1].startswith("ind")
    assert first_round[2:] == ["dose", "two"]
    assert all((c.name or "").startswith("ind") for c in order[-3:])


def test_balanced_order_is_repeatable_and_seeded() -> None:
    cases = [_case(f"ind{i}", Kind.INDICATIONS) for i in range(8)]
    names = [c.name for c in balanced_order(cases, seed=1)]
    assert names == [c.name for c in balanced_order(cases, seed=1)]
    assert names != [c.name for c in balanced_order(cases, seed=2)]


async def test_sample_labels_balances_and_skips_refusals(
    settings: Settings, examplol_xml: bytes
) -> None:
    def model(sources: Sequence[Source], question: str) -> Reply:
        if "refuse" in question:
            return refuse("Not in the passages.")
        return answer(("Examplol is a tablet.", Span(0, 0, 1)))

    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(model), skips_checks=True
    )
    cases = [_case(f"ind{i}", Kind.INDICATIONS) for i in range(6)]
    cases += [_case("dose-refuse", Kind.DOSING, "Please refuse this dose question?")]
    cases += [_case("dose", Kind.DOSING), _case("bw", Kind.BOXED_WARNING)]

    sample = await sample_labels(cases, answerer.answer, n=4, seed=0)

    assert len(sample.labels) == 4
    kinds = Counter(item.kind for item in sample.labels)
    assert kinds == {Kind.BOXED_WARNING: 1, Kind.DOSING: 1, Kind.INDICATIONS: 2}
    assert all(item.faithful is None and item.passages for item in sample.labels)
    assert "dose-refuse" not in {item.case for item in sample.labels}
    assert sample.refused == {Kind.DOSING: 1}


# --- what the labeler shows ------------------------------------------------


def test_sentences_split_sentences_and_list_items() -> None:
    text = "It is a tablet. Take 2.5 mg twice daily.\n\n- Bleeding risk.\n- Hematoma."
    assert sentences(text) == [
        "It is a tablet.",
        "Take 2.5 mg twice daily.",
        "- Bleeding risk.",
        "- Hematoma.",
    ]


def test_unsupported_numbers_ignores_commas_and_citation_marks() -> None:
    passages = {"a": "Take 2.5 mg twice daily, up to 1,000 mg in section 5.1."}
    answer = "Take 2.5 mg [1] twice daily, up to 1000 mg [1, 2]; or 5 mg in 10 days."
    assert unsupported_numbers(answer, passages) == ["5", "10"]


def test_unsupported_drugs_names_drugs_no_passage_covers() -> None:
    catalog = Catalog.model_validate(
        {
            "label": [
                {
                    "slug": "eliquis",
                    "brand": "Eliquis",
                    "generic": "apixaban",
                    "rank": 1,
                },
                {
                    "slug": "xarelto",
                    "brand": "Xarelto",
                    "generic": "rivaroxaban",
                    "rank": 2,
                },
            ]
        }
    )
    matcher = DrugMatcher(catalog)
    passages = {"a": "Eliquis (apixaban) > Boxed Warning\n\nWARNING: ..."}
    assert unsupported_drugs("Apixaban, like Xarelto, ...", passages, matcher) == [
        "xarelto"
    ]
    assert unsupported_drugs("Eliquis carries ...", passages, matcher) == []


def test_render_shows_passages_before_the_answer_and_flags() -> None:
    item = _item(answer="Take 20 mg daily. See section 2.", note="checked")
    text = render(item, 3, 30, None)
    assert "3 of 30 | other | c" in text
    assert text.index("Passages:") < text.index("Answer:")
    assert "[1] set:1:sec:0" in text
    assert "  1. Take 20 mg daily." in text
    assert "!! Numbers in no passage: 20, 2" in text
    assert "note='checked'" in text


# --- the labeling loop -------------------------------------------------------


def test_label_answers_saves_each_answer(tmp_path: Path) -> None:
    path = _write(tmp_path, [_item("a"), _item("b"), _item("c"), _item("d")])
    _, ask = _keys("t", "x", "f", "adds a dose", "n", "borderline: wording", "s", "d")
    said: list[str] = []
    tally = label_answers(path, ask, said.append)

    saved = load_labels(path)
    assert [i.case for i in saved] == ["a", "b", "c"]
    assert [i.faithful for i in saved] == [True, False, None]
    assert saved[1].note == "adds a dose"
    assert saved[2].note == "borderline: wording"
    assert KEYS in said  # shown again after an unknown key
    assert (tally.faithful, tally.unfaithful, tally.unlabeled) == (1, 1, 1)


def test_label_answers_resumes_with_the_unlabeled(tmp_path: Path) -> None:
    path = _write(tmp_path, [_item("a", faithful=True), _item("b"), _item("c")])
    prompts, ask = _keys("t", "q")
    said: list[str] = []
    label_answers(path, ask, said.append)

    shown = [s for s in said if s.startswith("\n===")]
    assert ["2 of 3" in shown[0], "3 of 3" in shown[1]] == [True, True]
    assert [i.faithful for i in load_labels(path)] == [True, True, None]
    assert len(prompts) == 2


def test_label_answers_revisits_labeled_answers(tmp_path: Path) -> None:
    path = _write(tmp_path, [_item("a", faithful=True, note="kept")])
    _, ask = _keys("f")
    label_answers(path, ask, lambda _: None, revisits_labeled=True)
    (item,) = load_labels(path)
    assert (item.faithful, item.note) == (False, "kept")


def test_label_answers_stops_cleanly_at_end_of_input(tmp_path: Path) -> None:
    path = _write(tmp_path, [_item("a"), _item("b")])
    before = path.read_bytes()
    _, ask = _keys()
    tally = label_answers(path, ask, lambda _: None)
    assert tally.unlabeled == 2
    assert path.read_bytes() == before


def test_tally_warns_until_the_labels_can_gate() -> None:
    labels = [_item(str(i), faithful=True, kind=Kind.DOSING) for i in range(25)]
    tally = Tally.of(labels)
    assert any("calibrate needs 30" in w for w in tally.warnings())
    assert any(w.startswith("0 unfaithful") for w in tally.warnings())

    labels += [
        _item(f"u{i}", faithful=False, kind=Kind.BOXED_WARNING)
        for i in range(MIN_EACH_VERDICT)
    ]
    tally = Tally.of(labels)
    assert tally.warnings() == []
    assert "boxed_warning 8 (8 unfaithful), dosing 25 (0 unfaithful)" in tally.summary()


def test_cli_label_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(tmp_path, [_item("a")])
    monkeypatch.setattr(cli, "LABELS", path)
    _, ask = _keys("f", "")
    monkeypatch.setattr("builtins.input", ask)
    CliApp.run(cli.DrugRag, cli_args=["evals", "label"])
    (item,) = load_labels(path)
    assert (item.faithful, item.note) == (False, None)


def test_cli_label_needs_a_labels_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "LABELS", tmp_path / "missing.json")
    with pytest.raises(cli.EvalProblemsError, match="sample-faithfulness"):
        CliApp.run(cli.DrugRag, cli_args=["evals", "label"])
