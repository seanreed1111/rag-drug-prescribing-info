"""Suggests DRUG_RAG_MIN_RERANK_SCORE from the eval questions.

Each question is retrieved and reranked (paid Cohere calls, no answer calls) with
the floor and the retry off. The floor applies to each search, and a question is
refused only when every search is below it, so a question's score is its best
search's first-pass score. The floor is the highest such score that still answers
all but ``max_false_abstain`` of the questions that should be answered. Questions that should be refused are
reported, not used to set the floor: personal-advice questions retrieve well and are
refused by the answer model, not by the floor.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
from dataclasses import dataclass

from drug_rag.index.search import Question, RetrieveFn

DEFAULT_MAX_FALSE_ABSTAIN = 0.02


@dataclass(frozen=True)
class FloorPoint:
    question: Question
    should_refuse: bool
    top_score: float | None = None
    clarified: bool = False
    """Asked back instead of searched; no score, and left out of the floor."""


@dataclass(frozen=True)
class FloorSuggestion:
    floor: float
    answerable: int
    false_abstains: int
    should_refuse: int
    refusals_caught: int

    def summary(self) -> str:
        return (
            f"Suggested floor {self.floor:.3f}: it would refuse {self.false_abstains} of "
            f"{self.answerable} questions that should be answered, and "
            f"{self.refusals_caught} of {self.should_refuse} that should be refused."
        )


async def top_scores(
    points: Iterable[FloorPoint], retrieve: RetrieveFn, *, max_concurrency: int = 4
) -> list[FloorPoint]:
    """Each point with its best search's first-pass rerank score (None if no hits)."""
    gate = asyncio.Semaphore(max_concurrency)

    async def score(point: FloorPoint) -> FloorPoint:
        async with gate:
            result = await retrieve(point.question)
        if result.clarification is not None:
            return FloorPoint(point.question, point.should_refuse, clarified=True)
        if any(h.rerank_score is None for h in result.hits):
            raise ValueError(
                "the floor needs rerank scores; unset DRUG_RAG_SKIPS_RERANK"
            )
        top = max((s for s in result.search_scores if s is not None), default=None)
        return FloorPoint(point.question, point.should_refuse, top)

    return list(await asyncio.gather(*(score(p) for p in points)))


def suggest_floor(
    points: list[FloorPoint], *, max_false_abstain: float = DEFAULT_MAX_FALSE_ABSTAIN
) -> FloorSuggestion:
    """The highest floor that refuses at most ``max_false_abstain`` of answerable questions.

    A question with no hits counts as a score of 0; one that was asked back instead
    of searched doesn't count. An answer is refused when its top
    score is below the floor, so the floor is the score of the first answerable
    question that must still be answered.
    """
    searched = [p for p in points if not p.clarified]
    answerable = sorted(p.top_score or 0.0 for p in searched if not p.should_refuse)
    refuse = [p.top_score or 0.0 for p in searched if p.should_refuse]
    allowed = math.floor(max_false_abstain * len(answerable))
    floor = answerable[allowed] if answerable else 0.0
    return FloorSuggestion(
        floor=floor,
        answerable=len(answerable),
        false_abstains=sum(s < floor for s in answerable),
        should_refuse=len(refuse),
        refusals_caught=sum(s < floor for s in refuse),
    )
