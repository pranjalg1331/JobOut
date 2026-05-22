"""Structured logging for the backend.

Every request gets a trace_id. The same id is used in every log line for
that request, so you can grep one terminal output and follow a single
analysis end-to-end.

Format is intentionally human-readable (not JSON) because we expect a
human to be watching the terminal in dev. We can switch to structlog +
JSON when we start running this somewhere non-local.
"""

from __future__ import annotations

import contextvars
import logging
import sys
import uuid

# Per-request trace id. Set by middleware on every inbound HTTP request.
trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "trace_id", default="-"
)


class TraceIdFormatter(logging.Formatter):
    """Prepends the current request's trace id to every log line."""

    def format(self, record: logging.LogRecord) -> str:
        record.trace_id = trace_id_var.get()
        return super().format(record)


def configure_logging(level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        TraceIdFormatter(
            fmt="%(asctime)s %(levelname)-5s [trace=%(trace_id)s] %(name)s — %(message)s",
            datefmt="%H:%M:%S",
        )
    )

    root = logging.getLogger()
    # Don't double-add if uvicorn already attached a default handler.
    root.handlers = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Quiet noisy libraries.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def new_trace_id() -> str:
    return uuid.uuid4().hex[:12]


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"jfc.{name}")
