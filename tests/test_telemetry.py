import asyncio
import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI, WebSocket
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from websockets.asyncio.client import connect

from modules.admin.auth import require_admin
from modules.admin.routers import router as admin_router
from modules.utils.database import get_session
from modules.utils.telemetry import StripQueryProcessor, strip_query_from_server_logs


SEARCH = "needle-xyz"


async def test_admin_search_text_is_not_exported(instrument):
    async def no_rows(_query: object) -> SimpleNamespace:
        return SimpleNamespace(all=list, one=lambda: 0)

    async def session():
        yield SimpleNamespace(exec=no_rows)

    app = FastAPI()
    app.include_router(admin_router)
    app.dependency_overrides[require_admin] = lambda: "admin"
    app.dependency_overrides[get_session] = session
    telemetry = instrument(app)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/admin/users", params={"q": SEARCH})
        assert response.status_code == 200, response.text
        # A value that fails validation is not recorded either, only where it was.
        invalid = await client.get("/api/admin/users", params={"limit": SEARCH})
        assert invalid.status_code == 422, invalid.text

    # Each request span keeps its path and route; its pending span (exported when
    # it starts) is checked with it.
    request_spans = [s for s in telemetry.spans() if s["attributes"].get("http.method") == "GET"]
    assert len(request_spans) == 4
    for span in request_spans:
        assert span["attributes"]["http.url"] == "http://test/api/admin/users"
        assert span["attributes"]["http.target"] == "/api/admin/users"
        assert span["attributes"]["http.route"] == "/api/admin/users"
    assert "GET /api/admin/users" in telemetry.console.getvalue()
    [errors] = [
        s["attributes"]["fastapi.arguments.errors"]
        for s in request_spans
        if "fastapi.arguments.errors" in s["attributes"]
    ]
    assert json.loads(errors) == [{"type": "int_parsing", "loc": ["query", "limit"]}]

    output = telemetry.output()
    assert SEARCH not in output
    assert "q=" not in output


def test_processor_strips_queries_from_url_and_http_attributes():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(StripQueryProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    provider.get_tracer(__name__).start_span(
        "GET",
        attributes={
            "url.full": "https://api.example.com/v1/items?q=needle",
            "url.path": "/v1/items",
            "url.query": "q=needle",
            "http.request.header.referer": ("https://app.example.com/admin?q=needle",),
            "http.route": "/v1/items",
            "note": "unrelated?text",
        },
    ).end()

    [span] = exporter.get_finished_spans()
    assert dict(span.attributes) == {
        "url.full": "https://api.example.com/v1/items",
        "url.path": "/v1/items",
        "url.query": "",
        "http.request.header.referer": ("https://app.example.com/admin",),
        "http.route": "/v1/items",
        "note": "unrelated?text",
    }


@pytest.fixture
def uvicorn_loggers() -> Iterator[None]:
    yield
    # Uvicorn bound its handlers to this test's captured stdout and stderr.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.filters.clear()


async def test_uvicorn_logs_request_paths_without_their_query(capsys, uvicorn_loggers):
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.close()

    def load_app() -> FastAPI:
        # What importing main does; uvicorn has configured its logging by then.
        strip_query_from_server_logs()
        return app

    # Uvicorn's default logging: access lines to stdout, the rest to stderr.
    server = uvicorn.Server(
        uvicorn.Config(load_app, factory=True, host="127.0.0.1", port=0, lifespan="off")
    )
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            response = await client.get("/health", params={"q": SEARCH})
        assert response.status_code == 200
        async with connect(f"ws://127.0.0.1:{port}/ws?q={SEARCH}") as websocket:
            await websocket.wait_closed()
    finally:
        server.should_exit = True
        await serving

    printed = capsys.readouterr()
    assert '"GET /health HTTP/1.1" 200' in printed.out
    assert '"WebSocket /ws" [accepted]' in printed.err
    assert SEARCH not in printed.out + printed.err
