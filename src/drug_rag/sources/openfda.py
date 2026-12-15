"""openFDA's drug label endpoint, used only to check which label version is current.

Labels themselves always come from DailyMed SPL XML. openFDA updates weekly and
carries ``set_id``, ``version`` and ``effective_time`` for each label, so it is a
second opinion on freshness when ``DRUG_RAG_USES_OPENFDA_SOURCE=true``.
Docs: https://open.fda.gov/apis/drug/label/searchable-fields
"""

from __future__ import annotations

import datetime as dt
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx2

from drug_rag.sources.dailymed import USER_AGENT
from drug_rag.sources.versions import LatestVersion


class OpenFdaClient:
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

    async def latest(self, set_id: UUID) -> LatestVersion | None:
        resp = await self._client.get(
            "drug/label.json", params={"search": f'set_id:"{set_id}"', "limit": 1}
        )
        if resp.status_code == 404:  # openFDA answers "no matches" with a 404
            return None
        resp.raise_for_status()
        results = resp.json().get("results") or []
        if not results:
            return None
        item = results[0]
        effective = item.get("effective_time")
        return LatestVersion(
            version=int(item["version"]),
            effective_date=(
                dt.datetime.strptime(effective, "%Y%m%d").date() if effective else None
            ),
        )
