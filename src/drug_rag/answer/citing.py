"""The model call behind cited answers: label passages in, text with block citations out.

``CitingModel`` is the seam. ``AnthropicCitingModel`` sends each retrieved chunk as an
Anthropic ``search_result`` block, one text block per paragraph, with citations on,
and reads back which blocks each piece of the reply cites. Tests use a scripted fake
of the Protocol, so they need no key and spend nothing.

Citations can't run alongside structured output (the API returns 400) and
pydantic-ai doesn't pass search-result citations through, so this call uses the
anthropic SDK directly and the reply is plain text that ``answer.py`` parses.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from anthropic import AsyncAnthropic
from anthropic.types.beta import (
    BetaCitationSearchResultLocation,
    BetaContentBlock,
    BetaSearchResultBlockParam,
    BetaTextBlockParam,
)

# The API retries a policy decline on the model's default fallback in the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16_000


@dataclass(frozen=True)
class Source:
    """One retrieved chunk as the model sees it: an id, a title and its paragraphs."""

    id: str
    title: str
    blocks: tuple[str, ...]


@dataclass(frozen=True)
class Span:
    """A cited range of paragraphs: ``sources[source].blocks[start:end]``."""

    source: int
    start: int
    end: int


@dataclass(frozen=True)
class ReplyPart:
    """A piece of the reply text and the spans the model cited for it."""

    text: str
    spans: tuple[Span, ...] = ()


@dataclass(frozen=True)
class Reply:
    parts: tuple[ReplyPart, ...] = field(default_factory=tuple)
    declined: bool = False
    """True when the model refused or was cut off; the answer is then refused."""


class CitingModel(Protocol):
    async def __call__(
        self,
        *,
        instructions: str,
        sources: Sequence[Source],
        question: str,
        feedback: str | None = None,
    ) -> Reply:
        """Answer from the sources. ``feedback`` says what was wrong with the last answer."""
        ...


def user_text(question: str, feedback: str | None) -> str:
    text = f"Question: {question}"
    return text if feedback is None else f"{text}\n\n{feedback}"


def search_results(sources: Sequence[Source]) -> list[BetaSearchResultBlockParam]:
    """One ``search_result`` per source; citations must be on for all of them or none."""
    return [
        BetaSearchResultBlockParam(
            type="search_result",
            source=s.id,
            title=s.title,
            content=[BetaTextBlockParam(type="text", text=b) for b in s.blocks],
            citations={"enabled": True},
        )
        for s in sources
    ]


def _span(
    citation: BetaCitationSearchResultLocation, sources: Sequence[Source]
) -> Span | None:
    """The citation as a span, or None when it doesn't point inside a source we sent."""
    i = citation.search_result_index
    if not 0 <= i < len(sources) or citation.source != sources[i].id:
        return None
    start, end = citation.start_block_index, citation.end_block_index
    if not 0 <= start < end <= len(sources[i].blocks):
        return None
    return Span(source=i, start=start, end=end)


def reply_from_content(
    content: Sequence[BetaContentBlock], sources: Sequence[Source], *, declined: bool
) -> Reply:
    """Text blocks with their search-result citations; other blocks are skipped."""
    parts = []
    for block in content:
        if block.type != "text":
            continue
        spans = [
            span
            for c in block.citations or []
            if isinstance(c, BetaCitationSearchResultLocation)
            and (span := _span(c, sources)) is not None
        ]
        parts.append(ReplyPart(text=block.text, spans=tuple(dict.fromkeys(spans))))
    return Reply(parts=tuple(parts), declined=declined)


class AnthropicCitingModel:
    """``CitingModel`` over the Anthropic Messages API with search-result citations."""

    def __init__(self, client: AsyncAnthropic, *, model: str) -> None:
        self._client = client
        self._model = model

    async def __call__(
        self,
        *,
        instructions: str,
        sources: Sequence[Source],
        question: str,
        feedback: str | None = None,
    ) -> Reply:
        response = await self._client.beta.messages.create(
            model=self._model,
            max_tokens=MAX_TOKENS,
            system=instructions,
            messages=[
                {
                    "role": "user",
                    "content": [
                        *search_results(sources),
                        BetaTextBlockParam(
                            type="text", text=user_text(question, feedback)
                        ),
                    ],
                }
            ],
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        declined = response.stop_reason in ("refusal", "max_tokens")
        return reply_from_content(response.content, sources, declined=declined)
