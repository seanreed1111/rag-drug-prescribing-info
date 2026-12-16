"""Answers cited sentence by sentence from label passages, with refusals and a footer.

Each retrieved chunk goes to the model as a search result, one block per paragraph.
The reply starts with ``STATUS: answer`` or ``STATUS: refuse``; the rest is split into
sentences, and each sentence carries the paragraphs the model cited for it. A quote
is always the cited paragraphs of a chunk that was retrieved, taken from what we
sent, so it can't be invented. Personal-advice questions, questions the passages
don't answer and replies with no citation are refused, and so are questions whose
every search reranked below the floor (retrieval says so), without asking the model.
A multi-drug answer must cite every drug that was found, and gets a code-written
"couldn't find" line for each drug whose search came back weak. Every answer goes
through checks.py; one that fails is retried once with the problems spelled out,
then refused. The whole request, retries included, runs under a deadline.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Annotated, Literal

import logfire
from pydantic import BaseModel, ConfigDict, Field
from pydantic_evals import set_eval_attribute

from drug_rag.answer import checks
from drug_rag.answer.citing import CitingModel, Reply, Source, Span
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.search import Question, RetrieveFn, RetrievedChunk
from drug_rag.plan.clarify import Clarification
from drug_rag.tracing import question_attrs

FOOTER = (
    "This comes from FDA prescribing labels and is not medical advice. "
    "Ask a doctor or pharmacist about your own care."
)
NO_PASSAGES = "I couldn't find this in the 50 drug labels I have."
UNINDEXED = "The drug you asked about isn't one of the 50 drug labels I have."
NO_ANSWER = "The label passages I found don't clearly answer this."
UNSUPPORTED = (
    "I couldn't write an answer that the label passages I found fully support."
)
WEAK_MATCH = (
    "The label passages I found don't match this question closely enough to answer it."
)
TIMED_OUT = "I couldn't finish answering this in time. Please try again."
NOT_FOUND_LINE = "I couldn't find this in the {brand} label."
DAILYMED_LABEL_URL = "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={set_id}"

INSTRUCTIONS = """\
You answer questions about prescription drugs using only the FDA prescribing label
passages that come with each question as search results.

Reply in plain text. The first line is exactly one of:
STATUS: answer
STATUS: refuse
Then write the answer, or one short sentence on why you can't answer.

- Use only facts stated in the passages. Never add facts from your own knowledge.
- Cite the passage for every sentence of an answer. Write numbers, doses and drug
  names exactly as the cited passage does.
- If a drug in your answer has a boxed warning in the passages that bears on the
  question, say so first and cite it.
- Refuse when the passages don't answer the question, when it asks about a drug they
  don't cover, or when it asks what the person themself should do (start, stop,
  change or double a dose, mix medicines, whether a drug is safe for them). Then say
  they should ask their doctor or pharmacist.
- Keep answers short and plain. No headings or bullet points. Don't add a disclaimer;
  one is added for you.
"""

_STATUS = re.compile(r"\A\s*STATUS:\s*(answer|refuse)[ \t]*(?:\n|\Z)", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'])")
_WORD = re.compile(r"\w")


def dailymed_url(set_id: str) -> str:
    """DailyMed's page for a label's set ID. It shows DailyMed's current version."""
    return DAILYMED_LABEL_URL.format(set_id=set_id)


class Citation(BaseModel):
    """One cited range of label paragraphs."""

    model_config = ConfigDict(frozen=True)

    chunk_id: str
    slug: str
    brand: str
    set_id: str
    version: int = Field(description="The label version that was indexed.")
    effective_date: dt.date = Field(description="Effective date of that version.")
    loinc_code: str
    section_number: str | None
    section: str = Field(
        description="Section heading path, e.g. 5 WARNINGS > 5.1 Bleeding Risk."
    )
    quote: str = Field(description="The cited label text, word for word.")
    dailymed_url: str = Field(
        description="The label on DailyMed, which shows its current version."
    )


