"""The chat writes against a real Postgres.

Skipped unless TEST_DATABASE_URL names a database you can throw away, e.g.:

    docker run -d --rm --name chat-test-db --tmpfs /var/lib/postgresql/data \\
        -e POSTGRES_USER=test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=chat_test \\
        -p 127.0.0.1:55491:5432 postgres:17
    TEST_DATABASE_URL=postgresql+asyncpg://test:test@127.0.0.1:55491/chat_test uv run pytest

Each test creates the chat tables in a schema of its own and drops it afterwards.
"""

import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from modules.chats.models import AgentMessage, Message, MessageDirectionEnum
from modules.users.models import User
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
