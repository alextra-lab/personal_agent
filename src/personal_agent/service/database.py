"""Database connection management."""

import asyncio
from typing import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from personal_agent.config.settings import get_settings

settings = get_settings()

# Create async engine. FRE-2004: ``hide_parameters`` keeps the bound values out of every error text, so a
# failed write puts no entry text (the words of a person) in a traceback, a log record or a span.
engine = create_async_engine(
    settings.database_url,
    echo=settings.database_echo,
    pool_size=5,
    max_overflow=10,
    hide_parameters=True,
)

# Session factory
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# FRE-1905: upper bound for the /health database probe.
HEALTH_PROBE_TIMEOUT_SECONDS = 2.0


async def database_reachable() -> bool:
    """Report whether Postgres answers a trivial query within a short timeout.

    SQLAlchemy keeps no up/down state for a pool, so only a round trip can tell.
    The probe never raises and never waits longer than ``HEALTH_PROBE_TIMEOUT_SECONDS``.

    Returns:
        True when ``SELECT 1`` succeeds, False on any error or timeout.
    """

    async def _probe() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_probe(), timeout=HEALTH_PROBE_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - any failure, including a timeout, means "not reachable"
        return False
    return True


async def init_db() -> None:
    """Initialize database (create tables if needed)."""
    from personal_agent.service.models import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Dependency for getting database session.

    Usage (in FastAPI):
        @app.get("/endpoint")
        async def endpoint(db: AsyncSession = Depends(get_db_session)):
            ...
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
