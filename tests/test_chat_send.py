import json
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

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
            history_queries=history_queries,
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

    db.add_agent_message.assert_awaited_once()
    saved = [call.args[1] for call in db.add_message.await_args_list]
    assert [m.message for m in saved] == ["What are your hobbies?", reply]
    assert {m.user_id for m in saved} == {1 if user_exists else 2}


async def test_send_exports_neither_the_user_id_value_nor_the_prompt(
    db: SimpleNamespace,
    system_prompt: str,
    kb_search: AsyncMock,
    instrument,
    monkeypatch: pytest.MonkeyPatch,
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
    output = telemetry.output()
    assert user_id_value not in output
    assert "prompt-needle" not in output
