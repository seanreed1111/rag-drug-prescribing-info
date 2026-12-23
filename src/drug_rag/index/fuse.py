"""Fusing ranked lists: a ``Fuser`` Protocol and reciprocal rank fusion.

Vector search and BM25 score on different scales (cosine distance against a BM25
sum that grows with the query's length), so their scores can't be added. Reciprocal
rank fusion uses only each list's order: a chunk scores ``1 / (k + rank)`` in every
list that has it, and the scores add up. A chunk near the top of both lists beats
one at the top of only one, and a chunk only one search found still gets in.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Fused:
    id: str
    score: float


class Fuser(Protocol):
    def fuse(self, rankings: Sequence[Sequence[str]]) -> list[Fused]:
        """One list of ids, best first, from several lists of ids, each best first."""
        ...


@dataclass(frozen=True)
class ReciprocalRankFusion:
    """RRF (Cormack, Clarke and Buettcher, 2009). ``k`` = 60 is the paper's value.

    A larger ``k`` flattens the gap between ranks, so agreement between the lists
    counts for more than being first in one. Ties keep the order the ids were first
    seen, which puts the earlier list (vector search) first.
    """

    k: int = 60

    def fuse(self, rankings: Sequence[Sequence[str]]) -> list[Fused]:
        scores: dict[str, float] = {}
        for ranking in rankings:
            for rank, chunk_id in enumerate(dict.fromkeys(ranking), start=1):
                scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (self.k + rank)
        order = sorted(scores, key=lambda i: scores[i], reverse=True)
        return [Fused(i, scores[i]) for i in order]
