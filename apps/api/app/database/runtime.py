"""Database engine, session factory, and connection lifecycle."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from apps.api.app.config import Settings
from apps.api.app.database.resilience import (
    DatabaseResilience,
    connection_creator,
    discard_broken_connections,
)
from apps.api.app.errors import DatabaseUnavailableError


@dataclass(slots=True)
class DatabaseRuntime:
    """Optional process-owned database resources."""

    engine: AsyncEngine | None
    session_factory: async_sessionmaker[AsyncSession] | None

    @classmethod
    def unconfigured(cls) -> "DatabaseRuntime":
        """Create a runtime that supports liveness but no database operations."""
        return cls(engine=None, session_factory=None)

    @property
    def configured(self) -> bool:
        """Return whether database resources were configured."""
        return self.engine is not None and self.session_factory is not None

    def require_engine(self) -> AsyncEngine:
        """Return the engine or fail with a safe application error."""
        if self.engine is None:
            raise DatabaseUnavailableError
        return self.engine

    def require_session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Return the session factory or fail with a safe application error."""
        if self.session_factory is None:
            raise DatabaseUnavailableError
        return self.session_factory

    async def dispose(self) -> None:
        """Close the process-owned connection pool if one exists."""
        if self.engine is not None:
            await self.engine.dispose()


def create_database_runtime(
    settings: Settings,
    resilience: DatabaseResilience | None = None,
) -> DatabaseRuntime:
    """Create lazy async database resources from validated settings.

    Background processes pass ``resilience`` to bound every database wait. The API
    relies on its request lifecycle and readiness check and does not.
    """
    database_url = settings.application_database_url()
    if database_url is None:
        return DatabaseRuntime.unconfigured()

    connect_args: dict[str, Any] = {"timeout": settings.database_connect_timeout_seconds}
    pool_options: dict[str, Any] = {}
    if resilience is not None:
        connect_args = {"async_creator_fn": connection_creator(resilience)}
        pool_options = {"pool_recycle": resilience.pool_recycle_seconds}

    engine = create_async_engine(
        database_url,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        **pool_options,
    )
    if resilience is not None:
        discard_broken_connections(engine)
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    return DatabaseRuntime(engine=engine, session_factory=session_factory)
