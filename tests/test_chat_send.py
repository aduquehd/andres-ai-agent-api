import json
import logging
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Self
from unittest.mock import ANY, AsyncMock, patch

import anyio
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from sqlmodel import SQLModel

from modules.agent.agent import agent
from modules.agent.models import AgentModelConfig
from modules.chats import routers
from modules.chats.models import AgentMessage, Message, MessageDirectionEnum
from modules.chats.routers import router as chats_router
from modules.users.models import User
from modules.utils.database import get_session
from modules.utils.rate_limit import RateLimiter


EXISTING_USER = User(id=1, username="user-1", browser_id="browser-1", country="CO", city="Bogota")


async def empty_history(_query: object) -> SimpleNamespace:
    return SimpleNamespace(all=list)


@pytest.fixture
def db(session_tracker) -> Iterator[SimpleNamespace]:
    """Route the endpoint's sessions through the tracker and stub its queries.

    The agent's sessions come from the same factory, which post_chat hands to it.
    """
    history_queries = []

    async def history(query: object) -> SimpleNamespace:
        history_queries.append(str(query))
        return SimpleNamespace(all=list)

    def new_session():
        session = session_tracker()
        # The history read is the one query that runs on a session directly.
        session.exec = history
        return session

    async def create_user_if_absent(_session, user: User) -> tuple[User, bool]:
        user.id = 2
        return user, True

    async def save_turn(_session, *rows: SQLModel) -> None:
        # The database gives the agent message, outgoing and incoming rows these ids.
        for row_id, row in enumerate(rows, start=10):
            row.id = row_id

    with (
        patch.object(routers, "async_session", new_session),
        patch.object(routers, "get_user_by_username", new_callable=AsyncMock) as get_user,
        patch.object(
            routers,
            "create_user_if_absent",
            new_callable=AsyncMock,
            side_effect=create_user_if_absent,
        ) as create,
        patch.object(
            routers,
            "get_agent_model_config",
            new_callable=AsyncMock,
            return_value=AgentModelConfig(model="test"),
        ),
        patch.object(
            routers, "save_turn", new_callable=AsyncMock, side_effect=save_turn
        ) as saved_turn,
    ):
        get_user.return_value = EXISTING_USER
        yield SimpleNamespace(
            history_queries=history_queries,
            get_user=get_user,
            create_user=create,
            save_turn=saved_turn,
        )


def saved_messages(db: SimpleNamespace) -> list[Message]:
    """The outgoing and incoming messages the endpoint passed to save_turn."""
    _session, _agent_message, outgoing, incoming = db.save_turn.await_args.args
    return [outgoing, incoming]


