"""Download and resolve against a fake DailyMed (httpx2.MockTransport); no network."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import httpx2
import pytest

from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog
from drug_rag.sources.dailymed import USER_AGENT, DailyMedClient
from drug_rag.sources.download import (
    SetIdMismatchError,
    UnpinnedLabelsError,
    download_labels,
)
from drug_rag.sources.manifest import Manifest, sha256_hex
from drug_rag.sources.resolve import is_confident, suggest

BASE = "https://dailymed.test/services/v2"
EXAMPLOL_SET_ID = "0f0e0d0c-0b0a-4909-8807-060504030201"


def _catalog(set_id: str | None = EXAMPLOL_SET_ID) -> Catalog:
    row: dict[str, object] = {
        "slug": "examplol",
        "brand": "Examplol",
        "generic": "examplomab",
        "rank": 1,
    }
    if set_id is not None:
        row["set_id"] = set_id
    return Catalog.model_validate({"label": [row]})


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", dailymed_base_url=BASE)


def _client(handler) -> DailyMedClient:  # noqa: ANN001
    return DailyMedClient(BASE, transport=httpx2.MockTransport(handler))


async def test_download_writes_xml_and_manifest(
    tmp_path: Path, examplol_xml: bytes
) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        assert request.url.path == f"/services/v2/spls/{EXAMPLOL_SET_ID}.xml"
        return httpx2.Response(200, content=examplol_xml)

    settings = _settings(tmp_path)
    async with _client(handler) as client:
        manifest = await download_labels(_catalog(), settings, client)

    entry = manifest.entries["examplol"]
    assert entry.set_id == UUID(EXAMPLOL_SET_ID)
    assert entry.version == 27
    assert entry.sha256 == sha256_hex(examplol_xml)
    assert (settings.data_dir / entry.path).read_bytes() == examplol_xml
    assert Manifest.load(settings.manifest_path) == manifest
    assert seen[0].headers["User-Agent"] == USER_AGENT


async def test_download_refuses_unpinned_labels_before_any_request(
    tmp_path: Path,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no request expected")

    async with _client(handler) as client:
        with pytest.raises(UnpinnedLabelsError, match="examplol"):
            await download_labels(_catalog(set_id=None), _settings(tmp_path), client)


async def test_download_rejects_a_different_label(
    tmp_path: Path, examplol_xml: bytes
) -> None:
    other = "99999999-0b0a-4909-8807-060504030201"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=examplol_xml)

    async with _client(handler) as client:
        with pytest.raises(SetIdMismatchError):
            await download_labels(_catalog(set_id=other), _settings(tmp_path), client)
    assert not (tmp_path / "data" / "manifest.json").exists()


async def test_download_raises_on_http_error(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    async with _client(handler) as client:
        with pytest.raises(httpx2.HTTPStatusError):
            await download_labels(_catalog(), _settings(tmp_path), client)


def _hit(set_id: str, title: str, version: int) -> dict[str, object]:
    return {
        "setid": set_id,
        "title": title,
        "spl_version": version,
        "published_date": "Feb 12, 2026",
    }


async def test_resolve_prefers_the_exact_brand_over_a_sibling_product() -> None:
    import asyncio

    hits = [
        _hit(
            "aaaaaaaa-0000-4000-8000-000000000001",
            "EXAMPLOL FASPRO (EXAMPLOMAB AND HYALURONIDASE) INJECTION [ACME]",
            40,
        ),
        _hit(
            "aaaaaaaa-0000-4000-8000-000000000002",
            "EXAMPLOL (EXAMPLOMAB) INJECTION [ACME]",
            12,
        ),
        _hit(
            "aaaaaaaa-0000-4000-8000-000000000003",
            "OTHERDRUG (EXAMPLOMAB) [REPACKAGER]",
            3,
        ),
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/services/v2/spls.json"
        return httpx2.Response(200, content=json.dumps({"data": hits}).encode())

    label = _catalog(set_id=None).labels[0]
    async with _client(handler) as client:
        suggestion = await suggest(client, label, asyncio.Semaphore(1))

    assert suggestion.best is not None
    assert str(suggestion.best.set_id).endswith("000000000002")
    assert is_confident(suggestion)
    assert (
        len(suggestion.candidates) == 2
    )  # the repackager without the brand is dropped
