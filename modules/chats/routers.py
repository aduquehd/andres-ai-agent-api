import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Annotated

import anyio
import logfire
from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import Response, StreamingResponse
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from modules.admin.realtime import publish_message_created, publish_user_created
from modules.agent.agent import agent
from modules.agent.services import build_model_settings, get_agent_model_config
from modules.chats.models import AgentMessage, Message, MessageDirectionEnum
from modules.chats.services import get_agent_messages, save_turn
from modules.chats.stream import iter_streamed_text
from modules.chats.utils.geo import backfill_user_and_messages_geo
from modules.users.models import User
from modules.users.services import create_user_if_absent, get_user_by_username
from modules.utils.agent import Deps, chat_messages_from_history, load_model_messages
from modules.utils.auth import get_user_id_from_auth_header
from modules.utils.database import async_session, get_session
from modules.utils.geo import get_geographic_data
from modules.utils.rate_limit import RateLimiter, get_client_ip_identifier
from modules.utils.request import (
    IP_ADDRESS_MAX,
    USER_AGENT_MAX,
    clip,
    get_browser_id,
    get_client_ip,
    get_user_agent,
)


logger = logging.getLogger(__name__)

router = APIRouter()

# How long saving a streamed turn may take, the wait for a pooled connection included.
SAVE_TURN_TIMEOUT_S = 10


def _error_type(exc: BaseException) -> str:
    """Name the error's class and its root cause's: why it failed, without any row values."""
    root = exc
    while isinstance(root.__cause__, Exception):  # not the CancelledError behind a timeout
        root = root.__cause__
    if root is exc:
        return type(exc).__name__
    return f"{type(exc).__name__} ({type(root).__name__})"


async def _save_answered_turn(
    user_db_id: int, agent_message: AgentMessage, outgoing: Message, incoming: Message
) -> bool:
    """Save a turn whose whole answer the client already has; False if it was not saved.

    The save is shielded from cancellation: a client that leaves now (the Stop
    button, a closed tab) makes Starlette cancel the response stream, which
    would lose an answered turn. It has a deadline instead. It is not retried,
    because a commit that timed out may still have landed and a second one
    could store the turn twice.

    A failure is logged at ERROR (Sentry, stderr and Logfire) with users.id
    (user_db_id) and the error's type only: never the prompt, the answer or
    the User-Id header value, and no traceback, whose frames hold them.
    """
    try:
        # Starlette cancels through an anyio scope, so the shield is anyio's. The
        # deadline is asyncio's: it cancels once, so SQLAlchemy can still close a
        # connection it interrupted, where anyio's would cancel that cleanup too.
        with anyio.CancelScope(shield=True):
            async with asyncio.timeout(SAVE_TURN_TIMEOUT_S):
                async with async_session() as session:
                    await save_turn(session, agent_message, outgoing, incoming)
    except Exception as exc:  # noqa: BLE001 - logged below, without the traceback on purpose
        error_type = _error_type(exc)
        logger.error("Chat turn answered but not saved (users.id %s): %s", user_db_id, error_type)
        logfire.error(
            "Chat turn answered but not saved (users.id {user_db_id}): {error_type}",
            user_db_id=user_db_id,
            error_type=error_type,
        )
        return False
    return True


async def _get_user_geo_data(
    user: User | None,
    client_ip: str,
    background_tasks: BackgroundTasks,
) -> dict[str, str | None]:
    """Resolve the geo data to attach to the current request's records.

    - Existing user with geo data: reuse it, skip the API entirely.
    - Existing user without geo data: do a (cached) lookup and schedule a
      background task to persist it onto the user + their old messages.
    - New user: do a (cached) lookup; the caller writes it onto the new
      User row inline, so no background task is needed.
    """
    if user and any([user.country, user.region, user.city]):
        return {
            "country": user.country,
            "region": user.region,
            "city": user.city,
        }

    geo_data = await get_geographic_data(client_ip)

    if user is not None and any(geo_data.values()):
        background_tasks.add_task(backfill_user_and_messages_geo, user.id, geo_data)

    return geo_data


@router.get(
    "/history",
    dependencies=[Depends(RateLimiter(times=100, seconds=60, identifier=get_client_ip_identifier))],
)
async def get_chat(
    user_id: Annotated[str, Depends(get_user_id_from_auth_header)],
    session: AsyncSession = Depends(get_session),
) -> Response:
    user = await get_user_by_username(session, user_id)

    if not user:
        return Response(b"", media_type="text/plain")

    query = (
        select(AgentMessage).where(AgentMessage.user_id == user.id).order_by(AgentMessage.id.asc())
    )
    result = await session.exec(query)
    messages = result.all()

    chat_messages = chat_messages_from_history([message.message_list for message in messages])
    lines = [json.dumps(chat_msg).encode("utf-8") for chat_msg in chat_messages]

    return Response(b"\n".join(lines), media_type="text/plain")


