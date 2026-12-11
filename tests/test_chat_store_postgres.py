"""The chat writes against a real Postgres.

Skipped unless TEST_DATABASE_URL names a database you can throw away, e.g.:

    docker run -d --rm --name chat-test-db --tmpfs /var/lib/postgresql/data \\
        -e POSTGRES_USER=test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=chat_test \\
        -p 127.0.0.1:55491:5432 postgres:17
    TEST_DATABASE_URL=postgresql+asyncpg://test:test@127.0.0.1:55491/chat_test uv run pytest

Each test creates the chat tables in a schema of its own and drops it afterwards.
"""

import asyncio
import logging
import os
import uuid
from collections.abc import AsyncIterator

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from modules.chats import routers
from modules.chats.models import AgentMessage, Message, MessageDirectionEnum
from modules.chats.services import save_turn
from modules.users.models import User
from modules.users.services import create_user_if_absent
from modules.utils.request import IP_ADDRESS_MAX, USER_AGENT_MAX, clip


DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not set")

TABLES = [User.__table__, AgentMessage.__table__, Message.__table__]


@pytest.fixture
async def session_factory() -> AsyncIterator[sessionmaker]:
    schema = f"chat_test_{uuid.uuid4().hex}"
    engine = create_async_engine(
        DATABASE_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.run_sync(lambda sync_conn: SQLModel.metadata.create_all(sync_conn, TABLES))
    try:
        yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def count(session: AsyncSession, model: type[SQLModel]) -> int:
    return (await session.exec(select(func.count()).select_from(model))).one()


def message(user_id: int, **fields) -> Message:
    return Message(message="Hi", direction=MessageDirectionEnum.outgoing, user_id=user_id, **fields)


@pytest.mark.parametrize("user_agent", ["é" * 501, "a" * 600])
async def test_clipped_header_values_fit_their_columns(session_factory, user_agent: str):
    async with session_factory() as session:
        user = User(username="user-1", browser_id="browser-1", user_agent=user_agent)
        session.add(user)
        with pytest.raises(DBAPIError, match="value too long"):
            await session.commit()

    client = {
        "ip_address": clip("1" * 60, IP_ADDRESS_MAX),
        "user_agent": clip(user_agent, USER_AGENT_MAX),
    }
    async with session_factory() as session:
        user = User(username="user-1", browser_id="browser-1", **client)
        session.add(user)
        await session.flush()
        session.add(message(user.id, **client))
        await session.commit()

    async with session_factory() as session:
        stored = (await session.exec(select(Message))).one()
        assert len(stored.user_agent) == 500
        assert len(stored.ip_address) == 45


async def test_concurrent_first_messages_create_one_user(session_factory):
    async def create() -> tuple[User, bool]:
        async with session_factory() as session:
            new_user = User(username="user-1", browser_id="browser-1", country="CO")
            return await create_user_if_absent(session, new_user)

    results = await asyncio.gather(*(create() for _ in range(20)))

    assert [created for _user, created in results].count(True) == 1
    assert {user.id for user, _created in results} == {results[0][0].id}
    assert all(isinstance(user, User) and user.country == "CO" for user, _created in results)
    async with session_factory() as session:
        assert await count(session, User) == 1


async def test_create_user_if_absent_returns_the_existing_row(session_factory):
    async with session_factory() as session:
        first, first_created = await create_user_if_absent(
            session, User(username="user-1", browser_id="browser-1")
        )
    async with session_factory() as session:
        again, again_created = await create_user_if_absent(
            session, User(username="user-1", browser_id="browser-2")
        )

    assert (first_created, again_created) == (True, False)
    assert again.id == first.id
    assert again.browser_id == "browser-1"
    assert first.created_at is not None


async def new_turn(session_factory, **incoming_fields) -> tuple[AgentMessage, Message, Message]:
    async with session_factory() as session:
        user, _created = await create_user_if_absent(
            session, User(username="user-1", browser_id="browser-1")
        )
    return (
        AgentMessage(user_id=user.id, message_list="[]"),
        message(user.id),
        Message(
            message="Hello.",
            direction=MessageDirectionEnum.incoming,
            user_id=user.id,
            **incoming_fields,
        ),
    )


async def test_save_turn_stores_the_three_rows_in_order(session_factory):
    agent_message, outgoing, incoming = await new_turn(session_factory)

    async with session_factory() as session:
        await save_turn(session, agent_message, outgoing, incoming)

    # The ids are loaded for the admin feed without another query.
    assert agent_message.id is not None
    assert outgoing.id < incoming.id
    async with session_factory() as session:
        assert await count(session, AgentMessage) == 1
        stored = (await session.exec(select(Message).order_by(Message.id))).all()
    assert [(m.id, m.direction) for m in stored] == [
        (outgoing.id, MessageDirectionEnum.outgoing),
        (incoming.id, MessageDirectionEnum.incoming),
    ]


async def test_save_turn_stores_nothing_when_an_insert_fails(session_factory):
    # The last of the three inserts fails: the user agent is too long for its column.
    agent_message, outgoing, incoming = await new_turn(session_factory, user_agent="a" * 501)

    async with session_factory() as session:
        with pytest.raises(DBAPIError, match="value too long"):
            await save_turn(session, agent_message, outgoing, incoming)

    async with session_factory() as session:
        assert await count(session, AgentMessage) == 0
        assert await count(session, Message) == 0


async def lock_messages(session: AsyncSession) -> None:
    """Hold a lock that makes inserts into messages wait until the session commits."""
    await session.exec(text("LOCK TABLE messages IN EXCLUSIVE MODE"))


async def test_an_answered_turn_is_saved_when_the_client_leaves_during_the_save(
    session_factory, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(routers, "async_session", session_factory)
    turn = await new_turn(session_factory)
    stream = anyio.CancelScope()
    results = []

    async def respond() -> None:
        with stream:
            results.append(await routers._save_answered_turn(1, *turn))

    async with session_factory() as blocker:
        await lock_messages(blocker)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(respond)
            await anyio.sleep(0.3)  # the save has inserted the agent message and waits
            stream.cancel()  # the client disconnects
            await anyio.sleep(0.1)
            await blocker.commit()

    assert results == [True]
    async with session_factory() as session:
        assert await count(session, AgentMessage) == 1
        assert await count(session, Message) == 2


async def test_a_save_that_runs_out_of_time_stores_nothing(
    session_factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(routers, "async_session", session_factory)
    monkeypatch.setattr(routers, "SAVE_TURN_TIMEOUT_S", 0.3)

    async with session_factory() as blocker:
        await lock_messages(blocker)
        with caplog.at_level(logging.WARNING):
            saved = await routers._save_answered_turn(1, *await new_turn(session_factory))
        await blocker.commit()

    assert saved is False
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("ERROR", "Chat turn answered but not saved (users.id 1): TimeoutError")
    ]
    async with session_factory() as session:
        assert await count(session, AgentMessage) == 0
        assert await count(session, Message) == 0
    # The pool is still usable after the cancelled save.
    assert await routers._save_answered_turn(1, *await new_turn(session_factory)) is True
