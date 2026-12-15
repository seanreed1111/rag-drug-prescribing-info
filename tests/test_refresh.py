"""Freshness checks against fake DailyMed and openFDA services; no network."""

from __future__ import annotations

import datetime as dt
import json
from uuid import UUID

import httpx2

from drug_rag.sources.catalog import Catalog
from drug_rag.sources.dailymed import USER_AGENT, DailyMedClient
from drug_rag.sources.manifest import Manifest, ManifestEntry
from drug_rag.sources.openfda import OpenFdaClient
from drug_rag.sources.refresh import Freshness, check_freshness
from drug_rag.sources.versions import LatestVersion

A = UUID("0f0e0d0c-0b0a-4909-8807-060504030201")
B = UUID("1f0e0d0c-0b0a-4909-8807-060504030201")
C = UUID("2f0e0d0c-0b0a-4909-8807-060504030201")


def _catalog() -> Catalog:
    return Catalog.model_validate(
        {
            "label": [
                {
                    "slug": "alpha",
                    "brand": "Alpha",
                    "generic": "a",
                    "rank": 1,
                    "set_id": str(A),
                },
                {
                    "slug": "beta",
                    "brand": "Beta",
                    "generic": "b",
                    "rank": 2,
                    "set_id": str(B),
                },
                {
                    "slug": "gamma",
                    "brand": "Gamma",
                    "generic": "c",
                    "rank": 3,
                    "set_id": str(C),
                },
                {"slug": "delta", "brand": "Delta", "generic": "d", "rank": 4},
            ]
        }
    )


def _entry(slug: str, set_id: UUID, version: int) -> ManifestEntry:
    return ManifestEntry(
        slug=slug,
        brand=slug.title(),
        generic="x",
        rank=1,
        set_id=set_id,
        version=version,
        effective_date=dt.date(2026, 1, 1),
        title=slug,
        sha256="0" * 64,
        path=f"spl/{slug}.xml",
        downloaded_at=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
    )


class FixedSource:
    def __init__(self, versions: dict[UUID, int]) -> None:
        self.versions = versions

    async def latest(self, set_id: UUID) -> LatestVersion | None:
        v = self.versions.get(set_id)
        return LatestVersion(version=v) if v is not None else None


async def test_freshness_sorts_labels_into_current_stale_missing_unknown() -> None:
    manifest = Manifest(
        entries={"alpha": _entry("alpha", A, 5), "beta": _entry("beta", B, 3)}
    )
    source = FixedSource({A: 5, B: 4, C: 1})
    results = {r.slug: r for r in await check_freshness(_catalog(), manifest, source)}
    assert results.keys() == {"alpha", "beta", "gamma"}  # delta isn't pinned
    assert results["alpha"].status is Freshness.CURRENT
    assert results["beta"].status is Freshness.STALE
    assert results["gamma"].status is Freshness.MISSING
    assert [s for s, r in sorted(results.items()) if r.needs_download] == [
        "beta",
        "gamma",
    ]

    unknown = await check_freshness(_catalog(), manifest, FixedSource({}))
    assert {r.slug: r.status for r in unknown}["alpha"] is Freshness.UNKNOWN


async def test_a_repinned_label_counts_as_missing() -> None:
    manifest = Manifest(entries={"alpha": _entry("alpha", B, 9)})  # old pin on disk
    results = await check_freshness(_catalog(), manifest, FixedSource({A: 1}))
    assert {r.slug: r.status for r in results}["alpha"] is Freshness.MISSING


async def test_dailymed_latest_is_the_highest_version_in_history() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/services/v2/spls/{A}/history.json"
        assert request.headers["User-Agent"] == USER_AGENT
        data = [
            {"spl_version": 27, "published_date": "Jan 05, 2026"},
            {"spl_version": 28, "published_date": "Mar 10, 2026"},
        ]
        return httpx2.Response(200, json={"data": data})

    async with DailyMedClient(
        "https://dailymed.test/services/v2", transport=httpx2.MockTransport(handler)
    ) as client:
        latest = await client.latest(A)
    assert latest == LatestVersion(version=28, effective_date=dt.date(2026, 3, 10))


async def test_openfda_reads_version_and_treats_404_as_unknown() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/drug/label.json"
        assert (
            request.url.params["search"]
            == f'set_id:"{request.url.params["search"].split(chr(34))[1]}"'
        )
        if str(B) in request.url.params["search"]:
            return httpx2.Response(404, json={"error": {"code": "NOT_FOUND"}})
        body = {
            "results": [
                {"set_id": str(A), "version": "31", "effective_time": "20260214"}
            ]
        }
        return httpx2.Response(200, content=json.dumps(body))

    async with OpenFdaClient(
        "https://openfda.test", transport=httpx2.MockTransport(handler)
    ) as client:
        assert await client.latest(A) == LatestVersion(
            version=31, effective_date=dt.date(2026, 2, 14)
        )
        assert await client.latest(B) is None
