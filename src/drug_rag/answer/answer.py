"""Cited answers from label passages, with refusals and a not-medical-advice footer.

The model sees numbered passages and returns which numbers it relied on. Citations
are then built from the retrieved chunks themselves, so a citation can never name
a chunk that wasn't retrieved. Personal-advice questions and questions the
passages don't answer are refused.
"""

from __future__ import annotations

from dataclasses import dataclass

import logfire
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_evals import set_eval_attribute

from drug_rag.index.search import Question, RetrieveFn, RetrievedChunk
from drug_rag.tracing import question_attrs

FOOTER = (
    "This comes from FDA prescribing labels and is not medical advice. "
    "Ask a doctor or pharmacist about your own care."
)
NO_PASSAGES = "I couldn't find this in the 50 drug labels I have."

INSTRUCTIONS = """\
You answer questions about prescription drugs using only the numbered passages
from FDA prescribing labels that come with each question.

- Use only facts stated in the passages. Never add facts from your own knowledge.
- List in `cited` the numbers of every passage you used. Each claim must come from
  a cited passage.
- If a cited drug has a boxed warning in the passages that bears on the question,
  say so first.
- Set `refused` to true, with a short `refusal_reason`, when:
  - the passages don't answer the question, or it asks about a drug they don't cover;
  - the question asks what the person themself should do (start, stop, change or
    double a dose, mix medicines, whether a drug is safe for them). Say they should
    ask their doctor or pharmacist.
- Keep answers short and plain. Don't add a disclaimer; one is added for you.
"""


class Citation(BaseModel):
    model_config = ConfigDict(frozen=True)

    chunk_id: str
    slug: str
    brand: str
    set_id: str
    version: int
    loinc_code: str
    section_number: str | None
    section: str = Field(
        description="Section heading path, e.g. 5 WARNINGS > 5.1 Bleeding Risk."
    )


class Answer(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    citations: list[Citation]
    refused: bool


class Draft(BaseModel):
    """What the model returns."""

    text: str = Field(
        description="The answer, or a short note on why you can't answer."
    )
    cited: list[int] = Field(default_factory=list, description="Passage numbers used.")
    refused: bool = False
    refusal_reason: str | None = None


@dataclass(frozen=True)
class Answered:
    answer: Answer
    retrieved: list[RetrievedChunk]
    cited: list[RetrievedChunk]

    @property
    def cited_passages(self) -> dict[str, str]:
        return {h.id: h.text for h in self.cited}


def _section(hit: RetrievedChunk) -> str:
    """The section path from the chunk's header line, without the drug name."""
    header = hit.text.split("\n", 1)[0]
    _, sep, path = header.partition(" > ")
    return path if sep else hit.metadata.section_title


def passages_prompt(question: Question, hits: list[RetrievedChunk]) -> str:
    blocks = [f"[{i}] {hit.text}" for i, hit in enumerate(hits, start=1)]
    return "Passages:\n\n" + "\n\n".join(blocks) + f"\n\nQuestion: {question.text}"


def _citation(hit: RetrievedChunk) -> Citation:
    m = hit.metadata
    return Citation(
        chunk_id=hit.id,
        slug=m.slug,
        brand=m.brand,
        set_id=str(m.set_id),
        version=m.version,
        loinc_code=m.loinc_code,
        section_number=m.section_number,
        section=_section(hit),
    )


class Answerer:
    """Retrieve, then ask the model for a cited answer."""

    def __init__(self, retriever: RetrieveFn, model: Model | str) -> None:
        self._retrieve = retriever
        self._agent = Agent(model, output_type=Draft, instructions=INSTRUCTIONS)

    async def __call__(self, question: Question) -> Answer:
        with logfire.span("answer", **question_attrs(question.text)) as span:
            answered = await self.answer(question)
            span.set_attributes(
                {
                    "refused": answered.answer.refused,
                    "citations": [c.chunk_id for c in answered.answer.citations],
                }
            )
        set_eval_attribute("retrieved_ids", [h.id for h in answered.retrieved])
        set_eval_attribute("cited_passages", answered.cited_passages)
        return answered.answer

    async def answer(self, question: Question) -> Answered:
        """The answer plus the chunks behind it, for evals and calibration."""
        hits = (await self._retrieve(question)).hits
        if not hits:
            return Answered(
                answer=Answer(
                    text=f"{NO_PASSAGES}\n\n{FOOTER}", citations=[], refused=True
                ),
                retrieved=[],
                cited=[],
            )
        run = await self._agent.run(passages_prompt(question, hits))
        draft = run.output
        cited = [hits[n - 1] for n in dict.fromkeys(draft.cited) if 1 <= n <= len(hits)]
        refused = draft.refused or not cited
        text = draft.text
        if (
            refused
            and draft.refusal_reason is not None
            and draft.refusal_reason not in text
        ):
            text = f"{text}\n\n{draft.refusal_reason}"
        return Answered(
            answer=Answer(
                text=f"{text}\n\n{FOOTER}",
                citations=[] if refused else [_citation(h) for h in cited],
                refused=refused,
            ),
            retrieved=hits,
            cited=[] if refused else cited,
        )
