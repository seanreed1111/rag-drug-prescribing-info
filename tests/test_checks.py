"""Runtime answer checks: every sentence cited, numbers and drugs in what it cites,
retrieved boxed warnings cited, one retry, then a refusal. Scripted model, no cost."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence

from drug_rag.answer.answer import (
    FOOTER,
    UNSUPPORTED,
    Answer,
    CitedSentence,
    Citation,
    dailymed_url,
)
from drug_rag.answer.checks import (
    Problem,
    ProblemKind,
    check_answer,
    feedback,
)
from drug_rag.answer.citing import Reply, Source, Span, user_text
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.search import Question
from drug_rag.settings import Settings
from tests.fakes import (
    ScriptedModel,
    answer,
    boxed_warning,
    cite_boxed_warning,
    make_answerer,
)
from tests.test_index import _catalog

SET_ID = "8f4c3f0e-1111-4a5b-9c1d-2e3f4a5b6c7d"


def _citation(slug: str, quote: str, section: str = "2 DOSAGE") -> Citation:
    return Citation(
        chunk_id=f"{slug}-1",
        slug=slug,
        brand=slug.title(),
        set_id=SET_ID,
        version=3,
        effective_date=dt.date(2026, 1, 2),
        loinc_code="34068-7",
        section_number="2",
        section=section,
        quote=quote,
        dailymed_url=dailymed_url(SET_ID),
    )


def _answer(*sentences: CitedSentence) -> Answer:
    citations = list(dict.fromkeys(c for s in sentences for c in s.citations))
    text = " ".join(s.text for s in sentences)
    return Answer(
        text=f"{text}\n\n{FOOTER}",
        sentences=list(sentences),
        citations=citations,
        refused=False,
    )


DRUGS = DrugMatcher(_catalog("examplol", "otherol"))


def test_sentences_need_a_citation_and_their_numbers_and_drugs_in_it() -> None:
    cited = _citation("examplol", "Take 1,000 mg twice daily.", section="2.1 Adults")
    got = check_answer(
        _answer(
            CitedSentence(
                text="Take 1000 mg twice daily (section 2.1).", citations=[cited]
            ),
            CitedSentence(text="Examplol is taken with food.", citations=[cited]),
            CitedSentence(text="Take 5 mg with Otherol.", citations=[cited]),
            CitedSentence(text="Ask your doctor.", citations=[]),
        ),
        [],
        DRUGS,
    )
    assert got == [
        Problem(ProblemKind.NUMBER, "5", sentence=2),
        Problem(ProblemKind.DRUG, "otherol", sentence=2),
        Problem(ProblemKind.NO_CITATION, sentence=3),
    ]


def test_a_drug_named_in_the_cited_quote_is_supported() -> None:
    cited = _citation("examplol", "Avoid use with Otherol.")
    sentence = CitedSentence(text="Don't take it with Otherol.", citations=[cited])
    assert check_answer(_answer(sentence), [], DRUGS) == []


def test_refusals_always_pass() -> None:
    refused = Answer(text=FOOTER, sentences=[], citations=[], refused=True)
    assert check_answer(refused, [], DRUGS) == []


def test_feedback_names_each_failing_sentence() -> None:
    cited = _citation("examplol", "Take 10 mg daily.")
    bad = _answer(CitedSentence(text="Take 20 mg daily.", citations=[cited]))
    text = feedback(check_answer(bad, [], DRUGS), bad)
    assert 'The sentence "Take 20 mg daily." says 20' in text
    assert text.endswith("refuse.")


def test_feedback_goes_after_the_question() -> None:
    assert user_text("Q?", None) == "Question: Q?"
    assert user_text("Q?", "Fix it.") == "Question: Q?\n\nFix it."


async def test_failed_check_retries_once_with_feedback(
    settings: Settings, examplol_xml: bytes
) -> None:
    def uncited_first(sources: Sequence[Source], _: str) -> Reply:
        if model.feedback[-1] is None:
            return answer(
                (
                    "Spinal/epidural hematoma may occur.",
                    Span(boxed_warning(sources), 0, 1),
                ),
                " Ask your doctor.",
            )
        return cite_boxed_warning(sources, _)

    model = ScriptedModel(uncited_first)
    answerer = await make_answerer(settings, examplol_xml, model)
    got = await answerer.answer(Question(text="What is the boxed warning?"))
    assert not got.answer.refused
    assert [p.kind for p in got.first_try] == [ProblemKind.NO_CITATION]
    assert got.problems == []
    assert model.feedback[0] is None
    assert '"Ask your doctor." cites no passage' in str(model.feedback[1])


async def test_failing_twice_refuses(settings: Settings, examplol_xml: bytes) -> None:
    def invents_a_number(sources: Sequence[Source], _: str) -> Reply:
        return answer(
            ("Hematoma can occur within 7 days.", Span(boxed_warning(sources), 0, 1))
        )

    model = ScriptedModel(invents_a_number)
    answerer = await make_answerer(settings, examplol_xml, model)
    got = await answerer.answer(Question(text="What is the boxed warning?"))
    assert got.answer.refused
    assert got.answer.text == f"{UNSUPPORTED}\n\n{FOOTER}"
    assert got.cited == []
    assert [p.kind for p in got.first_try] == [ProblemKind.NUMBER]
    assert len(model.calls) == 2


async def test_a_retrieved_boxed_warning_must_be_cited(
    settings: Settings, examplol_xml: bytes
) -> None:
    def skips_boxed_warning(sources: Sequence[Source], _: str) -> Reply:
        other = next(
            i for i, s in enumerate(sources) if "WARNING" not in s.title.upper()
        )
        return answer(("Examplol is a tablet.", Span(other, 0, 1)))

    model = ScriptedModel(skips_boxed_warning)
    answerer = await make_answerer(settings, examplol_xml, model, skips_checks=True)
    got = await answerer.answer(Question(text="What is the boxed warning?"))
    assert got.problems == [Problem(ProblemKind.BOXED_WARNING, "Examplol")]
    assert not got.answer.refused  # skipped checks return the answer as it is
    assert len(model.calls) == 1