class CitedSentence(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    citations: list[Citation]


class Answer(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["answer"] = "answer"
    text: str = Field(description="The whole answer, or the refusal, plus the footer.")
    sentences: list[CitedSentence] = Field(
        description="The answer sentence by sentence; empty when refused."
    )
    citations: list[Citation] = Field(
        description="Every citation in the sentences, once each."
    )
    refused: bool
    searched_for: list[str] = Field(
        default_factory=list,
        description="Drug names a misspelling in the question was corrected to.",
    )
    not_found: list[str] = Field(
        default_factory=list,
        description="Brands the question named whose label had no close match; the text says so for each.",
    )


type AskResult = Annotated[Answer | Clarification, Field(discriminator="kind")]
"""What ``/ask`` returns: an answer (or refusal), or a question back to the user."""


@dataclass(frozen=True)
class Answered:
    answer: Answer
    retrieved: list[RetrievedChunk]
    cited: list[RetrievedChunk]
    problems: list[checks.Problem] = field(default_factory=list)
    """What the returned answer fails; empty unless checks are skipped."""
    first_try: list[checks.Problem] = field(default_factory=list)
    """What the first answer failed; a retry happened when this isn't empty."""
    top_rerank_score: float | None = None
    abstained: bool = False
    """Refused because every search reranked below the floor; the model wasn't asked."""
    timed_out: bool = False
    """Refused because the request deadline passed."""
    retrieval_retried: bool = False
    """Retrieval retried at least one weak search."""
    clarification: Clarification | None = None
    """Asked back instead of answering; ``answer`` is then a placeholder refusal."""

    @property
    def result(self) -> Answer | Clarification:
        return self.clarification if self.clarification is not None else self.answer

    @property
    def cited_passages(self) -> dict[str, str]:
        return {h.id: h.text for h in self.cited}


def _section(hit: RetrievedChunk) -> str:
    """The section path from the chunk's header line, without the drug name."""
    header = hit.text.split("\n", 1)[0]
    _, sep, path = header.partition(" > ")
    return path if sep else hit.metadata.section_title


def source_of(hit: RetrievedChunk) -> Source:
    """The chunk as a search result: its header as the title, one block per paragraph."""
    header, _, body = hit.text.partition("\n\n")
    blocks = tuple(b for b in body.split("\n\n") if b.strip())
    return Source(id=hit.id, title=header, blocks=blocks or (hit.text,))


def _citation(hit: RetrievedChunk, source: Source, span: Span) -> Citation:
    m = hit.metadata
    return Citation(
        chunk_id=hit.id,
        slug=m.slug,
        brand=m.brand,
        set_id=str(m.set_id),
        version=m.version,
        effective_date=m.effective_date,
        loinc_code=m.loinc_code,
        section_number=m.section_number,
        section=_section(hit),
        quote="\n\n".join(source.blocks[span.start : span.end]),
        dailymed_url=dailymed_url(str(m.set_id)),
    )


def sentence_bounds(text: str, start: int = 0) -> list[tuple[int, int]]:
    """``(start, end)`` of each sentence or line in ``text[start:]``, trimmed."""
    bounds = []
    for line in re.finditer(r"[^\n]+", text[start:]):
        offset = start + line.start()
        cuts: list[int | None] = [
            0,
            *(m.end() for m in _SENTENCE_END.finditer(line.group())),
            None,
        ]
        for a, b in zip(cuts, cuts[1:]):
            piece = line.group()[a:b]
            first = offset + (a or 0)
            s = first + (len(piece) - len(piece.lstrip()))
            e = first + len(piece.rstrip())
            if e > s:
                bounds.append((s, e))
    return bounds


@dataclass(frozen=True)
class Parsed:
    """A reply split into its status and its sentences, each with the spans it cites."""

    status: str | None
    body: str
    sentences: list[tuple[str, list[Span]]]


def parse_reply(reply: Reply) -> Parsed:
    full = "".join(p.text for p in reply.parts)
    offsets: list[tuple[int, int, tuple[Span, ...]]] = []
    at = 0
    for part in reply.parts:
        offsets.append((at, at + len(part.text), part.spans))
        at += len(part.text)
    match = _STATUS.match(full)
    status = match.group(1).lower() if match else None
    start = match.end() if match else 0
    sentences = []
    for s, e in sentence_bounds(full, start):
        spans: dict[Span, None] = {}
        for ps, pe, part_spans in offsets:
            if _WORD.search(full[max(s, ps) : min(e, pe)]):
                spans.update(dict.fromkeys(part_spans))
        sentences.append((full[s:e], list(spans)))
    return Parsed(status=status, body=full[start:].strip(), sentences=sentences)


def _inside(span: Span, sources: list[Source]) -> bool:
    """The span names paragraphs of a source that was sent; anything else is dropped."""
    if not 0 <= span.source < len(sources):
        return False
    return 0 <= span.start < span.end <= len(sources[span.source].blocks)


def with_not_found(answer: Answer, brands: list[str]) -> Answer:
    """The answer with a line for each brand whose label had no close match.

    The lines are written here, not by the model, and go before the footer.
    """
    if answer.refused or not brands:
        return answer
    body = answer.text.removesuffix(f"\n\n{FOOTER}")
    lines = " ".join(NOT_FOUND_LINE.format(brand=b) for b in brands)
    return answer.model_copy(
        update={"text": f"{body}\n\n{lines}\n\n{FOOTER}", "not_found": brands}
    )


def _refusal(text: str) -> Answer:
    return Answer(text=f"{text}\n\n{FOOTER}", sentences=[], citations=[], refused=True)


def build_answer(
    reply: Reply, hits: list[RetrievedChunk], sources: list[Source]
) -> tuple[Answer, list[RetrievedChunk]]:
    """The answer and the chunks it cites. Refused unless the model answered with citations."""
    parsed = parse_reply(reply)
    sentences = [
        CitedSentence(
            text=text,
            citations=[
                _citation(hits[span.source], sources[span.source], span)
                for span in spans
                if _inside(span, sources)
            ],
        )
        for text, spans in parsed.sentences
    ]
    citations = list(dict.fromkeys(c for s in sentences for c in s.citations))
    if reply.declined or parsed.status != "answer" or not citations:
        reason = parsed.body if parsed.status == "refuse" else ""
        return _refusal(reason or NO_ANSWER), []
    by_id = {h.id: h for h in hits}
    cited = [by_id[cid] for cid in dict.fromkeys(c.chunk_id for c in citations)]
    answer = Answer(
        text=f"{parsed.body}\n\n{FOOTER}",
        sentences=sentences,
        citations=citations,
        refused=False,
    )
    return answer, cited


def model_question(question: Question, searched_for: list[str]) -> str:
    """The user's words, plus what they picked and how a misspelling was read."""
    lines = [question.text]
    if question.indication is not None:
        lines.append(f"(Asked about use for: {question.indication})")
    if searched_for:
        lines.append(f"(Searched the labels for: {', '.join(searched_for)})")
    return "\n".join(lines)


def top_rerank_score(hits: list[RetrievedChunk]) -> float | None:
    """The best rerank score, or None when the hits weren't reranked."""
    scores = [h.rerank_score for h in hits if h.rerank_score is not None]
    return max(scores, default=None)


def _kinds(problems: list[checks.Problem]) -> list[str]:
    return [str(p.kind) for p in problems]


class Answerer:
    """Retrieve, ask for an answer cited sentence by sentence, then check it.

    An answer that fails the checks is asked for once more with the problems named,
    and refused if it fails again. ``skips_checks`` returns it as it is instead. When
    retrieval abstained (every search below the floor after its retry) the question
    is refused without asking the model. When retrieval asks a clarifying question
    instead of searching, that question is returned and the model isn't asked
    either. A request still running after ``deadline_seconds`` is refused.
    """

    def __init__(
        self,
        retriever: RetrieveFn,
        model: CitingModel,
        *,
        drugs: DrugMatcher,
        skips_checks: bool = False,
        deadline_seconds: float | None = None,
    ) -> None:
        self._retrieve = retriever
        self._model = model
        self._drugs = drugs
        self._skips_checks = skips_checks
        self._deadline_seconds = deadline_seconds

    async def __call__(self, question: Question) -> Answer | Clarification:
        with logfire.span("answer", **question_attrs(question.text)) as span:
            answered = await self.answer(question)
            span.set_attributes(
                {
                    "clarified": answered.clarification is not None,
                    "refused": answered.answer.refused,
                    "sentences": len(answered.answer.sentences),
                    "citations": [c.chunk_id for c in answered.answer.citations],
                    "retried": bool(answered.first_try),
                    "first_try_problems": _kinds(answered.first_try),
                    "problems": _kinds(answered.problems),
                    "abstained": answered.abstained,
                    "top_rerank_score": answered.top_rerank_score,
                    "timed_out": answered.timed_out,
                    "not_found": len(answered.answer.not_found),
                }
            )
        set_eval_attribute("retrieved_ids", [h.id for h in answered.retrieved])
        set_eval_attribute("cited_passages", answered.cited_passages)
        set_eval_attribute("first_try_problems", _kinds(answered.first_try))
        set_eval_attribute("answer_problems", _kinds(answered.problems))
        set_eval_attribute("abstained", answered.abstained)
        set_eval_attribute("top_rerank_score", answered.top_rerank_score)
        set_eval_attribute("retrieval_retried", answered.retrieval_retried)
        return answered.result

    async def _ask(
        self,
        question: Question,
        hits: list[RetrievedChunk],
        sources: list[Source],
        searched_for: list[str],
        must_cite: list[str],
        feedback: str | None = None,
    ) -> tuple[Answer, list[RetrievedChunk], list[checks.Problem]]:
        reply = await self._model(
            instructions=INSTRUCTIONS,
            sources=sources,
            question=model_question(question, searched_for),
            feedback=feedback,
        )
        answer, cited = build_answer(reply, hits, sources)
        if searched_for:
            answer = answer.model_copy(update={"searched_for": searched_for})
        return (
            answer,
            cited,
            checks.check_answer(answer, hits, self._drugs, must_cite=must_cite),
        )

    async def answer(self, question: Question) -> Answered:
        """The answer plus the chunks behind it, for evals and calibration."""
        try:
            async with asyncio.timeout(self._deadline_seconds):
                return await self._answer(question)
        except TimeoutError:
            return Answered(_refusal(TIMED_OUT), [], [], timed_out=True)

    async def _answer(self, question: Question) -> Answered:
        result = await self._retrieve(question)
        if result.clarification is not None:
            return Answered(
                answer=_refusal(NO_PASSAGES),
                retrieved=[],
                cited=[],
                clarification=result.clarification,
            )
        retried = bool(result.retries)
        if result.abstained:
            scores = [s for s in result.search_scores if s is not None]
            return Answered(
                _refusal(WEAK_MATCH),
                [],
                [],
                top_rerank_score=max(scores, default=None),
                abstained=True,
                retrieval_retried=retried,
            )
        hits, searched_for, must_cite = (
            result.hits,
            result.searched_for,
            result.must_cite,
        )
        if not hits:
            reason = UNINDEXED if result.unindexed else NO_PASSAGES
            return Answered(
                answer=_refusal(reason),
                retrieved=[],
                cited=[],
                retrieval_retried=retried,
            )
        top = top_rerank_score(hits)
        sources = [source_of(h) for h in hits]
        answer, cited, problems = await self._ask(
            question, hits, sources, searched_for, must_cite
        )
        first_try = problems
        if problems and not self._skips_checks:
            answer, cited, problems = await self._ask(
                question,
                hits,
                sources,
                searched_for,
                must_cite,
                checks.feedback(problems, answer),
            )
            if problems:
                answer, cited, problems = _refusal(UNSUPPORTED), [], []
        return Answered(
            with_not_found(answer, result.not_found),
            hits,
            cited,
            problems,
            first_try=first_try,
            top_rerank_score=top,
            retrieval_retried=retried,
        )
