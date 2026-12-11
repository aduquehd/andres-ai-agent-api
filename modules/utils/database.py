from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from config import settings


# hide_parameters keeps row values (prompts, answers, User-Id values) out of
# database error messages, which end up in logs and Sentry.
engine = create_async_engine(
    settings.db_connection_string, echo=settings.debug, hide_parameters=True
)
async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session() -> AsyncSession:
    async with async_session() as session:
        yield session
