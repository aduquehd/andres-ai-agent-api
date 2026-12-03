import json
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from pydantic_ai.models.function import AgentInfo, FunctionModel

from modules.agent.agent import agent
from modules.agent.models import AgentModelConfig
from modules.chats import routers
from modules.chats.routers import router as chats_router
from modules.users.models import User
from modules.utils.database import get_session
from modules.utils.rate_limit import RateLimiter


EXISTING_USER = User(id=1, username="user-1", browser_id="browser-1", country="CO", city="Bogota")


async def empty_history(_query: object) -> SimpleNamespace:
    return SimpleNamespace(all=list)


@pytest.fixture
def db(session_tracker) -> Iterator[SimpleNamespace]:
    """Route the endpoint's sessions through the tracker and stub its queries."""

    def new_session():
        session = session_tracker()
        # The history query is the one query the endpoint runs on a session itself.
        session.exec = empty_history
        return session

    async def create_user(_session, user: User) -> User:
        user.id = 2
        return user

    with (
        patch.object(routers, "async_session", new_session),
        patch.object(routers, "get_user_by_username", new_callable=AsyncMock) as get_user,
        patch.object(routers, "create_user", side_effect=create_user) as create,
        patch.object(
            routers,
            "get_agent_model_config",
            new_callable=AsyncMock,
            return_value=AgentModelConfig(model="test"),
        ),
        patch.object(routers, "add_agent_message", new_callable=AsyncMock) as add_agent_message,
        patch.object(routers, "add_message", new_callable=AsyncMock) as add_message,
    ):
        get_user.return_value = EXISTING_USER
        yield SimpleNamespace(
            get_user=get_user,
            create_user=create,
            add_agent_message=add_agent_message,
            add_message=add_message,
        )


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


async def send(client: AsyncClient, prompt: str) -> list[dict]:
    response = await client.post(
        "/api/chats/send",
        data={"prompt": prompt},
        headers={"Authorization": "User-Id user-1", "X-Browser-Id": "browser-1"},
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
    open_during_model_call = []

    async def answer(_messages, _info: AgentInfo) -> AsyncIterator[str]:
        open_during_model_call.append(session_tracker.open)
        yield "I'm "
        yield "Andres."

    with agent.override(model=FunctionModel(stream_function=answer)):
        lines = await send(client, "Who are you?")

    assert lines[0]["role"] == "user"
    assert lines[0]["content"] == "Who are you?"
    assert lines[-1]["role"] == "model"
    assert lines[-1]["content"] == "I'm Andres."

    assert open_during_model_call == [0]
    assert session_tracker.open == 0
    # User lookup, (new user insert), history read, and the writes after the stream.
    assert session_tracker.opened == (3 if user_exists else 4)
    assert db.create_user.called is not user_exists

    db.add_agent_message.assert_awaited_once()
    saved = [call.args[1] for call in db.add_message.await_args_list]
    assert [m.message for m in saved] == ["Who are you?", "I'm Andres."]
    assert {m.user_id for m in saved} == {1 if user_exists else 2}
