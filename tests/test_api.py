"""The HTTP API, with a fake answerer: no network, no keys."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from uuid import UUID

import httpx2
import pytest

from drug_rag.answer.answer import (
    FOOTER,
    Answer,
    Citation,
    CitedSentence,
    dailymed_url,
)
from drug_rag.api import MAX_QUESTION_CHARS, AskFn, create_app
from drug_rag.index.drugs import UnknownDrugError
from drug_rag.index.search import Question
from drug_rag.plan.clarify import Clarification, ClarifyOption
from drug_rag.sources.catalog import Catalog
from drug_rag.sources.manifest import Manifest, ManifestEntry

SET_ID = UUID("e9481622-7cc6-418a-acb6-c5450daae9b0")
OTHER_SET_ID = UUID("00000000-0000-0000-0000-000000000001")

CATALOG = Catalog.model_validate(
    {
        "label": [
            {
                "slug": "keytruda",
                "brand": "Keytruda",
                "generic": "pembrolizumab",
                "rank": 1,
            },
            {
                "slug": "eliquis",
                "brand": "Eliquis",
                "generic": "apixaban",
                "rank": 3,
                "set_id": str(SET_ID),
            },
            {
                "slug": "ozempic",
                "brand": "Ozempic",
                "generic": "semaglutide",
                "rank": 2,
                "set_id": str(OTHER_SET_ID),
            },
        ]
    }
)

CITATION = Citation(
    chunk_id=f"{SET_ID}:12:34066-1:1",
    slug="eliquis",
    brand="Eliquis",
    set_id=str(SET_ID),
    version=12,
    effective_date=dt.date(2026, 3, 1),
    loinc_code="34066-1",
    section_number=None,
    section="BOXED WARNING",
    quote="Premature discontinuation increases the risk of thrombotic events.",
    dailymed_url=dailymed_url(str(SET_ID)),
)
ANSWER = Answer(
    text=f"Eliquis has a boxed warning about stopping early.\n\n{FOOTER}",
    sentences=[
        CitedSentence(
            text="Eliquis has a boxed warning about stopping early.",
            citations=[CITATION],
        )
    ],
    citations=[CITATION],
    refused=False,
)


def _entry(slug: str, set_id: UUID, version: int) -> ManifestEntry:
    return ManifestEntry(
        slug=slug,
        brand=slug.title(),
        generic=slug,
        rank=1,
        set_id=set_id,
        version=version,
        effective_date=dt.date(2026, 3, 1),
        title=slug,
        sha256="0" * 64,
        path=f"spl/{slug}.xml",
        downloaded_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
    )


def _client(ask: AskFn | None, manifest_path: Path) -> httpx2.AsyncClient:
    app = create_app(ask=ask, catalog=CATALOG, manifest_path=manifest_path)
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    )


@pytest.fixture
def manifest_path(tmp_path: Path) -> Path:
    path = tmp_path / "manifest.json"
    Manifest(
        entries={
            "eliquis": _entry("eliquis", SET_ID, 12),
            # downloaded under a set ID that is no longer pinned: not current
            "ozempic": _entry("ozempic", SET_ID, 4),
        }
    ).save(path)
    return path


async def test_ask_returns_the_answer(manifest_path: Path) -> None:
    seen: list[Question] = []

    async def ask(question: Question) -> Answer:
        seen.append(question)
        return ANSWER

    async with _client(ask, manifest_path) as client:
        response = await client.post(
            "/ask", json={"question": "Boxed warning?", "drug": "Eliquis"}
        )
    assert response.status_code == 200
    assert Answer.model_validate(response.json()) == ANSWER
    assert seen == [Question(text="Boxed warning?", drug="Eliquis")]


async def test_ask_returns_a_clarification_and_takes_the_picked_option(
    manifest_path: Path,
) -> None:
    seen: list[Question] = []
    clarification = Clarification(
        question="Which use of Eliquis do you mean?",
        options=[
            ClarifyOption(
                label="Treatment of DVT", drug="Eliquis", indication="Treatment of DVT"
            )
        ],
    )

    async def ask(question: Question) -> Answer | Clarification:
        seen.append(question)
        return clarification if question.indication is None else ANSWER

    async with _client(ask, manifest_path) as client:
        first = await client.post("/ask", json={"question": "Eliquis dose?"})
        option = first.json()["options"][0]
        second = await client.post(
            "/ask",
            json={
                "question": "Eliquis dose?",
                "drug": option["drug"],
                "indication": option["indication"],
            },
        )
    assert first.json()["kind"] == "clarification"
    assert Clarification.model_validate(first.json()) == clarification
    assert second.json()["kind"] == "answer"
    assert seen[1] == Question(
        text="Eliquis dose?", drug="Eliquis", indication="Treatment of DVT"
    )


async def test_ask_unknown_drug_is_422(manifest_path: Path) -> None:
    async def ask(question: Question) -> Answer:
        raise UnknownDrugError(f"{question.drug} is not one of the indexed labels")

    async with _client(ask, manifest_path) as client:
        response = await client.post(
            "/ask", json={"question": "Dose?", "drug": "Tylenol"}
        )
    assert response.status_code == 422
    assert "Tylenol" in response.json()["detail"]


@pytest.mark.parametrize(
    "body",
    [
        {"question": ""},
        {"question": "x" * (MAX_QUESTION_CHARS + 1)},
        {"question": "Dose?", "extra": 1},
        {},
    ],
)
async def test_ask_rejects_bad_requests(
    manifest_path: Path, body: dict[str, object]
) -> None:
    async def ask(question: Question) -> Answer:
        raise AssertionError("should not be called")

    async with _client(ask, manifest_path) as client:
        response = await client.post("/ask", json=body)
    assert response.status_code == 422


async def test_ask_without_keys_is_503(manifest_path: Path) -> None:
    async with _client(None, manifest_path) as client:
        response = await client.post("/ask", json={"question": "Dose?"})
        health = await client.get("/health")
    assert response.status_code == 503
    assert health.json() == {"ok": True, "answers": False}


async def test_labels_by_rank_with_current_versions(manifest_path: Path) -> None:
    async with _client(None, manifest_path) as client:
        response = await client.get("/labels")
    assert response.status_code == 200
    labels = response.json()
    assert [label["slug"] for label in labels] == ["keytruda", "ozempic", "eliquis"]
    by_slug = {label["slug"]: label for label in labels}
    assert by_slug["eliquis"]["version"] == 12
    assert by_slug["eliquis"]["effective_date"] == "2026-03-01"
    assert by_slug["ozempic"]["version"] is None  # manifest has another set ID
    assert by_slug["keytruda"]["set_id"] is None
    assert by_slug["keytruda"]["version"] is None


async def test_labels_with_no_manifest(tmp_path: Path) -> None:
    async with _client(None, tmp_path / "missing.json") as client:
        response = await client.get("/labels")
    assert response.status_code == 200
    assert all(label["version"] is None for label in response.json())


def test_empty_keys_in_env_count_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from drug_rag.settings import Settings

    monkeypatch.setenv("DRUG_RAG_COHERE_API_KEY", "")
    monkeypatch.setenv("DRUG_RAG_ANTHROPIC_API_KEY", "")
    settings = Settings(_env_file=None)
    assert settings.cohere_api_key is None
    assert settings.anthropic_api_key is None
