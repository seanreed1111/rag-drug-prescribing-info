"""``drug-rag`` command line, built on pydantic-settings' CLI support.

drug-rag resolve            suggest set IDs for unpinned labels
drug-rag resolve --write    also pin the suggestions that have one clear match
drug-rag download           fetch every pinned label as SPL XML
drug-rag download --only eliquis,keytruda
"""

from __future__ import annotations

import asyncio
import sys

import structlog
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, CliApp, CliSubCommand, SettingsConfigDict

from drug_rag.log import configure_logging
from drug_rag.settings import get_settings
from drug_rag.sources.catalog import LABELS_FILE, load_catalog, pin_set_ids
from drug_rag.sources.dailymed import DailyMedClient
from drug_rag.sources.download import (
    SetIdMismatchError,
    UnpinnedLabelsError,
    download_labels,
)
from drug_rag.sources.resolve import is_confident, suggest

log = structlog.get_logger(__name__)


def _client() -> DailyMedClient:
    settings = get_settings()
    return DailyMedClient(
        settings.dailymed_base_url, timeout_seconds=settings.http_timeout_seconds
    )


class Resolve(BaseModel):
    """Suggest DailyMed set IDs for labels in labels.toml that have none."""

    write: bool = Field(
        default=False,
        description="Pin suggestions with exactly one exact-title match. Review the diff.",
    )

    async def cli_cmd(self) -> None:
        catalog = load_catalog()
        todo = catalog.unpinned
        if not todo:
            print("Every label is pinned.")
            return
        limit = asyncio.Semaphore(get_settings().download_concurrency)
        async with _client() as client:
            suggestions = await asyncio.gather(
                *(suggest(client, label, limit) for label in todo)
            )

        chosen = {}
        for s in suggestions:
            confident = is_confident(s)
            mark = "ok " if confident else "?? "
            print(f"{mark}{s.label.slug} ({s.label.brand} / {s.label.generic})")
            for hit in s.candidates[:5]:
                print(
                    f"      {hit.set_id}  v{hit.version}  {hit.published_date}  {hit.title}"
                )
            if not s.candidates:
                print("      no candidates found")
            if confident and s.best is not None:
                chosen[s.label.slug] = s.best.set_id

        print(
            f"\n{len(chosen)} of {len(todo)} have one clear match; "
            f"{len(todo) - len(chosen)} need a manual pick."
        )
        if self.write and chosen:
            pin_set_ids(LABELS_FILE, chosen)
            print(f"Pinned {len(chosen)} set IDs in {LABELS_FILE}. Review the diff.")


class Download(BaseModel):
    """Download every pinned label as SPL XML and update data/manifest.json."""

    only: list[str] = Field(
        default_factory=list, description="Slugs to download, e.g. eliquis,keytruda."
    )

    async def cli_cmd(self) -> None:
        settings = get_settings()
        async with _client() as client:
            manifest = await download_labels(
                load_catalog(), settings, client, only=frozenset(self.only)
            )
        print(f"{len(manifest.entries)} labels in {settings.manifest_path}")


class DrugRag(BaseSettings):
    """Search and answer questions over FDA prescribing information."""

    model_config = SettingsConfigDict(
        cli_prog_name="drug-rag",
        cli_kebab_case=True,
        cli_implicit_flags=True,
        cli_parse_args=False,
    )

    resolve: CliSubCommand[Resolve]
    download: CliSubCommand[Download]

    def cli_cmd(self) -> None:
        CliApp.run_subcommand(self)


def main(argv: list[str] | None = None) -> None:
    configure_logging(logs_are_json=get_settings().logs_are_json)
    try:
        CliApp.run(DrugRag, cli_args=sys.argv[1:] if argv is None else argv)
    except (UnpinnedLabelsError, SetIdMismatchError, KeyError) as exc:
        log.error("command_failed", error=str(exc))
        raise SystemExit(1) from exc
