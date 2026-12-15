"""Suggest DailyMed set IDs for labels that aren't pinned yet.

DailyMed search returns many SPLs per name: repackagers, other strengths, a
subcutaneous form next to the IV one (Darzalex vs Darzalex Faspro). Suggestions are
ranked, never trusted: a person reviews each one before it goes into labels.toml.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from uuid import UUID

from drug_rag.sources.catalog import LabelSpec
from drug_rag.sources.dailymed import DailyMedClient, SplSummary


@dataclass(frozen=True)
class Suggestion:
    label: LabelSpec
    candidates: tuple[SplSummary, ...]

    @property
    def best(self) -> SplSummary | None:
        return self.candidates[0] if self.candidates else None


def _score(label: LabelSpec, hit: SplSummary) -> tuple[int, int]:
    """Higher is better: exact brand title first, then newest version."""
    title = hit.title.upper()
    brand = re.escape(label.brand.upper())
    if re.match(rf"^{brand}\s*(®|\(|$)", title):
        rank = 3  # "ELIQUIS (APIXABAN) TABLET ..."
    elif re.match(rf"^{brand}\b", title):
        rank = 2  # "DARZALEX FASPRO ..." for brand Darzalex: same brand, other product
    elif re.search(rf"\b{brand}\b", title):
        rank = 1
    else:
        rank = 0
    return rank, hit.version


async def suggest(
    client: DailyMedClient,
    label: LabelSpec,
    limit: asyncio.Semaphore,
) -> Suggestion:
    seen: dict[UUID, SplSummary] = {}
    for term in (label.brand, label.generic):
        async with limit:
            hits = await client.search(term)
        for hit in hits:
            seen.setdefault(hit.set_id, hit)
    ranked = sorted(
        (hit for hit in seen.values() if _score(label, hit)[0] > 0),
        key=lambda hit: _score(label, hit),
        reverse=True,
    )
    return Suggestion(label=label, candidates=tuple(ranked))


def is_confident(suggestion: Suggestion) -> bool:
    """One exact-title match and no other exact match competing with it."""
    exact = [
        hit for hit in suggestion.candidates if _score(suggestion.label, hit)[0] == 3
    ]
    return len(exact) == 1
