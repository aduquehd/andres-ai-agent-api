import logging
from collections.abc import Iterator
from typing import Annotated

import httpx
import pytest
import sentry_sdk
from fastapi import FastAPI, Form, Header, Request
from httpx import ASGITransport, AsyncClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from config import settings
from modules.utils.sentry import init_sentry


SEARCH = "search-needle"
CLIENT_IP = "203.0.113.77"
BROWSER_ID = "browser-needle"
USER_ID = "user-id-needle"
PROMPT = "prompt-needle"
OUTGOING_QUERY = "outgoing-needle"


class CapturingTransport(Transport):
    def __init__(self, options: dict | None = None) -> None:
        super().__init__(options)
        self.envelopes: list[Envelope] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)


@pytest.fixture
def sentry(monkeypatch: pytest.MonkeyPatch) -> Iterator[CapturingTransport]:
    monkeypatch.setattr(settings, "sentry_dsn", "https://key@o0.ingest.sentry.io/0")
    transport = CapturingTransport()
    init_sentry(transport=transport)
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.init()


async def test_events_carry_no_request_data_or_client_identity(sentry: CapturingTransport):
    app = FastAPI()

    @app.post("/boom")
    async def boom(
        request: Request,
        prompt: Annotated[str, Form()],
        x_browser_id: Annotated[str, Header()],
        q: str | None = None,
    ) -> None:
        user_id = request.headers["Authorization"].removeprefix("User-Id ")
        # An outgoing request and a warning, as the geolocation lookup makes.
        mock = httpx.MockTransport(lambda request: httpx.Response(429, request=request))
        async with httpx.AsyncClient(transport=mock) as client:
            await client.get("https://api.example.com/lookup", params={"k": OUTGOING_QUERY})
        logging.getLogger("modules.utils.geo").warning("lookup failed for %s", user_id)
        raise RuntimeError(f"failed with {len(prompt)} characters")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/boom",
            params={"q": SEARCH},
            data={"prompt": PROMPT},
            headers={
                "Authorization": f"User-Id {USER_ID}",
                "CF-Connecting-IP": CLIENT_IP,
                "X-Browser-Id": BROWSER_ID,
            },
        )
    assert response.status_code == 500
    sentry_sdk.flush()

    items = [item for envelope in sentry.envelopes for item in envelope.items]
    events = [item.payload.json for item in items if item.type == "event"]
    transactions = [item.payload.json for item in items if item.type == "transaction"]
    assert [e["exception"]["values"][-1]["type"] for e in events] == ["RuntimeError"]
    [transaction] = transactions
    assert transaction["transaction"].endswith(".boom")
    [span] = [s for s in transaction["spans"] if s["op"] == "http.client"]
    assert span["data"]["url"] == "https://api.example.com/lookup"

    sent = b"".join(envelope.serialize() for envelope in sentry.envelopes).decode()
    for value in (SEARCH, CLIENT_IP, BROWSER_ID, USER_ID, PROMPT, OUTGOING_QUERY):
        assert value not in sent
