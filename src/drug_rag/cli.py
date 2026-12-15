"""``drug-rag`` command line, built on pydantic-settings' CLI support.

drug-rag resolve            suggest set IDs for unpinned labels
drug-rag resolve --write    also pin the suggestions that have one clear match
drug-rag download           fetch every pinned label as SPL XML
drug-rag download --only eliquis,keytruda
drug-rag ingest --dry-run   parse and chunk every label, no embedding cost
drug-rag ingest             embed and index (needs DRUG_RAG_COHERE_API_KEY in .env)
drug-rag search "What is the boxed warning for Eliquis?" --brand Eliquis
"""

from __future__ import annotations

import asyncio
import sys

import cohere
import structlog
from pydantic import BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    CliApp,
    CliPositionalArg,
    CliSubCommand,
    SettingsConfigDict,
)

from drug_rag.index.embed import CohereEmbedder
from drug_rag.index.ingest import (
    DuplicateChunkIdError,
    IncompleteIndexError,
    LabelFileChangedError,
    MissingLabelsError,
    ingest,
    plan,
)
from drug_rag.index.search import search
from drug_rag.index.store import ChromaStore, EmbeddingModelMismatchError
from drug_rag.log import configure_logging
from drug_rag.settings import Settings, get_settings
from drug_rag.sources.catalog import LABELS_FILE, load_catalog, pin_set_ids
from drug_rag.sources.dailymed import DailyMedClient
from drug_rag.sources.download import (
    SetIdMismatchError,
    UnpinnedLabelsError,
    download_labels,
)
from drug_rag.sources.manifest import Manifest
from drug_rag.sources.resolve import is_confident, suggest

log = structlog.get_logger(__name__)


class MissingApiKeyError(RuntimeError):
    """The command needs a key that isn't set."""


def _embedder(settings: Settings) -> CohereEmbedder:
    if settings.cohere_api_key is None:
        raise MissingApiKeyError(
            "set DRUG_RAG_COHERE_API_KEY in .env (or use `drug-rag ingest --dry-run`)"
        )
    client = cohere.AsyncClientV2(
        api_key=settings.cohere_api_key.get_secret_value(),
        timeout=settings.http_timeout_seconds,
        max_retries=0,  # CohereEmbedder retries rate limits itself
    )
    return CohereEmbedder(
        client, model=settings.embed_model, batch_size=settings.embed_batch_size
    )


def _store(settings: Settings, *, rebuild: bool = False) -> ChromaStore:
    return ChromaStore(
        settings.chroma_dir,
        collection_name=settings.collection_name,
        embed_model=settings.embed_model,
        rebuild=rebuild,
    )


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


class Ingest(BaseModel):
    """Embed the downloaded labels into the Chroma index, then check it's complete."""

    only: list[str] = Field(
        default_factory=list, description="Slugs to index; skips the full check."
    )
    dry_run: bool = Field(
        default=False, description="Parse and chunk only. No key, no cost."
    )
    rebuild: bool = Field(
        default=False, description="Delete the collection first (new embedding model)."
    )

    async def cli_cmd(self) -> None:
        settings = get_settings()
        catalog = load_catalog()
        manifest = Manifest.load(settings.manifest_path)
        only = frozenset(self.only)
        if self.dry_run:
            report = plan(catalog, manifest, settings, only=only)
            total = sum(report.planned.values())
            print(f"{len(report.planned)} labels, {total} chunks would be embedded.")
            return
        report = await ingest(
            catalog,
            manifest,
            settings,
            _embedder(settings),
            _store(settings, rebuild=self.rebuild),
            only=only,
        )
        print(
            f"Embedded {sum(report.embedded.values())} chunks from "
            f"{len(report.embedded)} labels; {len(report.skipped)} unchanged."
        )


class Search(BaseModel):
    """Show the label chunks closest to a question. Retrieval only, no answer."""

    question: CliPositionalArg[str]
    k: int = Field(default=5, ge=1, le=50)
    brand: str | None = Field(default=None, description="Only this drug, e.g. Eliquis.")

    async def cli_cmd(self) -> None:
        settings = get_settings()
        hits = await search(
            self.question,
            _embedder(settings),
            _store(settings),
            k=self.k,
            brand=self.brand,
        )
        for rank, hit in enumerate(hits, start=1):
            m = hit.metadata
            heading = hit.text.split("\n", 1)[0]
            print(f"{rank}. {heading}  (distance {hit.distance:.3f})")
            print(f"   {m.slug} set {m.set_id} v{m.version}, {m.effective_date}")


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
    ingest: CliSubCommand[Ingest]
    search: CliSubCommand[Search]

    def cli_cmd(self) -> None:
        CliApp.run_subcommand(self)


def main(argv: list[str] | None = None) -> None:
    configure_logging(logs_are_json=get_settings().logs_are_json)
    try:
        CliApp.run(DrugRag, cli_args=sys.argv[1:] if argv is None else argv)
    except (
        UnpinnedLabelsError,
        SetIdMismatchError,
        KeyError,
        MissingApiKeyError,
        MissingLabelsError,
        LabelFileChangedError,
        DuplicateChunkIdError,
        IncompleteIndexError,
        EmbeddingModelMismatchError,
    ) as exc:
        log.error("command_failed", error=str(exc))
        raise SystemExit(1) from exc
