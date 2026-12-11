import json
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from modules.admin.auth import require_admin
from modules.admin.routers import router as admin_router
from modules.utils.database import get_session
from modules.utils.telemetry import StripQueryProcessor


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
