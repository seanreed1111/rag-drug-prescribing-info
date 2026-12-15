"""Logfire tracing for ingest, retrieval and answers.

Nothing leaves the machine unless ``DRUG_RAG_LOGFIRE_TOKEN`` is set in ``.env``.
Question text and model prompts can hold health details, so they stay out of spans
and logs unless ``DRUG_RAG_LOGS_PROMPTS=true``.
"""

from __future__ import annotations

from typing import Any

import logfire

from drug_rag.settings import Settings

_logs_prompts = False


def configure_tracing(settings: Settings) -> None:
    global _logs_prompts
    _logs_prompts = settings.logs_prompts
    token = settings.logfire_token
    logfire.configure(
        send_to_logfire="if-token-present",
        token=token.get_secret_value() if token is not None else None,
        service_name="drug-rag",
        console=False,
        inspect_arguments=False,
    )
    logfire.instrument_pydantic_ai(include_content=settings.logs_prompts)
    if settings.logs_prompts:
        # The answer call. Logfire's Anthropic spans always carry the prompt and the
        # reply, and logfire 6.2 has no switch to leave them out, so the call is only
        # instrumented when prompts may be logged. The `answer` span covers it otherwise.
        logfire.instrument_anthropic()
    logfire.instrument_httpx(capture_headers=False)


def logs_prompts() -> bool:
    return _logs_prompts


def question_attrs(text: str) -> dict[str, Any]:
    """Span attributes for a question: its length always, its text only when allowed."""
    attrs: dict[str, Any] = {"question_chars": len(text)}
    if _logs_prompts:
        attrs["question"] = text
    return attrs
