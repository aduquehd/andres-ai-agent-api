"""create_user_if_absent without a database.

tests/test_chat_store_postgres.py runs it against a real Postgres, concurrently.
"""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from modules.users import services
from modules.users.models import User
from modules.users.services import create_user_if_absent


class InsertSession:
    """Answers each INSERT with the next of ``returned``: the new row, or None on a conflict."""

    def __init__(self, *returned: User | None) -> None:
        self.returned = list(returned)
        self.statements: list[object] = []
        self.commits = 0

    async def exec(self, statement: object) -> "InsertSession":
        self.statements.append(statement)
        return self

    def scalar_one_or_none(self) -> User | None:
        return self.returned.pop(0)

    async def commit(self) -> None:
        self.commits += 1


def new_user() -> User:
    return User(username="user-1", browser_id="browser-2")


def stored_user() -> User:
    return User(id=7, username="user-1", browser_id="browser-1")


@pytest.fixture
def get_user():
    with patch.object(services, "get_user_by_username", new_callable=AsyncMock) as get_user:
        yield get_user


async def test_a_new_username_is_inserted_skipping_a_conflict_on_it(get_user: AsyncMock):
    created = stored_user()
    session = InsertSession(created)

    assert await create_user_if_absent(session, new_user()) == (created, True)

    [statement] = session.statements
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (username) DO NOTHING RETURNING" in sql
    assert session.commits == 1
    get_user.assert_not_awaited()


async def test_a_taken_username_returns_the_stored_row(get_user: AsyncMock):
    get_user.return_value = existing = stored_user()
    session = InsertSession(None)

    assert await create_user_if_absent(session, new_user()) == (existing, False)

    assert len(session.statements) == 1
    get_user.assert_awaited_once_with(session, "user-1")


async def test_a_row_deleted_after_the_conflict_is_inserted_again(get_user: AsyncMock):
    get_user.return_value = None
    created = stored_user()
    session = InsertSession(None, created)

    assert await create_user_if_absent(session, new_user()) == (created, True)

    assert len(session.statements) == 2
    assert session.commits == 2


async def test_gives_up_after_the_second_attempt(get_user: AsyncMock):
    get_user.return_value = None
    session = InsertSession(None, None)

    with pytest.raises(RuntimeError, match="deleted while it was being created"):
        await create_user_if_absent(session, new_user())

    assert len(session.statements) == 2
