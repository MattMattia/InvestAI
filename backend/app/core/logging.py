"""
Structured JSON logging with OpenTelemetry trace correlation and DLP redaction
(L-06, T-1.2.8).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

from app.api.middleware.trace import get_current_request_id

# Redact both Authorization-style Bearer values and bare JWTs (WS auth carries bare JWTs).
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_JWT_RE = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")

_HANDLER_ATTR = "_investai_structured_handler"


def redact_sensitive(text: str) -> str:
    """Replace Bearer credentials and raw JWTs with ``[REDACTED]``."""
    redacted = _BEARER_RE.sub("Bearer [REDACTED]", text)
    return _JWT_RE.sub("[REDACTED]", redacted)


class TraceContextFilter(logging.Filter):
    """Attach correlation IDs and redact secrets before records reach handlers or caplog."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_current_request_id()
        span_ctx = trace.get_current_span().get_span_context()
        if span_ctx.is_valid:
            record.trace_id = f"{span_ctx.trace_id:032x}"
            record.span_id = f"{span_ctx.span_id:016x}"
        else:
            record.trace_id = ""
            record.span_id = ""

        # Redact rendered message in place so pytest caplog and JSON output both stay clean.
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        safe = redact_sensitive(rendered)
        if safe != rendered:
            record.msg = safe
            record.args = ()
        return True


class StructuredJsonFormatter(logging.Formatter):
    """Format log records as single-line JSON with trace/request correlation."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive(record.getMessage()),
            "service": self.service_name,
            "request_id": getattr(record, "request_id", ""),
            "trace_id": getattr(record, "trace_id", ""),
            "span_id": getattr(record, "span_id", ""),
        }
        if record.exc_info:
            payload["exception"] = redact_sensitive(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(service_name: str, level: int = logging.INFO) -> None:
    """
    Idempotently configure structured JSON logging on the root logger.

    Never clears existing root handlers so pytest's ``LogCaptureHandler`` remains intact.
    """
    root = logging.getLogger()
    root.setLevel(level)

    if not any(isinstance(flt, TraceContextFilter) for flt in root.filters):
        root.addFilter(TraceContextFilter())

    # Handler filters only protect their own output, so a plain stderr handler installed
    # earlier (the Taskiq CLI calls basicConfig) is taken over instead of duplicated.
    handlers = [
        handler
        for handler in root.handlers
        if getattr(handler, _HANDLER_ATTR, False) or type(handler) is logging.StreamHandler
    ]
    if not handlers:
        handlers = [logging.StreamHandler()]
        root.addHandler(handlers[0])

    for handler in handlers:
        handler.setFormatter(StructuredJsonFormatter(service_name))
        if not any(isinstance(flt, TraceContextFilter) for flt in handler.filters):
            handler.addFilter(TraceContextFilter())
        setattr(handler, _HANDLER_ATTR, True)
