"""PostgreSQL engine, session factory, and shared declarative base."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from kyfab.core.config import Settings


class Base(DeclarativeBase):
    """Declarative base for module-owned SQLAlchemy models."""


@dataclass(slots=True)
class Database:
    """Database runtime owned by one application process."""

    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]

    async def ping(self) -> None:
        """Check that the database is reachable and can execute a trivial query."""

        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        """Release all checked-out and idle connections."""

        await self.engine.dispose()


def create_database(settings: Settings) -> Database:
    """Create a lazy PostgreSQL engine; no connection is made until first use."""

    engine = create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
    )
    return Database(
        engine=engine,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
    )
