import functools
import logging

import httpx
import pytest

from modules.utils import geo


def _raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)


@pytest.mark.parametrize(
    ("handler", "logged"),
    [
        (lambda request: httpx.Response(429, request=request), "HTTP 429"),
        (_raise_connect_error, "ConnectError"),
        (lambda request: httpx.Response(200, text="not json", request=request), "JSONDecodeError"),
    ],
)
async def test_failed_lookup_is_logged_without_the_url(
    handler, logged: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(geo.httpx, "AsyncClient", client)

    with caplog.at_level(logging.WARNING, logger=geo.__name__):
        assert await geo._fetch_from_ipquery("8.8.8.8") == geo.EMPTY_GEO

    [message] = caplog.messages
    assert message == f"ipquery.io lookup failed: {logged}"
    assert "format=json" not in message
    assert "ipquery.io/" not in message
