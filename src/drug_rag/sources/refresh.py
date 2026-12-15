"""Find labels whose pinned set ID has a newer version than the one on disk."""

from __future__ import annotations

import asyncio
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from drug_rag.sources.catalog import Catalog
from drug_rag.sources.manifest import Manifest
from drug_rag.sources.versions import LatestVersion, VersionSource


class Freshness(StrEnum):
    CURRENT = "current"
    STALE = "stale"  # a newer version is published
    MISSING = "missing"  # pinned but never downloaded
    UNKNOWN = "unknown"  # the source doesn't know this set ID


class LabelFreshness(BaseModel):
    model_config = ConfigDict(frozen=True)

    slug: str
    set_id: UUID
    have: int | None
    latest: LatestVersion | None

    @property
    def status(self) -> Freshness:
        if self.have is None:
            return Freshness.MISSING
        if self.latest is None:
            return Freshness.UNKNOWN
        if self.latest.version > self.have:
            return Freshness.STALE
        return Freshness.CURRENT

    @property
    def needs_download(self) -> bool:
        return self.status in (Freshness.STALE, Freshness.MISSING)


async def check_freshness(
    catalog: Catalog,
    manifest: Manifest,
    source: VersionSource,
    *,
    concurrency: int = 4,
) -> list[LabelFreshness]:
    """Every pinned label's version on disk against the newest the source knows."""
    limit = asyncio.Semaphore(concurrency)

    async def one(slug: str, set_id: UUID) -> LabelFreshness:
        async with limit:
            latest = await source.latest(set_id)
        entry = manifest.entries.get(slug)
        have = entry.version if entry is not None and entry.set_id == set_id else None
        return LabelFreshness(slug=slug, set_id=set_id, have=have, latest=latest)

    return list(
        await asyncio.gather(
            *(
                one(label.slug, label.set_id)
                for label in catalog.pinned
                if label.set_id is not None
            )
        )
    )
