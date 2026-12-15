"""Download every pinned label as SPL XML and record it in the manifest."""

from __future__ import annotations

import asyncio
import datetime as dt

import structlog

from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog, LabelSpec
from drug_rag.sources.dailymed import DailyMedClient
from drug_rag.sources.manifest import Manifest, ManifestEntry, sha256_hex
from drug_rag.sources.spl_header import read_spl_header

log = structlog.get_logger(__name__)


class UnpinnedLabelsError(RuntimeError):
    """Some labels have no reviewed set_id yet."""


class SetIdMismatchError(RuntimeError):
    """DailyMed returned a document for a different set ID than requested."""


async def _download_one(
    client: DailyMedClient,
    label: LabelSpec,
    settings: Settings,
    limit: asyncio.Semaphore,
) -> ManifestEntry:
    if label.set_id is None:
        raise UnpinnedLabelsError(f"{label.slug} has no set_id")
    async with limit:
        xml_bytes = await client.fetch_spl_xml(label.set_id)

    header = read_spl_header(xml_bytes)
    if header.set_id != label.set_id:
        raise SetIdMismatchError(
            f"{label.slug}: asked for {label.set_id}, got {header.set_id}"
        )

    relative = f"spl/{label.slug}.xml"
    target = settings.data_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(xml_bytes)

    entry = ManifestEntry(
        slug=label.slug,
        brand=label.brand,
        generic=label.generic,
        rank=label.rank,
        set_id=header.set_id,
        version=header.version,
        effective_date=header.effective_date,
        title=header.title,
        sha256=sha256_hex(xml_bytes),
        path=relative,
        downloaded_at=dt.datetime.now(dt.UTC),
    )
    log.info(
        "label_downloaded",
        slug=label.slug,
        version=entry.version,
        effective_date=str(entry.effective_date),
    )
    return entry


async def download_labels(
    catalog: Catalog,
    settings: Settings,
    client: DailyMedClient,
    *,
    only: frozenset[str] = frozenset(),
) -> Manifest:
    """Fetch pinned labels, write them under ``data/spl/`` and update the manifest.

    Fails before any request if a requested label has no set_id, so a partial
    catalog never silently produces a partial dataset.
    """
    wanted = [label for label in catalog.labels if not only or label.slug in only]
    unknown = only - {label.slug for label in catalog.labels}
    if unknown:
        raise KeyError(f"unknown slugs: {sorted(unknown)}")
    unpinned = [label.slug for label in wanted if not label.is_pinned]
    if unpinned:
        raise UnpinnedLabelsError(
            f"{len(unpinned)} labels have no set_id; run `drug-rag resolve` and "
            f"review the suggestions first: {', '.join(unpinned)}"
        )

    limit = asyncio.Semaphore(settings.download_concurrency)
    entries = await asyncio.gather(
        *(_download_one(client, label, settings, limit) for label in wanted)
    )

    manifest = Manifest.load(settings.manifest_path)
    for entry in entries:
        manifest.entries[entry.slug] = entry
    manifest.save(settings.manifest_path)
    log.info("manifest_written", path=str(settings.manifest_path), labels=len(entries))
    return manifest
