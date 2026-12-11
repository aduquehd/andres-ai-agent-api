from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from httpx import Headers
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from config import settings
from modules.admin.auth import ADMIN_COOKIE_NAME, create_admin_token
from modules.admin.realtime import broadcaster
from modules.admin.routers import router as admin_router


ADMIN_ORIGIN = "https://admin.example.com"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "frontend_origins", f"http://localhost:3000, {ADMIN_ORIGIN}")
    app = FastAPI()
    app.include_router(admin_router)
    with TestClient(app) as client:
        yield client


def session_cookie() -> str:
    return f"{ADMIN_COOKIE_NAME}={create_admin_token(settings.admin_user)}"


def close_code(client: TestClient, headers: list[tuple[str, str]]) -> int:
    """The close code of a handshake the server refuses before accepting it."""
    with (
        pytest.raises(WebSocketDisconnect) as exc,
        client.websocket_connect("/api/admin/ws", headers=Headers(headers)),
    ):
        pass
    return exc.value.code


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param([("origin", ADMIN_ORIGIN)], id="listed"),
        pytest.param([], id="no-origin"),
    ],
)
def test_allowed_handshake_gets_hello(client: TestClient, headers: list[tuple[str, str]]):
    with client.websocket_connect(
        "/api/admin/ws", headers=Headers([*headers, ("cookie", session_cookie())])
    ) as ws:
        assert ws.receive_json() == {"type": "hello", "username": settings.admin_user}


@pytest.mark.parametrize(
    "origins",
    [
        pytest.param(["https://evil.example"], id="foreign"),
        pytest.param([ADMIN_ORIGIN + "/"], id="not-exact"),
        pytest.param(["null"], id="null"),
        pytest.param(["https://evil.example", ADMIN_ORIGIN], id="two-headers"),
        pytest.param([ADMIN_ORIGIN, ADMIN_ORIGIN], id="two-listed-headers"),
    ],
)
def test_untrusted_origin_is_refused_before_accepting(client: TestClient, origins: list[str]):
    headers = [("origin", origin) for origin in origins] + [("cookie", session_cookie())]
    assert close_code(client, headers) == 1008
    assert not broadcaster._subscribers


def test_listed_origin_without_session_is_refused(client: TestClient):
    assert close_code(client, [("origin", ADMIN_ORIGIN)]) == 4401
    assert not broadcaster._subscribers
