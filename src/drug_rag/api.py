"""HTTP API: ``POST /ask`` answers from the labels, ``GET /labels`` lists them.

``/ask`` returns an answer (``kind: "answer"``) or, for a question that fits more
than one label or indication, a clarification (``kind: "clarification"``) whose
options say which ``drug`` or ``indication`` to send with the question next time.

``create_app`` takes its dependencies so tests can pass fakes; ``build_app`` wires the
real ones from settings. There is no authentication and every ``/ask`` costs Cohere
and Anthropic calls, so ``drug-rag serve`` listens on 127.0.0.1 unless told otherwise.
Question text never goes into a log or span; see ``drug_rag.tracing``.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID

import structlog
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from drug_rag import wiring
from drug_rag.answer.answer import Answer, AskResult
from drug_rag.index.drugs import UnknownDrugError
from drug_rag.index.search import Question
from drug_rag.plan.clarify import Clarification
from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog, load_catalog
from drug_rag.sources.manifest import Manifest

type AskFn = Callable[[Question], Awaitable[Answer | Clarification]]

log = structlog.get_logger(__name__)

MAX_QUESTION_CHARS = 2_000


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    drug: str | None = Field(
        default=None,
        description="Only search this drug's labels; a brand or generic, e.g. Eliquis.",
    )
    indication: str | None = Field(
        default=None,
        max_length=300,
        description="What the drug is for, as picked from a clarification's options.",
    )


class LabelOut(BaseModel):
    """One of the 50 labels, with the version that's downloaded, if any."""

    model_config = ConfigDict(frozen=True)

    slug: str
    brand: str
    generic: str
    rank: int
    set_id: UUID | None
    version: int | None
    effective_date: dt.date | None


def list_labels(catalog: Catalog, manifest: Manifest) -> list[LabelOut]:
    out = []
    for spec in catalog.labels:
        entry = manifest.entries.get(spec.slug)
        current = entry is not None and entry.set_id == spec.set_id
        out.append(
            LabelOut(
                slug=spec.slug,
                brand=spec.brand,
                generic=spec.generic,
                rank=spec.rank,
                set_id=spec.set_id,
                version=entry.version if entry is not None and current else None,
                effective_date=(
                    entry.effective_date if entry is not None and current else None
                ),
            )
        )
    return sorted(out, key=lambda label: label.rank)


def create_app(*, ask: AskFn | None, catalog: Catalog, manifest_path: Path) -> FastAPI:
    """The app. ``ask`` is None when a key is missing; ``/ask`` then answers 503."""
    app = FastAPI(
        title="drug-rag",
        summary="Answers from FDA prescribing labels for 50 drugs. Not medical advice.",
        version="0.2.0",
    )

    @app.get("/labels")
    async def labels() -> list[LabelOut]:
        return list_labels(catalog, Manifest.load(manifest_path))

    @app.post(
        "/ask",
        responses={
            422: {"description": "Unknown drug or invalid request."},
            503: {"description": "The server has no API keys for answering."},
        },
    )
    async def answer(request: AskRequest) -> AskResult:
        if ask is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "answering is off: the server has no Cohere or Anthropic key",
            )
        try:
            return await ask(
                Question(
                    text=request.question,
                    drug=request.drug,
                    indication=request.indication,
                )
            )
        except UnknownDrugError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)
            ) from exc

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True, "answers": ask is not None}

    return app


def build_app(settings: Settings) -> FastAPI:
    """The app with the real retriever and answerer, or with /ask off if a key is missing."""
    try:
        ask: AskFn | None = wiring.answerer(settings)
    except wiring.MissingApiKeyError as exc:
        log.warning("answers_off", reason=str(exc))
        ask = None
    return create_app(
        ask=ask, catalog=load_catalog(), manifest_path=settings.manifest_path
    )
