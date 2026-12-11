"""Logfire/OpenTelemetry setup that keeps query strings out of traces and logs.

The admin list routes take a ``q=`` search text that can be personal data, so no
query string is exported: not in span attributes, span messages, the console or
the uvicorn access log. Paths and routes are kept.
"""

import logging
from collections.abc import Sequence
from typing import Any

import logfire
from fastapi import FastAPI, Request, WebSocket
from opentelemetry import context as context_api, trace
from opentelemetry.sdk.trace import SpanProcessor


def _without_query(value: str) -> str:
    return value.split("?", 1)[0]


def strip_query_attributes(span: trace.Span, *_args: Any) -> None:
    """Take the query string out of the span's ``url.*`` and ``http.*`` attributes.

    An attribute named ``*.query`` (``url.query``) is emptied; every other string
    (``http.url``, ``url.full``, ``http.target``, header values) is cut at its first
    ``?``, so the path stays. Also used as the ASGI ``server_request_hook``: the
    middleware sets the request attributes again right after the span starts.
    """
    if not span.is_recording():
        return
    for key, value in list((getattr(span, "attributes", None) or {}).items()):
        if not key.startswith(("http.", "url.")):
            continue
        if key.rsplit(".", 1)[-1] == "query":
            if value:
                span.set_attribute(key, "")
        elif isinstance(value, str):
            if "?" in value:
                span.set_attribute(key, _without_query(value))
        elif isinstance(value, Sequence) and any(isinstance(v, str) and "?" in v for v in value):
            span.set_attribute(key, [_without_query(v) if isinstance(v, str) else v for v in value])


class StripQueryProcessor(SpanProcessor):
    """Strips query strings from a span's attributes as it starts.

    Logfire runs the processors it is given before its own, so the pending span
    it exports (and prints) for each span as it starts copies the stripped
    attributes. Attributes set later go through ``strip_query_attributes`` as
    the ASGI ``server_request_hook``.
    """

    def on_start(self, span: Any, parent_context: context_api.Context | None = None) -> None:
        strip_query_attributes(span)


def _request_attributes(
    _request: Request | WebSocket, attributes: dict[str, Any]
) -> dict[str, Any] | None:
    """Record which parameters failed validation, never a parameter's value.

    By default Logfire records every endpoint argument on the request span: the
    ``q`` search text, the chat prompt, the ``User-Id`` value, the login payload.
    """
    errors = [
        {"type": e.get("type"), "loc": e.get("loc")}
        for e in attributes.get("errors") or ()
        if isinstance(e, dict)
    ]
    return {"errors": errors} if errors else None


def configure_telemetry(
    app: FastAPI, *, span_processors: Sequence[SpanProcessor] = (), **options: Any
) -> logfire.Logfire:
    """Configure Logfire and instrument ``app`` without exporting query strings.

    ``span_processors`` run after the query is stripped; ``options`` override
    ``logfire.configure``'s (tests pass ``local=True`` and their own console).
    """
    instance = logfire.configure(
        **{"send_to_logfire": "if-token-present", **options},
        additional_span_processors=[StripQueryProcessor(), *span_processors],
    )
    instance.instrument_fastapi(
        app,
        request_attributes_mapper=_request_attributes,
        server_request_hook=strip_query_attributes,
    )
    return instance


class StripQueryLogFilter(logging.Filter):
    """Cuts the query string off the request path in uvicorn's log records.

    The access line (``"GET /path?query HTTP/1.1" 200``) and the WebSocket
    accept/reject lines pass the path with its query as a ``%s`` argument.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(_is_path_with_query(a) for a in args):
            record.args = tuple(_without_query(a) if _is_path_with_query(a) else a for a in args)
        return True


def _is_path_with_query(value: object) -> bool:
    return isinstance(value, str) and value.startswith("/") and "?" in value


_LOG_FILTER = StripQueryLogFilter()


def strip_query_from_server_logs() -> None:
    """Install the filter on uvicorn's access and error loggers.

    Uvicorn configures its loggers before it imports the app and does not
    remove filters, so calling this at import time is enough.
    """
    for name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(name).addFilter(_LOG_FILTER)
