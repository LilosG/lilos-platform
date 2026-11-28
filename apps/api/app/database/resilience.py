"""Connection hardening for long-running background processes.

A worker or scheduler has no request deadline and no health check, so a database call
that never returns stalls it for good. Everything here bounds one way that can happen:

* establishing a connection (connect timeout),
* a statement running on the server (``statement_timeout``),
* the client waiting for an answer (asyncpg ``command_timeout``),
* a socket whose peer silently disappeared (TCP keepalives and user timeout),
* asyncpg's own recovery from the first three (see ``ResilientConnection``).
"""

from __future__ import annotations

import asyncio
import random
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from asyncpg import connect_utils
from sqlalchemy import event
from sqlalchemy.engine.interfaces import ExceptionContext
from sqlalchemy.exc import DBAPIError, InterfaceError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.api.app.config import Settings

# Longest wait for the best-effort server-side cancel of an interrupted statement.
CANCEL_REQUEST_TIMEOUT_SECONDS = 5.0

# SQLSTATEs meaning the server is unreachable or going away. Class 08 is matched by prefix.
_UNAVAILABLE_SQLSTATES = frozenset({"53300", "57P01", "57P02", "57P03"})


# Strong references to in-flight cancel requests, which outlive their connections.
_cancel_requests: set[asyncio.Task[None]] = set()


class DatabaseUnreachableError(ConnectionError):
    """The database could not be reached; the operation is safe to try again later."""


@dataclass(frozen=True, slots=True)
class DatabaseResilience:
    """Timeouts and socket policy for one background process's connections."""

    connect_timeout_seconds: float
    statement_timeout_seconds: float
    command_timeout_seconds: float
    pool_recycle_seconds: int
    keepalive_idle_seconds: int
    keepalive_interval_seconds: int
    keepalive_count: int

    @classmethod
    def for_background_process(cls, settings: Settings) -> DatabaseResilience:
        return cls(
            connect_timeout_seconds=settings.background_database_connect_timeout_seconds,
            statement_timeout_seconds=settings.background_database_statement_timeout_seconds,
            command_timeout_seconds=settings.background_database_command_timeout_seconds,
            pool_recycle_seconds=settings.background_database_pool_recycle_seconds,
            keepalive_idle_seconds=settings.background_database_keepalive_idle_seconds,
            keepalive_interval_seconds=settings.background_database_keepalive_interval_seconds,
            keepalive_count=settings.background_database_keepalive_count,
        )


class ResilientConnection(asyncpg.Connection):  # type: ignore[misc]
    """An asyncpg connection that is discarded as soon as a command is interrupted.

    When a command times out or is cancelled, asyncpg opens a second connection to
    cancel it, with no time limit, and makes the next ``rollback`` or ``close`` wait for
    that and for the original connection to answer. Neither wait is bounded, so on a
    dead network ``command_timeout`` alone still hangs forever. Here the cancel request
    is bounded and nothing waits for it: the interrupted connection is aborted before
    its caller resumes, and the pool replaces it.

    This overrides a private asyncpg method; the blackholed-network tests cover it.
    """

    def _cancel_current_command(self, waiter: asyncio.Future[None]) -> None:
        task = self._loop.create_task(
            _send_cancel_request(
                loop=self._loop,
                addr=self._addr,
                params=self._params,
                backend_pid=self._protocol.backend_pid,
                backend_secret=self._protocol.backend_secret,
                waiter=waiter,
            )
        )
        # Not in ``self._cancellations``: terminating a connection cancels those tasks,
        # which would drop the cancel request before it reached the server.
        _cancel_requests.add(task)
        task.add_done_callback(_cancel_requests.discard)
        # Deferred one loop turn because asyncpg is still updating its protocol state.
        # It still runs before the interrupted caller resumes.
        self._loop.call_soon(self.terminate)


async def _send_cancel_request(*, waiter: asyncio.Future[None], **request: Any) -> None:
    """Ask the server to stop an abandoned statement, so it does not keep its locks."""
    try:
        with suppress(Exception):
            await asyncio.wait_for(
                connect_utils._cancel(**request), timeout=CANCEL_REQUEST_TIMEOUT_SECONDS
            )
    finally:
        if not waiter.done():
            waiter.set_result(None)


