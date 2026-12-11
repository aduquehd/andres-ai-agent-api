from sqlalchemy.dialects.postgresql import insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from modules.users.models import User


async def get_user_by_username(session: AsyncSession, username: str) -> User | None:
    statement = select(User).where(User.username == username)
    result = await session.exec(statement)
    return result.first()


async def create_user_if_absent(session: AsyncSession, user: User) -> tuple[User, bool]:
    """Insert ``user``, or return the row that already has its username.

    The second value is True only when this call created the row. Two first
    requests of one new user can race here: ON CONFLICT lets exactly one of
    them insert, and the other reads that row instead of failing on the
    unique username.
    """
    statement = (
        insert(User)
        .values(**user.model_dump(exclude={"id"}))
        .on_conflict_do_nothing(index_elements=[User.username])
        .returning(User)
    )
    # A second attempt covers the row being deleted between the conflict and the read.
    for _ in range(2):
        created = (await session.exec(statement)).scalar_one_or_none()
        await session.commit()
        if created is not None:
            return created, True
        existing = await get_user_by_username(session, user.username)
        if existing is not None:
            return existing, False
    raise RuntimeError("the user was deleted while it was being created")


async def update_user_geo_data(
    session: AsyncSession, user: User, country: str | None, region: str | None, city: str | None
) -> User:
    user.country = country
    user.region = region
    user.city = city
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user
