from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select, update

from modules.chats.models import AgentMessage, Message


async def save_turn(
    session: AsyncSession, agent_message: AgentMessage, outgoing: Message, incoming: Message
) -> None:
    """Store a chat turn in one transaction: all three rows, or none.

    Each flush inserts one row, so the ids follow the order agent message,
    outgoing, incoming. The rows keep their ids after the commit because the
    session factory does not expire them.
    """
    for row in (agent_message, outgoing, incoming):
        session.add(row)
        await session.flush()
    await session.commit()


async def get_agent_messages(
    session: AsyncSession,
    user_id: int,
):
    query = (
        select(AgentMessage).where(AgentMessage.user_id == user_id).order_by(AgentMessage.id.asc())
    )
    result = await session.exec(query)
    return result.all()


async def update_messages_geo_data(
    session: AsyncSession, user_id: int, country: str | None, region: str | None, city: str | None
) -> int:
    """Update messages without geo data for a specific user."""
    stmt = (
        update(Message)
        .where(
            Message.user_id == user_id,
            Message.country.is_(None),
            Message.region.is_(None),
            Message.city.is_(None),
        )
        .values(country=country, region=region, city=city)
    )

    await session.exec(stmt)
    await session.commit()
