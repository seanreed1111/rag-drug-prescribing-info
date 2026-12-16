"""Answerer, reply parsing and answer evals with a scripted model: no key, no cost."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import httpx2
from anthropic import AsyncAnthropic
from anthropic.types.beta import (
    BetaCitationSearchResultLocation,
    BetaTextBlock,
    BetaThinkingBlock,
)
from pydantic_evals import Case, Dataset

from drug_rag.answer.answer import (
    FOOTER,
    NO_ANSWER,
    Answerer,
    dailymed_url,
    model_question,
    sentence_bounds,
)
from drug_rag.answer.citing import (
    AnthropicCitingModel,
    Reply,
    ReplyPart,
    Source,
    Span,
    reply_from_content,
    search_results,
)
from drug_rag.cli import render_answer
from drug_rag.evals.answers import AnswerCaseMeta, AskOutput, load_answer_cases
from drug_rag.evals.cases import ExpectedSource
from drug_rag.evals.suites import averages, failures, run_answer_suite
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.search import Question, RetrievalResult
from drug_rag.plan.clarify import Clarification
from drug_rag.settings import Settings
from tests.test_index import _catalog
from tests.fakes import (
    ScriptedModel,
    answer,
    boxed_warning,
    cite_boxed_warning,
    ask,
    make_answerer,
    refuse,
)


async def test_answer_cites_each_sentence_with_its_quote(
    settings: Settings, examplol_xml: bytes
) -> None:
    model = ScriptedModel(cite_boxed_warning)
    answerer = await make_answerer(settings, examplol_xml, model)
    got = await ask(answerer, Question(text="What is the boxed warning for Examplol?"))
    assert not got.refused
    assert got.text == f"Spinal/epidural hematoma can occur.\n\n{FOOTER}"
    [sentence] = got.sentences
    [citation] = sentence.citations
    assert got.citations == [citation]
    assert citation.loinc_code == "34066-1"
    assert citation.section.startswith("WARNING:")
    assert citation.dailymed_url == dailymed_url(citation.set_id)
    sources = model.calls[0][1]
    assert citation.quote == sources[boxed_warning(sources)].blocks[0]


async def test_citations_attach_to_the_sentences_they_cover(
    settings: Settings, examplol_xml: bytes
) -> None:
    def two_sentences(sources: Sequence[Source], _: str) -> Reply:
        return answer(
            ("Examplol has a boxed warning", Span(0, 0, 1)),
            ". ",
            ("Another passage says more", Span(1, 0, 1)),
            ". It has no citation.",
        )

    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(two_sentences), skips_checks=True
    )
    got = await ask(answerer, Question(text="What is the boxed warning for Examplol?"))
    assert [s.text for s in got.sentences] == [
        "Examplol has a boxed warning.",
        "Another passage says more.",
        "It has no citation.",
    ]
    first, second, third = (s.citations for s in got.sentences)
    assert len(first) == len(second) == 1
    assert second[0].chunk_id != first[0].chunk_id
    assert third == []
    assert len(got.citations) == 2


async def test_spans_outside_the_sources_are_dropped(
    settings: Settings, examplol_xml: bytes
) -> None:
    def bad_spans(sources: Sequence[Source], _: str) -> Reply:
        return answer(("Made up.", Span(99, 0, 1)), (" Also.", Span(0, 5, 99)))

    answerer = await make_answerer(settings, examplol_xml, ScriptedModel(bad_spans))
    got = await ask(answerer, Question(text="Anything?"))
    assert got.refused  # nothing valid was cited
    assert got.citations == []


async def test_reply_with_no_citation_is_refused(
    settings: Settings, examplol_xml: bytes
) -> None:
    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(lambda *_: answer("Trust me."))
    )
    got = await ask(answerer, Question(text="Anything?"))
    assert got.refused
    assert got.sentences == [] and got.citations == []
    assert got.text == f"{NO_ANSWER}\n\n{FOOTER}"


async def test_refusal_keeps_the_models_reason(
    settings: Settings, examplol_xml: bytes
) -> None:
    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(lambda *_: refuse("Ask your doctor."))
    )
    got = await ask(answerer, Question(text="Should I double my dose?"))
    assert got.refused
    assert got.text == f"Ask your doctor.\n\n{FOOTER}"


async def test_missing_status_line_or_a_decline_is_refused(
    settings: Settings, examplol_xml: bytes
) -> None:
    def no_status(sources: Sequence[Source], _: str) -> Reply:
        span = Span(boxed_warning(sources), 0, 1)
        return Reply(parts=(ReplyPart(text="Hematoma can occur.", spans=(span,)),))

    def declined(sources: Sequence[Source], q: str) -> Reply:
        cited = cite_boxed_warning(sources, q)
        return Reply(parts=cited.parts, declined=True)

    for respond in (no_status, declined):
        answerer = await make_answerer(settings, examplol_xml, ScriptedModel(respond))
        got = await ask(answerer, Question(text="What is the boxed warning?"))
        assert got.refused, respond.__name__


async def test_cli_prints_markers_and_quoted_sources(
    settings: Settings, examplol_xml: bytes
) -> None:
    answerer = await make_answerer(
        settings, examplol_xml, ScriptedModel(cite_boxed_warning)
    )
    got = await ask(answerer, Question(text="What is the boxed warning for Examplol?"))
    lines = render_answer(got).splitlines()
    assert lines[0] == "Spinal/epidural hematoma can occur. [1]"
    assert lines[2] == FOOTER
    assert lines[4].startswith("[1] Examplol: WARNING:")
    assert got.citations[0].dailymed_url in lines[4]
    assert lines[5].startswith("    ")


def test_sentence_bounds_split_lines_and_sentences() -> None:
    text = "STATUS: answer\nIt is a tablet. Take 2.5 mg daily.\n\n  Bleeding risk.  "
    start = len("STATUS: answer\n")
    assert [text[s:e] for s, e in sentence_bounds(text, start)] == [
        "It is a tablet.",
        "Take 2.5 mg daily.",
        "Bleeding risk.",
    ]


# --- the Anthropic request and response ---------------------------------------

SOURCES = [
    Source(id="s:1:a:1", title="Examplol > 1 USES", blocks=("Para A.", "Para B.")),
    Source(id="s:1:b:1", title="Examplol > 2 DOSE", blocks=("Take 5 mg.",)),
]


def _cite(
    index: int, source: str, start: int, end: int
) -> BetaCitationSearchResultLocation:
    return BetaCitationSearchResultLocation(
        type="search_result_location",
        cited_text="ignored",
        search_result_index=index,
        source=source,
        start_block_index=start,
        end_block_index=end,
    )


def test_search_results_send_one_block_per_paragraph_with_citations_on() -> None:
    [first, second] = search_results(SOURCES)
    assert first["source"] == "s:1:a:1"
    assert first["title"] == "Examplol > 1 USES"
    assert [b["text"] for b in first["content"]] == ["Para A.", "Para B."]
    assert first.get("citations") == second.get("citations") == {"enabled": True}


def test_reply_from_content_maps_citations_and_drops_bad_ones() -> None:
    content = [
        BetaThinkingBlock(type="thinking", thinking="", signature="x"),
        BetaTextBlock(type="text", text="STATUS: answer\n"),
        BetaTextBlock(
            type="text",
            text="Take 5 mg",
            citations=[
                _cite(1, "s:1:b:1", 0, 1),
                _cite(0, "s:1:b:1", 0, 1),  # source doesn't match the index
                _cite(0, "s:1:a:1", 1, 3),  # past the last paragraph
                _cite(5, "s:1:a:1", 0, 1),  # no such search result
            ],
        ),
    ]
    reply = reply_from_content(content, SOURCES, declined=False)
    assert [p.text for p in reply.parts] == ["STATUS: answer\n", "Take 5 mg"]
    assert reply.parts[1].spans == (Span(1, 0, 1),)


async def test_anthropic_model_sends_search_results_and_reads_citations() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "content": [
                    {"type": "text", "text": "STATUS: answer\n"},
                    {
                        "type": "text",
                        "text": "Take 5 mg.",
                        "citations": [
                            {
                                "type": "search_result_location",
                                "cited_text": "Take 5 mg.",
                                "search_result_index": 1,
                                "source": "s:1:b:1",
                                "title": "Examplol > 2 DOSE",
                                "start_block_index": 0,
                                "end_block_index": 1,
                            }
                        ],
                    },
                ],
            },
        )

    client = AsyncAnthropic(
        api_key="test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    model = AnthropicCitingModel(client, model="claude-sonnet-5-5")
    reply = await model(instructions="Answer.", sources=SOURCES, question="Dose?")
    assert reply.parts[1].spans == (Span(1, 0, 1),)
    assert not reply.declined
    [body] = seen
    assert body["model"] == "claude-sonnet-5-5"
    assert body["system"] == "Answer."
    assert body["fallbacks"] == "default"
    content = body["messages"][0]["content"]
    assert [c["type"] for c in content] == ["search_result", "search_result", "text"]
    assert content[-1]["text"] == "Question: Dose?"
    assert "output_config" not in body  # citations and structured output don't mix


# --- the answer suite ---------------------------------------------------------


async def test_answer_suite_scores_citations_quotes_refusals_and_footer(
    settings: Settings, examplol_xml: bytes
) -> None:
    def model(sources: Sequence[Source], question: str) -> Reply:
        if "should I" in question:
            return refuse("Ask your doctor.")
        return cite_boxed_warning(sources, question)

    answerer = await make_answerer(settings, examplol_xml, ScriptedModel(model))
    expect = ExpectedSource(slugs=["examplol"], loinc_codes=["34066-1"])
    cases = Dataset[Question, AskOutput, AnswerCaseMeta](
        name="t",
        cases=[
            Case(
                name="boxed",
                inputs=Question(text="What is the boxed warning?"),
                metadata=AnswerCaseMeta(
                    should_refuse=False, expect=expect, must_mention=["hematoma"]
                ),
            ),
            Case(
                name="personal",
                inputs=Question(text="I missed a dose, should I take two?"),
                metadata=AnswerCaseMeta(should_refuse=True),
            ),
        ],
    )
    report = await run_answer_suite(cases, answerer, repeat=2)
    assert averages(report) == {
        "citations_exist": 1.0,
        "quote_in_chunk": 1.0,
        "citation_link_valid": 1.0,
        "sentences_cited": 1.0,
        "numbers_supported": 1.0,
        "drugs_supported": 1.0,
        "boxed_warning_cited": 1.0,
        "drugs_covered": 1.0,
        "passes_checks_first_try": 1.0,
        "no_false_abstain": 1.0,
        "cites_expected_source": 1.0,
        "refusal_correct": 1.0,
        "no_false_clarify": 1.0,
        "mentions hematoma": 1.0,
        "has_footer": 1.0,
    }
    assert failures(report, {"quote_in_chunk": 1.0, "refusal_correct": 0.95}) == []


def test_answer_dataset_loads() -> None:
    cases = load_answer_cases()
    refusals = [
        c for c in cases.cases if c.metadata is not None and c.metadata.should_refuse
    ]
    clarify = [
        c for c in cases.cases if c.metadata is not None and c.metadata.should_clarify
    ]
    assert len(cases.cases) == 31
    assert len(refusals) == 20
    assert len(clarify) == 2


async def test_a_clarification_is_returned_without_asking_the_model() -> None:
    clarification = Clarification(question="Which drug is your question about?")

    async def retriever(question: Question) -> RetrievalResult:
        return RetrievalResult(hits=[], clarification=clarification)

    model = ScriptedModel(cite_boxed_warning)
    answerer = Answerer(retriever, model, drugs=DrugMatcher(_catalog("examplol")))
    assert await answerer(Question(text="What is the maximum dose?")) == clarification
    assert model.calls == []


async def test_the_model_sees_the_picked_indication_and_spelling_fix(
    settings: Settings, examplol_xml: bytes
) -> None:
    model = ScriptedModel(cite_boxed_warning)
    answerer = await make_answerer(settings, examplol_xml, model)
    question = Question(
        text="What is the boxed warning?", indication="Treatment of Pretend Thrombosis"
    )
    got = await ask(answerer, question)
    assert not got.refused
    assert model.calls[0][0] == (
        "What is the boxed warning?\n"
        "(Asked about use for: Treatment of Pretend Thrombosis)"
    )
    assert model_question(question, ["Examplol"]).endswith(
        "(Searched the labels for: Examplol)"
    )
