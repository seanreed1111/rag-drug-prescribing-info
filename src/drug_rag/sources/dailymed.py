"""Async client for the DailyMed web services (v2).

Docs: https://dailymed.nlm.nih.gov/dailymed/app-support-web-services.cfm
No API key is needed. Requests carry an honest User-Agent naming this project.
"""

from __future__ import annotations

import datetime as dt
from types import TracebackType
from typing import Annotated, Self
from uuid import UUID

import httpx2
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from drug_rag.sources.versions import LatestVersion

USER_AGENT = "drug-rag/0.2 (+https://github.com/seanreed1111/rag-drug-prescribing-info)"


def _parse_dailymed_date(value: object) -> object:
    """DailyMed returns dates like "Feb 12, 2026"."""
    if isinstance(value, str):
        return dt.datetime.strptime(value.strip(), "%b %d, %Y").date()
    return value


DailyMedDate = Annotated[dt.date, BeforeValidator(_parse_dailymed_date)]


class SplSummary(BaseModel):
    """One search hit from ``/spls.json``."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    set_id: UUID = Field(alias="setid")
    title: str
    version: int = Field(alias="spl_version")
    published_date: DailyMedDate


class SplVersion(BaseModel):
    """One entry from ``/spls/{setid}/history.json``."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    version: int = Field(alias="spl_version")
    published_date: DailyMedDate


class DailyMedClient:
    """Thin wrapper over ``httpx2.AsyncClient``; use as an async context manager."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 60.0,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx2.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"User-Agent": USER_AGENT},
            timeout=timeout_seconds,
            follow_redirects=True,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._client.aclose()

    async def search(self, drug_name: str, *, page_size: int = 20) -> list[SplSummary]:
        resp = await self._client.get(
            "spls.json", params={"drug_name": drug_name, "pagesize": page_size}
        )
        resp.raise_for_status()
        return [SplSummary.model_validate(item) for item in resp.json().get("data", [])]

    async def history(self, set_id: UUID) -> list[SplVersion]:
        resp = await self._client.get(f"spls/{set_id}/history.json")
        resp.raise_for_status()
        return [SplVersion.model_validate(item) for item in resp.json().get("data", [])]

    async def latest(self, set_id: UUID) -> LatestVersion | None:
        """The newest published version of a label, from its history."""
        versions = await self.history(set_id)
        if not versions:
            return None
        newest = max(versions, key=lambda v: v.version)
        return LatestVersion(
            version=newest.version, effective_date=newest.published_date
        )

    async def fetch_spl_xml(self, set_id: UUID) -> bytes:
        """The current version of a label as SPL XML."""
        resp = await self._client.get(f"spls/{set_id}.xml")
        resp.raise_for_status()
        return resp.content