def apply_tcp_keepalives(sock: Any, resilience: DatabaseResilience) -> None:
    """Make the kernel fail a socket whose peer has silently gone away."""
    if sock is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    detection_seconds = resilience.keepalive_idle_seconds + (
        resilience.keepalive_interval_seconds * resilience.keepalive_count
    )
    # Option names differ by platform (macOS calls the idle time TCP_KEEPALIVE, and only
    # Linux has TCP_USER_TIMEOUT, which covers sockets with unacknowledged data in flight,
    # where keepalive probes are never sent).
    idle_option = "TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE"
    for name, value in (
        (idle_option, resilience.keepalive_idle_seconds),
        ("TCP_KEEPINTVL", resilience.keepalive_interval_seconds),
        ("TCP_KEEPCNT", resilience.keepalive_count),
        ("TCP_USER_TIMEOUT", detection_seconds * 1000),
    ):
        option = getattr(socket, name, None)
        if option is not None:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)


def connection_creator(
    resilience: DatabaseResilience,
) -> Callable[..., Awaitable[Any]]:
    """Return the ``asyncpg.connect`` replacement the engine uses for every new connection."""

    async def create(*args: Any, **kwargs: Any) -> Any:
        async def establish() -> Any:
            connection = await asyncpg.connect(
                *args,
                **kwargs,
                timeout=resilience.connect_timeout_seconds,
                command_timeout=resilience.command_timeout_seconds,
                connection_class=ResilientConnection,
            )
            try:
                apply_tcp_keepalives(connection._transport.get_extra_info("socket"), resilience)
                # Set on the session rather than as a startup parameter, which a
                # connection pooler may silently drop.
                milliseconds = int(resilience.statement_timeout_seconds * 1000)
                await connection.execute(f"SET statement_timeout = {milliseconds}")
            except BaseException:
                connection.terminate()
                raise
            return connection

        try:
            return await asyncio.wait_for(establish(), timeout=resilience.connect_timeout_seconds)
        except Exception as exc:
            # Connect-time failures arrive as raw asyncpg, socket or timeout errors that
            # SQLAlchemy does not wrap. Give callers one type to retry on.
            raise DatabaseUnreachableError(
                f"database connection failed ({type(exc).__name__})"
            ) from exc

    return create


def discard_broken_connections(engine: AsyncEngine) -> None:
    """Invalidate a pooled connection whose driver connection was aborted.

    SQLAlchemy only treats DBAPI errors as disconnects, so a command timeout (a plain
    ``TimeoutError``) would otherwise return the dead connection to the pool.
    """

    @event.listens_for(engine.sync_engine, "handle_error")
    def mark_disconnect(context: ExceptionContext) -> None:
        connection = context.connection
        if connection is None or connection.closed or connection.invalidated:
            return
        driver_connection = connection.connection.driver_connection
        if driver_connection is not None and driver_connection.is_closed():
            context.is_disconnect = True  # type: ignore[misc]


def is_connection_error(exc: BaseException) -> bool:
    """Return whether an error means the database was unreachable, not that a query is wrong."""
    # TimeoutError and DatabaseUnreachableError are both OSError subclasses.
    if isinstance(exc, (OSError, PoolTimeoutError)):
        return True
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated or isinstance(exc, InterfaceError):
            return True
        sqlstate = getattr(exc.orig, "sqlstate", None) or ""
        return sqlstate.startswith("08") or sqlstate in _UNAVAILABLE_SQLSTATES
    return False


def reconnect_delay(attempt: int, *, base_seconds: float, maximum_seconds: float) -> float:
    """Capped exponential backoff with jitter, so processes do not reconnect in step."""
    ceiling = min(maximum_seconds, base_seconds * 2 ** min(max(attempt, 1) - 1, 16))
    return float(ceiling * random.uniform(0.5, 1.0))
