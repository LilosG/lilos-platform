"""The real SQLAlchemy pool and asyncpg driver against a server that can stop answering.

A blackholed connection is what hung production: nothing errors and nothing returns.
The server here is an in-process stand-in that speaks just enough of the PostgreSQL
wire protocol, so no database is involved. These tests also guard the private asyncpg
behaviour ``ResilientConnection`` relies on.
"""

import asyncio
import faulthandler
import logging
import socket
import struct
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import suppress

import pytest
from pydantic import PostgresDsn, TypeAdapter
from sqlalchemy import text

from apps.api.app.config import EnvironmentName, Settings
from apps.api.app.database.resilience import (
    DatabaseResilience,
    DatabaseUnreachableError,
    is_connection_error,
)
from apps.api.app.database.runtime import DatabaseRuntime, create_database_runtime
from apps.api.app.execution.runtime import DurableProcessBackend, RuntimeOptions, run_process

pytestmark = pytest.mark.anyio

# Tiny thresholds, so every bounded wait is over almost at once.
RESILIENCE = DatabaseResilience(
    connect_timeout_seconds=0.2,
    statement_timeout_seconds=30.0,
    command_timeout_seconds=0.2,
    pool_recycle_seconds=900,
    keepalive_idle_seconds=30,
    keepalive_interval_seconds=10,
    keepalive_count=3,
)
# Only bounds how long a failing test can take; an unbounded wait trips it.
FAILSAFE_SECONDS = 5.0

_SSL_REQUEST = 80877103
_CANCEL_REQUEST = 80877102
_TEXT_OID = 25
_ANSWERS = {
    "select pg_catalog.version()": "PostgreSQL 17.0",
    "select current_schema()": "public",
    "show standard_conforming_strings": "on",
    "show transaction isolation level": "read committed",
}
# A regression here is an unbounded wait that asyncio timeouts cannot always end. This
# exits the test run if a test is still waiting. pytest cancels the timer once a test has
# reported a failure, so it does not cover a teardown that hangs after one.
HANG_LIMIT_SECONDS = 60.0

# A statement containing this is received and never answered.
UNANSWERED = "never_answered"


def _message(kind: bytes, body: bytes = b"") -> bytes:
    return kind + struct.pack("!i", len(body) + 4) + body


def _ready(status: bytes) -> bytes:
    return _message(b"Z", status)


def _row_description() -> bytes:
    field = b"value\x00" + struct.pack("!ihihih", 0, 0, _TEXT_OID, -1, -1, 0)
    return _message(b"T", struct.pack("!h", 1) + field)


def _data_row(value: str) -> bytes:
    data = value.encode()
    return _message(b"D", struct.pack("!hi", 1, len(data)) + data)


class StandInServer:
    """Answer the driver like PostgreSQL until told to swallow every byte."""

    def __init__(self) -> None:
        self.blackholed = False
        self.port = 0
        self.statements: list[str] = []
        # Statements being executed that will never be answered.
        self.stalled: list[str] = []
        self.cancel_requests: list[tuple[int, int]] = []
        self.backend_keys: list[tuple[int, int]] = []
        self.received = asyncio.Event()
        self._writers: list[asyncio.StreamWriter] = []
        self._handlers: set[asyncio.Task[object]] = set()

    async def __aenter__(self) -> "StandInServer":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        for handler in self._handlers:
            handler.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)

    async def wait_for(self, condition: Callable[[], object]) -> None:
        """Wait until something the server receives makes the condition true."""
        async with asyncio.timeout(FAILSAFE_SECONDS):
            while not condition():
                self.received.clear()
                await self.received.wait()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        self._writers.append(writer)
        with suppress(ConnectionError, asyncio.IncompleteReadError):
            if await self._start(reader, writer):
                await self._converse(reader, writer)
        writer.close()

    async def _start(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        while True:
            length = struct.unpack("!i", await reader.readexactly(4))[0]
            body = await reader.readexactly(length - 4)
            if self.blackholed:
                await reader.read()  # the TCP handshake succeeded; then silence
                return False
            code = struct.unpack("!i", body[:4])[0]
            if code == _SSL_REQUEST:
                writer.write(b"N")
                continue
            if code == _CANCEL_REQUEST:
                pid, secret = struct.unpack("!ii", body[4:12])
                self.cancel_requests.append((pid, secret))
                self.received.set()
                return False
            break
        key = (1000 + len(self.backend_keys), 7)
        self.backend_keys.append(key)
        writer.write(_message(b"R", struct.pack("!i", 0)))
        for name, value in (("server_version", "17.0"), ("client_encoding", "UTF8")):
            writer.write(_message(b"S", f"{name}\x00{value}\x00".encode()))
        writer.write(_message(b"K", struct.pack("!ii", *key)) + _ready(b"I"))
        return True

    async def _converse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        prepared: dict[bytes, str] = {}
        portals: dict[bytes, str] = {}
        in_transaction = False
        silent = False
        while True:
            kind = await reader.readexactly(1)
            length = struct.unpack("!i", await reader.readexactly(4))[0]
            body = await reader.readexactly(length - 4)
            if self.blackholed or silent:
                continue
            reply = b""
            if kind == b"Q":
                statement = body[:-1].decode()
                self._record(statement)
                if UNANSWERED in statement:
                    silent = True
                    self._stall(statement)
                    continue
                verb = statement.split()[0].rstrip(";").upper()
                if verb in {"BEGIN", "START"}:
                    in_transaction = True
                elif verb in {"COMMIT", "ROLLBACK"}:
                    in_transaction = False
                reply = _message(b"C", f"{verb}\x00".encode()) + _ready(
                    b"T" if in_transaction else b"I"
                )
            elif kind == b"P":
                name, statement_bytes = body.split(b"\x00")[:2]
                prepared[name] = statement_bytes.decode()
                self._record(prepared[name])
                reply = _message(b"1")
            elif kind == b"D":
                target, name = body[:1], body[1:-1]
                statement = (prepared if target == b"S" else portals)[name]
                if target == b"S":
                    reply = _message(b"t", struct.pack("!h", 0))
                reply += _message(b"n") if statement == ";" else _row_description()
            elif kind == b"B":
                portal, name = body.split(b"\x00")[:2]
                portals[portal] = prepared[name]
                reply = _message(b"2")
            elif kind == b"E":
                statement = portals[body.split(b"\x00")[0]]
                if UNANSWERED in statement:
                    silent = True
                    self._stall(statement)
                    continue
                if statement == ";":
                    reply = _message(b"I")
                else:
                    reply = _data_row(_ANSWERS.get(statement, "1")) + _message(
                        b"C", b"SELECT 1\x00"
                    )
            elif kind == b"C":
                reply = _message(b"3")
            elif kind == b"S":
                reply = _ready(b"T" if in_transaction else b"I")
            elif kind == b"X":
                return
            writer.write(reply)

    def _stall(self, statement: str) -> None:
        self.stalled.append(statement)
        self.received.set()

    def _record(self, statement: str) -> None:
        self.statements.append(statement)
        self.received.set()


@pytest.fixture(autouse=True)
def fail_instead_of_hanging() -> Iterator[None]:
    faulthandler.dump_traceback_later(HANG_LIMIT_SECONDS, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture
async def server() -> AsyncIterator[StandInServer]:
    async with StandInServer() as running:
        yield running


@pytest.fixture
async def database(server: StandInServer) -> AsyncIterator[DatabaseRuntime]:
    settings = Settings(
        environment=EnvironmentName.TEST,
        database_url=TypeAdapter(PostgresDsn).validate_python(
            f"postgresql://stand-in:stand-in@127.0.0.1:{server.port}/stand_in_test"
        ),
    )
    runtime = create_database_runtime(settings, RESILIENCE)
    yield runtime
    server.blackholed = False
    async with asyncio.timeout(FAILSAFE_SECONDS):
        await runtime.dispose()


async def _query(runtime: DatabaseRuntime, statement: str = "SELECT 1") -> object:
    async with runtime.require_session_factory()() as session, session.begin():
        return await session.scalar(text(statement))


async def _driver_connection(runtime: DatabaseRuntime) -> object:
    async with runtime.require_engine().connect() as connection:
        return (await connection.get_raw_connection()).driver_connection


async def test_background_connections_have_a_statement_timeout_and_keepalives(
    database: DatabaseRuntime, server: StandInServer
) -> None:
    async with database.require_engine().connect() as connection:
        raw = (await connection.get_raw_connection()).driver_connection
        assert raw is not None
        sock = raw._transport.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3

    assert server.statements[0] == "SET statement_timeout = 30000"


async def test_a_statement_in_flight_when_the_network_dies_fails_and_the_pool_recovers(
    database: DatabaseRuntime, server: StandInServer
) -> None:
    first = await _driver_connection(database)

    async with asyncio.timeout(FAILSAFE_SECONDS) as failsafe:
        with pytest.raises(Exception) as caught:
            async with database.require_session_factory()() as session, session.begin():
                await session.execute(text("SELECT 1"))
                server.blackholed = True
                await session.execute(text("SELECT 2"))

    assert not failsafe.expired()
    assert is_connection_error(caught.value), repr(caught.value)
    server.blackholed = False
    async with asyncio.timeout(FAILSAFE_SECONDS):
        assert await _query(database) == "1"
        assert await _driver_connection(database) is not first


async def test_an_idle_pooled_connection_that_went_dead_does_not_hang_checkout(
    database: DatabaseRuntime, server: StandInServer
) -> None:
    await _query(database)
    server.blackholed = True

    # First the pre-ping on the dead pooled connection, then a connect that gets no answer.
    errors: list[BaseException] = []
    for _attempt in range(2):
        async with asyncio.timeout(FAILSAFE_SECONDS) as failsafe:
            with pytest.raises(Exception) as caught:
                await _query(database)
        assert not failsafe.expired()
        errors.append(caught.value)

    assert all(is_connection_error(error) for error in errors), repr(errors)
    assert isinstance(errors[-1], DatabaseUnreachableError)
    server.blackholed = False
    async with asyncio.timeout(FAILSAFE_SECONDS):
        assert await _query(database) == "1"


async def test_cancelling_a_statement_on_a_dead_network_returns(
    database: DatabaseRuntime, server: StandInServer
) -> None:
    """What happens to a handler stopped by a job timeout or an unrenewable lease."""
    running = asyncio.create_task(_query(database, f"SELECT {UNANSWERED}"))
    await server.wait_for(lambda: server.stalled)
    server.blackholed = True
    running.cancel()

    done, _ = await asyncio.wait({running}, timeout=FAILSAFE_SECONDS)

    assert done and running.cancelled()
    server.blackholed = False
    async with asyncio.timeout(FAILSAFE_SECONDS):
        assert await _query(database) == "1"


async def test_an_abandoned_statement_is_cancelled_on_the_server(
    database: DatabaseRuntime, server: StandInServer
) -> None:
    """Otherwise it keeps its locks until the statement timeout."""
    running = asyncio.create_task(_query(database, f"SELECT {UNANSWERED}"))
    await server.wait_for(lambda: server.stalled)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    await server.wait_for(lambda: server.cancel_requests)

    assert server.cancel_requests == [server.backend_keys[-1]]


class ProbeBackend(DurableProcessBackend):
    """The real poll loop and pool, querying instead of claiming jobs."""

    def __init__(self, runtime: DatabaseRuntime) -> None:
        self.service_name = "lilos-scheduler"
        self.database = runtime
        self.sessions = runtime.require_session_factory()
        self.options = RuntimeOptions(
            minimum_poll_seconds=0.001,
            maximum_poll_seconds=0.002,
            maximum_reconnect_seconds=0.005,
            cycle_seconds=30,
        )
        self.successes = 0
        self.progressed = asyncio.Event()

    async def startup(self) -> None:
        await _query(self.database)

    async def heartbeat(self, status: str) -> None:
        await _query(self.database)

    async def cycle(self) -> bool:
        await _query(self.database)
        self.successes += 1
        self.progressed.set()
        return False

    async def wait_for_successes(self, count: int) -> None:
        async with asyncio.timeout(FAILSAFE_SECONDS):
            while self.successes < count:
                self.progressed.clear()
                await self.progressed.wait()


class EventNames(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []
        self.logged = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.names.append(getattr(record, "event_name", ""))
        self.logged.set()

    async def wait_for(self, name: str, count: int) -> None:
        async with asyncio.timeout(FAILSAFE_SECONDS):
            while self.names.count(name) < count:
                self.logged.clear()
                await self.logged.wait()


async def test_the_poll_loop_survives_a_network_outage_without_a_restart(
    database: DatabaseRuntime, server: StandInServer
) -> None:
    stop = asyncio.Event()
    backend = ProbeBackend(database)
    events = EventNames()
    logger = logging.getLogger("lilos")
    level = logger.level
    logger.addHandler(events)
    logger.setLevel(logging.INFO)
    process = asyncio.create_task(run_process(backend, stop))
    try:
        await backend.wait_for_successes(3)
        server.blackholed = True
        # More failures than database_failure_limit, which used to end the process.
        await events.wait_for("scheduler.database.unavailable", 5)
        assert not process.done()
        before = backend.successes
        server.blackholed = False
        await backend.wait_for_successes(before + 3)
        stop.set()
        async with asyncio.timeout(FAILSAFE_SECONDS):
            await process
    finally:
        process.cancel()
        logger.removeHandler(events)
        logger.setLevel(level)

    assert "scheduler.database.recovered" in events.names


def test_the_api_pool_is_unchanged() -> None:
    runtime = create_database_runtime(
        Settings(
            environment=EnvironmentName.TEST,
            database_url=TypeAdapter(PostgresDsn).validate_python(
                "postgresql://api:api@localhost/api_test"
            ),
        )
    )
    pool = runtime.require_engine().pool
    assert pool._recycle == -1
    assert not runtime.require_engine().dialect._has_events