@router.post(
    "/send",
    dependencies=[Depends(RateLimiter(times=30, seconds=60, identifier=get_client_ip_identifier))],
)
async def post_chat(
    request: Request,
    background_tasks: BackgroundTasks,
    user_id: Annotated[str, Depends(get_user_id_from_auth_header)],
    prompt: Annotated[str, Form()],
) -> StreamingResponse:
    # No request-scoped session here. A turn streams from the model for tens of
    # seconds, and a session held across it keeps one of the engine's pooled
    # connections checked out the whole time, so a handful of concurrent chats
    # would exhaust the pool. Each block below opens a short session instead,
    # and nothing holds a connection during the geo lookup or the model call.
    async with async_session() as session:
        user = await get_user_by_username(session, user_id)
    now = datetime.now(UTC)
    start_time = time.time()

    # Clipped to the columns they are stored in, on the user and on both messages.
    client_ip = clip(get_client_ip(request), IP_ADDRESS_MAX)
    user_agent = clip(get_user_agent(request), USER_AGENT_MAX)
    browser_id = get_browser_id(request)

    geo_data = await _get_user_geo_data(user, client_ip, background_tasks)

    if not user:
        user = User(
            username=user_id,
            browser_id=browser_id,
            ip_address=client_ip,
            user_agent=user_agent,
            country=geo_data["country"],
            region=geo_data["region"],
            city=geo_data["city"],
        )
        async with async_session() as session:
            user, created = await create_user_if_absent(session, user)
        if created:
            publish_user_created(user)

    async def stream_messages():
        """Streams new line delimited JSON Messages to the client."""
        # stream the user prompt so that can be displayed straight away
        yield (
            json.dumps(
                {
                    "role": "user",
                    "timestamp": datetime.now(tz=UTC).isoformat(),
                    "content": prompt,
                }
            ).encode("utf-8")
            + b"\n"
        )

        # users.id: the User-Id header value stays out of logs and traces.
        logfire.info("Asking from user {user_id}", user_id=user.id)

        async with async_session() as session:
            # Oldest first: the model needs each tool call before its result.
            messages = await get_agent_messages(session, user.id)
            model_config = await get_agent_model_config(session)

        list_messages = load_model_messages([message.message_list for message in messages])

        # Stream via agent.iter() so text emitted before AND after tool calls is
        # forwarded to the client. agent.run_stream() only streams the first
        # model response, which silently truncates when Claude emits a
        # preamble + parallel tool calls.
        # The timestamp is captured once and reused for every chunk so the
        # frontend treats them as updates to the same message bubble rather
        # than separate messages.
        accumulated_text = ""
        stream_timestamp = datetime.now(tz=UTC).isoformat()

        async with agent.iter(
            prompt,
            message_history=list_messages,
            deps=Deps(session_factory=async_session),
            model=model_config.model,
            model_settings=build_model_settings(model_config),
        ) as agent_run:
            async for accumulated_text in iter_streamed_text(agent_run):
                yield (
                    json.dumps(
                        {
                            "role": "model",
                            "timestamp": stream_timestamp,
                            "content": accumulated_text,
                        }
                    ).encode("utf-8")
                    + b"\n"
                )

            new_message_json = agent_run.result.new_messages_json()
        agent_message = AgentMessage(
            user_id=user.id, message_list=new_message_json.decode("utf-8"), created_at=now
        )

        # Calculate response time
        end_time = time.time()
        response_time_ms = int((end_time - start_time) * 1000)
        end_datetime = datetime.now(UTC)

        # User message (outgoing)
        outgoing = Message(
            message=prompt,
            user_id=user.id,
            created_at=now,
            direction=MessageDirectionEnum.outgoing,
            ip_address=client_ip,
            user_agent=user_agent,
            response_time_ms=response_time_ms,
            country=geo_data["country"],
            region=geo_data["region"],
            city=geo_data["city"],
        )

        # Agent response (incoming)
        incoming = Message(
            message=accumulated_text,
            user_id=user.id,
            created_at=end_datetime,  # Use end time for agent response
            direction=MessageDirectionEnum.incoming,
            ip_address=client_ip,
            user_agent=user_agent,
            response_time_ms=response_time_ms,
            country=geo_data["country"],
            region=geo_data["region"],
            city=geo_data["city"],
        )

        # The client has the whole answer, so the stream ends normally either way.
        if await _save_answered_turn(user.id, agent_message, outgoing, incoming):
            # Only after the commit, so the admin feed never shows a turn that was rolled back.
            publish_message_created(outgoing)
            publish_message_created(incoming)

    return StreamingResponse(
        stream_messages(),
        media_type="text/plain",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # CloudFlare specific headers to disable buffering
            "CF-Cache-Status": "DYNAMIC",
            "CF-Cache-Level": "bypass",
        },
    )
