"""structlog setup shared by every command."""

from __future__ import annotations

import logging
import sys

import logfire
import structlog


def configure_logging(
    *, logs_are_json: bool = False, level: int = logging.INFO
) -> None:
    """Send structured logs to stderr, as console lines or JSON."""
    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer()
        if logs_are_json
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            logfire.StructlogProcessor(),  # also sent to Logfire, only when a token is set
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )
