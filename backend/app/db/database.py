from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


class Base(DeclarativeBase):
    pass


def connect_args(url: str, ssl: str) -> dict:
    """Connection options without prepared statements, which poolers such as
    Supabase's reject. The two supported drivers name the options differently."""
    if make_url(url).get_driver_name() == "psycopg":
        return {"prepare_threshold": None, "sslmode": ssl}
    return {"statement_cache_size": 0, "ssl": ssl}


engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    connect_args=connect_args(settings.database_url, settings.database_ssl),
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
)


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session