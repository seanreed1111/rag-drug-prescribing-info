"""Scripted stand-ins for the paid models: the answer model and the faithfulness judge."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from drug_rag.answer.answer import Answerer
from drug_rag.answer.citing import Reply, ReplyPart, Source, Span
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.index.search import Question, RetrievalResult, retrieve
from drug_rag.settings import Settings
from tests.test_index import _catalog, _store, _write_label

type Respond = Callable[[Sequence[Source], str], Reply]


@dataclass
class ScriptedModel:
    """A ``CitingModel`` that answers with ``respond(sources, question)``."""

    respond: Respond
    calls: list[tuple[str, list[Source]]] = field(default_factory=list)
    feedback: list[str | None] = field(default_factory=list)

    async def __call__(
        self,
        *,
        instructions: str,
        sources: Sequence[Source],
        question: str,
        feedback: str | None = None,
    ) -> Reply:
        self.calls.append((question, list(sources)))
        self.feedback.append(feedback)
        return self.respond(sources, question)


def answer(*pieces: str | tuple[str, Span]) -> Reply:
    """A ``STATUS: answer`` reply; a ``(text, span)`` piece is cited, a plain string isn't."""
    parts = [ReplyPart(text="STATUS: answer\n")]
    for piece in pieces:
        if isinstance(piece, tuple):
            parts.append(ReplyPart(text=piece[0], spans=(piece[1],)))
        else:
            parts.append(ReplyPart(text=piece))
    return Reply(parts=tuple(parts))


def refuse(reason: str) -> Reply:
    return Reply(parts=(ReplyPart(text=f"STATUS: refuse\n{reason}"),))


def boxed_warning(sources: Sequence[Source]) -> int:
    return next(i for i, s in enumerate(sources) if "> WARNING:" in s.title)


def cite_boxed_warning(sources: Sequence[Source], question: str) -> Reply:
    return answer(
        ("Spinal/epidural hematoma can occur.", Span(boxed_warning(sources), 0, 1))
    )


async def make_answerer(
    settings: Settings, xml: bytes, model: ScriptedModel, *, skips_checks: bool = False
) -> Answerer:
    manifest = _write_label(settings.data_dir, xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    async def retriever(question: Question) -> RetrievalResult:
        return await retrieve(question, embedder, store, k=4)

    return Answerer(
        retriever,
        model,
        drugs=DrugMatcher(_catalog("examplol")),
        skips_checks=skips_checks,
    )


def scripted_agent(output: Callable[[str], BaseModel]) -> FunctionModel:
    """A pydantic-ai model that returns ``output(prompt)`` through its output tool."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            str(part.content)
            for part in reversed(messages[-1].parts)
            if isinstance(part, UserPromptPart)
        )
        tool = info.output_tools[0].name
        return ModelResponse(
            parts=[ToolCallPart(tool_name=tool, args=output(prompt).model_dump())]
        )

    return FunctionModel(respond)
