"""The admin login's rate limits.

Most tests need a real Redis, since the limits live in a Lua script. They run
when TEST_REDIS_URL points at a disposable Redis (its rl:v1:admin_login* keys
are deleted around each test), and are skipped otherwise.
"""

import asyncio
import logging
import os
import socket
from collections.abc import AsyncIterator

import pytest
import redis.asyncio as redis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from config import settings
from modules.admin import login_limit
from modules.admin.routers import router as admin_router


REDIS_URL = os.environ.get("TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(
    not REDIS_URL, reason="set TEST_REDIS_URL to a disposable Redis to run"
)

GLOBAL_KEY = "rl:v1:admin_login_fail_global:all"


@pytest.fixture(autouse=True)
def reset_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(login_limit, "_last_alert_ms", {})


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(admin_router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def rdb(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[redis.Redis]:
    assert REDIS_URL
    rdb = redis.from_url(REDIS_URL, decode_responses=True)

    async def clear() -> None:
        keys = [key async for key in rdb.scan_iter("rl:v1:admin_login*")]
        if keys:
            await rdb.delete(*keys)

    await clear()
    monkeypatch.setattr(login_limit, "get_redis", lambda: rdb)
    yield rdb
    await clear()
    await rdb.aclose()


async def login(client: AsyncClient, ip: str, *, right: bool = False) -> Response:
    password = settings.admin_password if right else settings.admin_password + "-wrong"
    return await client.post(
        "/api/admin/login",
        json={"username": settings.admin_user, "password": password},
        headers={"CF-Connecting-IP": ip},
    )


def assert_too_many(response: Response, window_seconds: int) -> None:
    assert response.status_code == 429, response.text
    assert response.json() == {"detail": "Too Many Requests"}
    assert 1 <= int(response.headers["retry-after"]) <= window_seconds


# ------------------------------------------------------------ no Redis needed


@pytest.mark.parametrize(
    ("ip", "bucket"),
    [
        ("192.0.2.1", "192.0.2.1"),
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::ffff", "2001:db8:1:2::/64"),
        ("::ffff:192.0.2.1", "192.0.2.1"),
        ("unknown", "unknown"),
        ("testclient", "unknown"),
    ],
)
def test_bucket_for(ip: str, bucket: str):
    assert login_limit.bucket_for(ip) == bucket


@pytest.mark.parametrize(
    ("retry_ms", "seconds"),
    [(0, 1), (1, 1), (1000, 1), (1001, 2), (899_500, 900), (5_000_000, 900)],
)
def test_retry_after_is_whole_seconds_within_the_window(retry_ms: int, seconds: int):
    assert login_limit.retry_after_seconds(retry_ms, 900_000) == seconds


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_redis_down_fails_closed(client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    rdb = redis.Redis(port=closed_port(), decode_responses=True)
    monkeypatch.setattr(login_limit, "get_redis", lambda: rdb)
    try:
        response = await login(client, "192.0.2.1", right=True)
    finally:
        await rdb.aclose()
    assert response.status_code == 503
    assert response.json() == {"detail": "Service Unavailable"}
    assert response.headers["retry-after"] == "30"
    assert "set-cookie" not in response.headers


async def test_redis_too_slow_fails_closed(client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    async def never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    server = await asyncio.start_server(never_answer, "127.0.0.1", 0)
    rdb = redis.Redis(port=server.sockets[0].getsockname()[1], decode_responses=True)
    monkeypatch.setattr(login_limit, "get_redis", lambda: rdb)
    try:
        response = await login(client, "192.0.2.1", right=True)
    finally:
        await rdb.aclose()
        server.close()
        await server.wait_closed()
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


async def test_redis_not_initialized_fails_closed(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(login_limit, "get_redis", lambda: None)
    response = await login(client, "192.0.2.1", right=True)
    assert response.status_code == 503


# ------------------------------------------------------------- with Redis


@needs_redis
async def test_per_ip_limit_counts_every_attempt(client: AsyncClient, rdb: redis.Redis):
    assert (await login(client, "192.0.2.1", right=True)).status_code == 200
    for _ in range(9):
        assert (await login(client, "192.0.2.1")).status_code == 401

    assert_too_many(await login(client, "192.0.2.1", right=True), 15 * 60)
    assert_too_many(await login(client, "192.0.2.1"), 15 * 60)
    # Refused attempts are not recorded.
    assert await rdb.zcard("rl:v1:admin_login:192.0.2.1") == 10
    # Another client has its own bucket.
    assert (await login(client, "192.0.2.2")).status_code == 401


@needs_redis
async def test_per_ip_limit_counts_ipv6_by_64(client: AsyncClient, rdb: redis.Redis):
    for i in range(1, 11):
        assert (await login(client, f"2001:db8:0:1::{i:x}")).status_code == 401
    assert_too_many(await login(client, "2001:db8:0:1:ffff::1"), 15 * 60)
    assert (await login(client, "2001:db8:0:2::1")).status_code == 401


@needs_redis
async def test_bucket_expires_after_its_window(client: AsyncClient, rdb: redis.Redis):
    await login(client, "192.0.2.1")
    for key, window_ms in [
        ("rl:v1:admin_login:192.0.2.1", 15 * 60 * 1000),
        (GLOBAL_KEY, 60 * 60 * 1000),
    ]:
        ttl = await rdb.pttl(key)
        assert window_ms + 55_000 < ttl <= window_ms + 60_000


@needs_redis
async def test_success_gives_back_its_reserved_failure(client: AsyncClient, rdb: redis.Redis):
    assert (await login(client, "192.0.2.1")).status_code == 401
    assert await rdb.zcard(GLOBAL_KEY) == 1

    response = await login(client, "192.0.2.1", right=True)
    assert response.status_code == 200
    assert "admin_session=" in response.headers["set-cookie"]
    assert await rdb.zcard(GLOBAL_KEY) == 1
    assert await rdb.zcard("rl:v1:admin_login:192.0.2.1") == 2


@needs_redis
async def test_global_failure_cap_blocks_every_login(
    client: AsyncClient, rdb: redis.Redis, caplog: pytest.LogCaptureFixture
):
    for i in range(50):
        assert (await login(client, f"198.51.100.{i}")).status_code == 401

    caplog.set_level(logging.ERROR, logger=login_limit.__name__)
    # Even the right password, from a client with no attempts of its own.
    assert_too_many(await login(client, "203.0.113.1", right=True), 60 * 60)
    assert_too_many(await login(client, "203.0.113.2"), 60 * 60)
    assert await rdb.zcard(GLOBAL_KEY) == 50
    # The ceiling is logged once, not once per refused login.
    assert [r.getMessage() for r in caplog.records] == [
        "rate limit ceiling reached: admin_login_fail_global"
    ]


@needs_redis
async def test_concurrent_logins_cannot_overshoot_the_global_cap(
    client: AsyncClient, rdb: redis.Redis
):
    responses = await asyncio.gather(*(login(client, f"198.51.100.{i}") for i in range(60)))
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [401] * 50 + [429] * 10
    assert await rdb.zcard(GLOBAL_KEY) == 50


@needs_redis
async def test_lost_script_is_loaded_again(client: AsyncClient, rdb: redis.Redis):
    await rdb.script_flush()
    assert (await login(client, "192.0.2.1")).status_code == 401
    assert await rdb.zcard("rl:v1:admin_login:192.0.2.1") == 1
