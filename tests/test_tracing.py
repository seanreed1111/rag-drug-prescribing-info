"""Spans for retrieval and answers, and keeping question text out of them by default."""

from __future__ import annotations

import pytest
from logfire.testing import CaptureLogfire

from drug_rag import tracing
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.index.search import Question, retrieve
from drug_rag.settings import Settings
from tests.test_index import _catalog, _store, _write_label

QUESTION = "I'm pregnant, what is the boxed warning?"


async def _spans(
    capfire: CaptureLogfire, settings: Settings, examplol_xml: bytes
) -> dict[str, dict[str, object]]:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)
    await retrieve(Question(text=QUESTION), embedder, store, k=2)
    spans = capfire.exporter.exported_spans_as_dict()
    return {s["name"]: s["attributes"] for s in spans}


async def test_question_text_stays_out_of_spans_by_default(
    capfire: CaptureLogfire, settings: Settings, examplol_xml: bytes
) -> None:
    spans = await _spans(capfire, settings, examplol_xml)
    assert {"ingest", "ingest {slug}", "retrieve"} <= spans.keys()
    retrieve_span = spans["retrieve"]
    assert retrieve_span["question_chars"] == len(QUESTION)
    assert "question" not in retrieve_span
    assert all(QUESTION not in str(attrs) for attrs in spans.values())


async def test_question_text_is_traced_when_allowed(
    capfire: CaptureLogfire,
    settings: Settings,
    examplol_xml: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tracing, "_logs_prompts", True)
    spans = await _spans(capfire, settings, examplol_xml)
    assert spans["retrieve"]["question"] == QUESTION


def test_prompt_logging_is_off_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DRUG_RAG_LOGS_PROMPTS", raising=False)
    assert Settings(_env_file=None).logs_prompts is False  # type: ignore[call-arg]
