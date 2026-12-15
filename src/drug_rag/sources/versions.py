"""Which version of a label is current, from DailyMed or openFDA."""

from __future__ import annotations

import datetime as dt
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class LatestVersion(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: int
    effective_date: dt.date | None = None


class VersionSource(Protocol):
    async def latest(self, set_id: UUID) -> LatestVersion | None: ...
