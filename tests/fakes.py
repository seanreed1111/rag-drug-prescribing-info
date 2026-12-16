"""Scripted stand-ins for the paid models: the answer model, the planner and the judge."""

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

from drug_rag.answer.answer import Answer, Answerer
from drug_rag.answer.citing import Reply, ReplyPart, Source, Span
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.index.rerank import Ranked, Reranker
from drug_rag.index.search import Question, RetrievalResult, RetrieveFn, retrieve
from drug_rag.plan.planner import QueryPlan
from drug_rag.settings import Settings
from drug_rag.sources.catalog import LabelSpec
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


async def make_retriever(
    settings: Settings,
    xml: bytes,
    *,
    reranker: Reranker | None = None,
    min_rerank_score: float = 0.0,
    retry_candidates: int | None = None,
) -> RetrieveFn:
    """The Examplol label indexed with hashing embeddings, top 4 hits."""
    manifest = _write_label(settings.data_dir, xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    async def retriever(question: Question) -> RetrievalResult:
        return await retrieve(
            question,
            embedder,
            store,
            k=4,
            reranker=reranker,
            min_rerank_score=min_rerank_score,
            retry_candidates=retry_candidates,
        )

    return retriever


async def make_answerer(
    settings: Settings,
    xml: bytes,
    model: ScriptedModel,
    *,
    skips_checks: bool = False,
    min_rerank_score: float = 0.0,
    retry_candidates: int | None = None,
    reranker: Reranker | None = None,
    deadline_seconds: float | None = None,
) -> Answerer:
    return Answerer(
        await make_retriever(
            settings,
            xml,
            reranker=reranker,
            min_rerank_score=min_rerank_score,
            retry_candidates=retry_candidates,
        ),
        model,
        drugs=DrugMatcher(_catalog("examplol")),
        skips_checks=skips_checks,
        deadline_seconds=deadline_seconds,
    )


async def ask(answerer: Answerer, question: Question) -> Answer:
    """The answer, failing the test if a clarification came back instead."""
    got = await answerer(question)
    assert isinstance(got, Answer), got
    return got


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


@dataclass
class FixedScoreReranker:
    """A ``Reranker`` that keeps vector order and gives every document ``score``."""

    score: float
    model: str = "fixed"

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]:
        return [
            Ranked(index=i, score=self.score) for i in range(min(top_n, len(documents)))
        ]


@dataclass
class ScriptedPlanner:
    """A ``Planner`` that returns ``plan`` (or raises it) and records each question."""

    plan_or_error: QueryPlan | Exception
    questions: list[str] = field(default_factory=list)

    async def plan(self, question: str, labels: Sequence[LabelSpec]) -> QueryPlan:
        self.questions.append(question)
        if isinstance(self.plan_or_error, Exception):
            raise self.plan_or_error
        return self.plan_or_error