@pytest.fixture
async def client(session_tracker, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    async def allow(_self, request: Request) -> None:
        return None

    monkeypatch.setattr(RateLimiter, "__call__", allow)

    # If the endpoint took a request-scoped session again, that session would
    # stay open for the whole stream; tracking it makes the test catch that.
    async def tracked_get_session():
        async with session_tracker() as session:
            session.exec = empty_history
            yield session

    app = FastAPI()
    app.include_router(chats_router, prefix="/api/chats")
    app.dependency_overrides[get_session] = tracked_get_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def send(client: AsyncClient, prompt: str, **headers: str | bytes) -> list[dict]:
    response = await client.post(
        "/api/chats/send",
        data={"prompt": prompt},
        headers={"Authorization": "User-Id user-1", "X-Browser-Id": "browser-1", **headers},
    )
    assert response.status_code == 200, response.text
    return [json.loads(line) for line in response.text.splitlines() if line]


@pytest.mark.parametrize("user_exists", [True, False])
async def test_send_holds_no_session_while_the_model_streams(
    client: AsyncClient,
    db: SimpleNamespace,
    session_tracker,
    system_prompt: str,
    kb_search: AsyncMock,
    user_exists: bool,
):
    if not user_exists:
        db.get_user.return_value = None
    open_during_model_calls = []

    async def answer(messages, _info: AgentInfo) -> AsyncIterator[str | dict]:
        open_during_model_calls.append(session_tracker.open)
        if any(
            isinstance(part, ToolReturnPart)
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        ):
            yield "I play guitar."
            return
        yield "Let me look that up."
        yield {
            0: DeltaToolCall(
                name="search_knowledge_base",
                json_args=json.dumps({"category": "hobbies", "search_query": "music"}),
                tool_call_id="call_1",
            )
        }

    with agent.override(model=FunctionModel(stream_function=answer)):
        lines = await send(client, "What are your hobbies?")

    reply = "Let me look that up.\n\nI play guitar."
    assert lines[0]["role"] == "user"
    assert lines[0]["content"] == "What are your hobbies?"
    assert lines[-1]["role"] == "model"
    assert lines[-1]["content"] == reply

    # Neither model request, before or after the tool call, ran with a session open.
    assert open_during_model_calls == [0, 0]
    assert session_tracker.open == 0
    # User lookup, (new user insert), history read, system prompt, knowledge-base
    # search, and the writes after the stream: each in its own session.
    assert session_tracker.opened == (5 if user_exists else 6)
    assert db.create_user.called is not user_exists
    kb_session, _category, _embedding = kb_search.await_args.args
    assert kb_session.tracker is session_tracker

    # History is replayed oldest first, so each tool call comes before its result.
    assert len(db.history_queries) == 1
    assert "ORDER BY agent_messages.id" in db.history_queries[0]

    db.save_turn.assert_awaited_once()
    agent_message = db.save_turn.await_args.args[1]
    saved = saved_messages(db)
    assert [m.message for m in saved] == ["What are your hobbies?", reply]
    assert {m.user_id for m in [agent_message, *saved]} == {1 if user_exists else 2}


@pytest.mark.parametrize(
    ("headers", "stored_ip"),
    [
        # Forwarding headers a client can set itself are not believed.
        ({"X-Forwarded-For": "203.0.113.8", "X-Real-IP": "203.0.113.9"}, "127.0.0.1"),
        # CF-Connecting-IP is the address Caddy sets in front of the app.
        ({"CF-Connecting-IP": "192.0.2.10", "X-Forwarded-For": "203.0.113.8"}, "192.0.2.10"),
    ],
)
async def test_send_stores_the_client_ip_caddy_derived(
    client: AsyncClient,
    db: SimpleNamespace,
    system_prompt: str,
    headers: dict[str, str],
    stored_ip: str,
):
    async def answer(_messages, _info: AgentInfo) -> AsyncIterator[str]:
        yield "Hello."

    with agent.override(model=FunctionModel(stream_function=answer)):
        response = await client.post(
            "/api/chats/send",
            data={"prompt": "Hi"},
            headers={"Authorization": "User-Id user-1", "X-Browser-Id": "browser-1", **headers},
        )
    assert response.status_code == 200, response.text

    db.save_turn.assert_awaited_once()
    assert [m.ip_address for m in saved_messages(db)] == [stored_ip, stored_ip]


async def say_hello(_messages, _info: AgentInfo) -> AsyncIterator[str]:
    yield "Hello."


@pytest.mark.parametrize(
    "user_agent",
    # Starlette decodes header bytes as Latin-1, so b"\xe9" arrives as one "é".
    [b"a" * 600, b"\xe9" * 501],
)
async def test_send_clips_the_user_agent_and_ip_to_their_columns(
    client: AsyncClient,
    db: SimpleNamespace,
    system_prompt: str,
    kb_search: AsyncMock,
    user_agent: bytes,
):
    db.get_user.return_value = None
    # Which headers the client IP may come from is get_client_ip's concern, so
    # the over-long address is fed to the endpoint directly.
    with (
        patch.object(routers, "get_client_ip", return_value="1" * 60),
        agent.override(model=FunctionModel(stream_function=say_hello)),
    ):
        await send(client, "Hi", **{"User-Agent": user_agent})

    expected_user_agent = user_agent.decode("latin-1")[:500]
    user = db.create_user.call_args.args[1]
    for row in [user, *saved_messages(db)]:
        assert row.user_agent == expected_user_agent
        assert row.ip_address == "1" * 45


@pytest.mark.parametrize("created", [True, False])
async def test_send_publishes_user_created_only_for_the_request_that_created_the_user(
    client: AsyncClient,
    db: SimpleNamespace,
    system_prompt: str,
    kb_search: AsyncMock,
    created: bool,
):
    # created=False: a concurrent first message of the same user inserted the row first.
    db.get_user.return_value = None
    user = User(id=7, username="user-1", browser_id="browser-1")
    db.create_user.side_effect = None
    db.create_user.return_value = (user, created)

    with (
        patch.object(routers, "publish_user_created") as publish_user_created,
        agent.override(model=FunctionModel(stream_function=say_hello)),
    ):
        lines = await send(client, "Hi")

    assert lines[-1]["content"] == "Hello."
    assert publish_user_created.call_count == (1 if created else 0)
    assert {m.user_id for m in saved_messages(db)} == {7}


async def test_send_publishes_the_messages_after_the_turn_is_saved(
    client: AsyncClient, db: SimpleNamespace, system_prompt: str, kb_search: AsyncMock
):
    events = []
    save = db.save_turn.side_effect

    async def record_save(*args) -> None:
        await save(*args)
        events.append("saved")

    db.save_turn.side_effect = record_save

    def record_publish(message: Message) -> None:
        events.append((message.direction, message.id, message.message))

    with (
        patch.object(routers, "publish_message_created", side_effect=record_publish),
        agent.override(model=FunctionModel(stream_function=say_hello)),
    ):
        await send(client, "Hi")

    assert events == [
        "saved",
        (MessageDirectionEnum.outgoing, 11, "Hi"),
        (MessageDirectionEnum.incoming, 12, "Hello."),
    ]


class StringDataRightTruncationError(Exception):
    """Stands in for the driver error that a database error wraps."""


async def test_send_ends_the_stream_cleanly_and_logs_a_turn_that_was_not_saved(
    client: AsyncClient,
    db: SimpleNamespace,
    system_prompt: str,
    kb_search: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    capfire,
):
    # No word Logfire's scrubber looks for (secret, password, session, ...): a
    # scrubbed attribute would hide a leak from the checks at the end.
    prompt = "What is my favourite question?"
    user_id_header = "6f1d2c3b-4a5e-4f60-8a7b-9c0d1e2f3a4b"
    db.get_user.return_value = User(id=4242, username=user_id_header, browser_id="browser-1")

    async def fail(*_args) -> None:
        try:
            raise StringDataRightTruncationError(f"row ({prompt}, {user_id_header})")
        except StringDataRightTruncationError as cause:
            raise RuntimeError(f"INSERT failed for {prompt}") from cause

    db.save_turn.side_effect = fail

    with (
        patch.object(routers, "publish_message_created") as publish_message_created,
        agent.override(model=FunctionModel(stream_function=say_hello)),
        caplog.at_level(logging.ERROR),
    ):
        lines = await send(client, prompt, Authorization=f"User-Id {user_id_header}")

    # The client already had the whole answer: the stream ends as usual.
    assert lines[-1] == {"role": "model", "timestamp": ANY, "content": "Hello."}
    publish_message_created.assert_not_called()

    expected = (
        "Chat turn answered but not saved (users.id 4242): "
        "RuntimeError (StringDataRightTruncationError)"
    )
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage() == expected
    assert record.exc_info is None  # a traceback's frames would carry the prompt

    [log] = [
        span
        for span in capfire.exporter.exported_spans_as_dict()
        if "error_type" in span["attributes"]
    ]
    assert log["attributes"]["logfire.msg"] == expected
    assert log["attributes"]["user_db_id"] == 4242
    assert "logfire.scrubbed" not in log["attributes"]
    assert prompt not in json.dumps(log)
    assert user_id_header not in json.dumps(log)


def turn_rows() -> tuple[AgentMessage, Message, Message]:
    return (
        AgentMessage(user_id=1, message_list="[]"),
        Message(message="Hi", direction=MessageDirectionEnum.outgoing, user_id=1),
        Message(message="Hello.", direction=MessageDirectionEnum.incoming, user_id=1),
    )


async def test_the_save_finishes_when_the_client_leaves_during_it(db: SimpleNamespace):
    finished = []

    async def slow_save(*_args) -> None:
        await anyio.sleep(0.01)  # without the shield, the cancellation lands here
        finished.append(True)

    db.save_turn.side_effect = slow_save

    saved = None
    with anyio.CancelScope() as stream:
        # What Starlette does to the response stream when the client disconnects.
        stream.cancel()
        saved = await routers._save_answered_turn(1, *turn_rows())

    assert saved is True
    assert finished == [True]


async def test_a_save_that_runs_out_of_time_is_logged(
    db: SimpleNamespace, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(routers, "SAVE_TURN_TIMEOUT_S", 0.01)

    async def stuck_save(*_args) -> None:
        await anyio.sleep(10)

    db.save_turn.side_effect = stuck_save

    with caplog.at_level(logging.ERROR):
        saved = await routers._save_answered_turn(1, *turn_rows())

    assert saved is False
    assert [r.getMessage() for r in caplog.records] == [
        "Chat turn answered but not saved (users.id 1): TimeoutError"
    ]


async def test_a_save_that_runs_out_of_time_still_closes_its_session(
    db: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    # The deadline cancels the save once. Closing the session it interrupted,
    # which hands the connection back to the pool, must still get to run;
    # tests/test_chat_store_postgres.py checks the same against a real database.
    monkeypatch.setattr(routers, "SAVE_TURN_TIMEOUT_S", 0.01)
    closed = []

    class ClosingSession:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            await anyio.sleep(0.01)  # stands in for SQLAlchemy resetting the connection
            closed.append(True)

    async def stuck_save(*_args) -> None:
        await anyio.sleep(10)

    db.save_turn.side_effect = stuck_save
    monkeypatch.setattr(routers, "async_session", ClosingSession)

    saved = await routers._save_answered_turn(1, *turn_rows())

    assert saved is False
    assert closed == [True]


# save_fails: the error the save raises quotes the prompt and the User-Id value,
# and the "not saved" log line must still carry neither.
@pytest.mark.parametrize("save_fails", [False, True])
async def test_send_exports_neither_the_user_id_value_nor_the_prompt(
    db: SimpleNamespace,
    system_prompt: str,
    kb_search: AsyncMock,
    instrument,
    monkeypatch: pytest.MonkeyPatch,
    save_fails: bool,
):
    async def allow(_self, request: Request) -> None:
        return None

    monkeypatch.setattr(RateLimiter, "__call__", allow)
    app = FastAPI()
    app.include_router(chats_router, prefix="/api/chats")
    telemetry = instrument(app)
    monkeypatch.setattr(routers, "logfire", telemetry.logfire)

    user_id_value = "5f0c6a1e-user-id-value"
    prompt = "a prompt-needle about hobbies"

    async def answer(_messages, _info: AgentInfo) -> AsyncIterator[str]:
        yield "I play guitar."

    async def fail(*_args) -> None:
        try:
            raise StringDataRightTruncationError(f"row ({prompt}, {user_id_value})")
        except StringDataRightTruncationError as cause:
            raise RuntimeError(f"INSERT failed for {prompt} from {user_id_value}") from cause

    if save_fails:
        db.save_turn.side_effect = fail

    with agent.override(model=FunctionModel(stream_function=answer)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/chats/send",
                data={"prompt": prompt},
                headers={"Authorization": f"User-Id {user_id_value}", "X-Browser-Id": "b-1"},
            )
    assert response.status_code == 200, response.text

    # The Asking line names the user by users.id.
    assert "Asking from user 1" in telemetry.console.getvalue()
    if save_fails:
        assert (
            "Chat turn answered but not saved (users.id 1): "
            "RuntimeError (StringDataRightTruncationError)"
        ) in telemetry.console.getvalue()
    output = telemetry.output()
    assert user_id_value not in output
    assert "prompt-needle" not in output
