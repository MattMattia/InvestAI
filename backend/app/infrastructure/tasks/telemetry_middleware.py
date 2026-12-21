"""
Taskiq middleware propagating W3C trace context and X-Request-ID from producer to
consumer (L-06, T-1.2.8).

Active span and context tokens are stored per ``task_id`` in ``self._active`` (never in a
``ContextVar``) so concurrent task hooks on the same worker loop cannot cross-contaminate.
"""

from __future__ import annotations

import uuid
from typing import Any

from opentelemetry import context, propagate, trace
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from taskiq import TaskiqMessage, TaskiqMiddleware, TaskiqResult

from app.api.middleware.trace import get_current_request_id, request_id_ctx

_TRACEPARENT_LABEL = "otel_traceparent"
_TRACESTATE_LABEL = "otel_tracestate"
_REQUEST_ID_LABEL = "request_id"


class OtelTaskiqMiddleware(TaskiqMiddleware):
    """Create PRODUCER/CONSUMER spans around Taskiq messages and propagate trace labels."""

    def __init__(self) -> None:
        super().__init__()
        self._active: dict[str, tuple[Span, Any, Any]] = {}

    def pre_send(self, message: TaskiqMessage) -> TaskiqMessage:
        tracer = trace.get_tracer("investai.taskiq")
        req_id = get_current_request_id()
        with tracer.start_as_current_span(
            f"taskiq.send {message.task_name}",
            kind=SpanKind.PRODUCER,
        ) as span:
            span.set_attribute("messaging.system", "taskiq")
            span.set_attribute("messaging.destination.name", message.task_name)
            span.set_attribute("messaging.message.id", message.task_id)
            if req_id:
                span.set_attribute("investai.request_id", req_id)
            carrier: dict[str, str] = {}
            propagate.inject(carrier)
            if "traceparent" in carrier:
                message.labels[_TRACEPARENT_LABEL] = carrier["traceparent"]
            if "tracestate" in carrier:
                message.labels[_TRACESTATE_LABEL] = carrier["tracestate"]
            if req_id:
                message.labels[_REQUEST_ID_LABEL] = req_id
        return message

    def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        carrier: dict[str, str] = {}
        traceparent = message.labels.get(_TRACEPARENT_LABEL)
        tracestate = message.labels.get(_TRACESTATE_LABEL)
        if isinstance(traceparent, str) and traceparent:
            carrier["traceparent"] = traceparent
        if isinstance(tracestate, str) and tracestate:
            carrier["tracestate"] = tracestate

        parent_ctx = propagate.extract(carrier)
        raw_req_id = message.labels.get(_REQUEST_ID_LABEL)
        req_id = raw_req_id if isinstance(raw_req_id, str) and raw_req_id else str(uuid.uuid4())
        req_token = request_id_ctx.set(req_id)

        tracer = trace.get_tracer("investai.taskiq")
        span = tracer.start_span(
            f"taskiq.execute {message.task_name}",
            context=parent_ctx,
            kind=SpanKind.CONSUMER,
        )
        span.set_attribute("messaging.system", "taskiq")
        span.set_attribute("messaging.destination.name", message.task_name)
        span.set_attribute("messaging.message.id", message.task_id)
        span.set_attribute("investai.request_id", req_id)

        otel_token = context.attach(trace.set_span_in_context(span, parent_ctx))
        self._active[message.task_id] = (span, otel_token, req_token)
        return message

    def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        entry = self._active.get(message.task_id)
        if entry is None:
            return
        span = entry[0]
        exc_type = type(exception).__qualname__
        span.set_status(Status(StatusCode.ERROR, exc_type))
        # Record only the exception type so task arguments inside str(exception) never leak.
        span.add_event("exception", {"exception.type": exc_type})

    def post_execute(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
    ) -> None:
        entry = self._active.pop(message.task_id, None)
        if entry is None:
            return
        span, otel_token, req_token = entry
        try:
            span.end()
        finally:
            try:
                context.detach(otel_token)
            finally:
                request_id_ctx.reset(req_token)
