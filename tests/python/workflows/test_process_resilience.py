"""The worker and scheduler must recover from a lost database or exit; never hang.

Regression cover for a production incident: the database became unreachable for about
20 minutes, and both background processes then sat idle for six hours.
"""

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.app.config import EnvironmentName, Settings
from apps.api.app.database.resilience import (
    DatabaseUnreachableError,
    is_connection_error,
    reconnect_delay,
)
from apps.api.app.execution import runtime as runtime_module
from apps.api.app.execution.contracts import JobOutcome
from apps.api.app.execution.liveness import LivenessRegistry, Watchdog
from apps.api.app.execution.models import Job
from apps.api.app.execution.runtime import (
    DurableProcessBackend,
    RuntimeOptions,
    WorkerBackend,
    create_watchdog,
    run_process,
)
from apps.worker import runtime as worker_runtime_module
from apps.worker.runtime import OperationalWorkerBackend

# Stall time is measured on a fake clock, so no test waits for a threshold to pass.
STALL_SECONDS = 300.0
PAST_THRESHOLD = STALL_SECONDS + 1
# Only bounds how long a failing test can take.
FAILSAFE_SECONDS = 5.0


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ExitRecorder:
    """Stand in for ``os._exit`` so the test process survives."""

    def __init__(self) -> None:
        self.codes: list[int] = []
        self.called = threading.Event()

    def __call__(self, code: int) -> None:
        self.codes.append(code)
        self.called.set()


@pytest.fixture(autouse=True)
def exits(monkeypatch: pytest.MonkeyPatch) -> ExitRecorder:
    recorder = ExitRecorder()
    monkeypatch.setattr(os, "_exit", recorder)
    return recorder


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def registry(clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> LivenessRegistry:
    fresh = LivenessRegistry(clock)
    monkeypatch.setattr(runtime_module, "liveness", fresh)
    return fresh


@pytest.fixture
def watchdog(registry: LivenessRegistry, exits: ExitRecorder) -> Iterator[Watchdog]:
    """Not started: tests either call ``check`` or start its thread themselves."""
    instance = Watchdog(
        registry, event_prefix="worker", stall_seconds=STALL_SECONDS, check_seconds=0.001
    )
    yield instance
    instance.stop()


class Events(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def named(self, event_name: str) -> list[logging.LogRecord]:
        return [r for r in self.records if getattr(r, "event_name", None) == event_name]


@pytest.fixture
def events() -> Iterator[Events]:
    handler = Events()
    logger = logging.getLogger("lilos")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(level)


class LoopBackend(DurableProcessBackend):
    """A backend with no database whose cycle is supplied by the test."""

    def __init__(self, cycle: Any, **options: Any) -> None:
        self.service_name = "lilos-worker"
        self.options = RuntimeOptions(
            **{
                "minimum_poll_seconds": 0.005,
                "maximum_poll_seconds": 0.01,
                "shutdown_seconds": 30,
                "cycle_seconds": 30,
                **options,
            }
        )
        self._cycle = cycle

    async def startup(self) -> None:
        return None

    async def heartbeat(self, status: str) -> None:
        return None

    async def cycle(self) -> bool:
        return bool(await self._cycle())

    async def close(self) -> None:
        return None


async def _until(condition: Callable[[], bool]) -> None:
    """Yield to other tasks until the condition holds; the caller bounds the wait."""
    while not condition():
        await asyncio.sleep(0)


async def _cancel(task: "asyncio.Task[Any]") -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.anyio
async def test_a_database_call_that_never_returns_triggers_the_watchdog(
    exits: ExitRecorder, watchdog: Watchdog, clock: FakeClock, events: Events
) -> None:
    waiting = asyncio.Event()

    async def never_returns() -> bool:
        waiting.set()
        await asyncio.Event().wait()
        return False

    process = asyncio.create_task(run_process(LoopBackend(never_returns), asyncio.Event()))
    async with asyncio.timeout(FAILSAFE_SECONDS):
        await waiting.wait()
    assert not watchdog.check()
    clock.advance(PAST_THRESHOLD)
    watchdog.start()
    assert await asyncio.to_thread(exits.called.wait, FAILSAFE_SECONDS)
    watchdog.stop()
    await _cancel(process)

    assert exits.codes == [1]
    (stalled,) = events.named("worker.watchdog.stalled")
    assert stalled.levelno == logging.CRITICAL
    assert stalled.__dict__["seconds_since_progress"] == PAST_THRESHOLD


@pytest.mark.anyio
async def test_the_watchdog_fires_while_the_event_loop_is_blocked(
    exits: ExitRecorder, watchdog: Watchdog, clock: FakeClock
) -> None:
    fired_while_blocked: list[bool] = []
    stop = asyncio.Event()

    async def blocks_the_loop() -> bool:
        clock.advance(PAST_THRESHOLD)
        # A blocking wait: no coroutine can run until the watchdog thread has fired.
        fired_while_blocked.append(exits.called.wait(FAILSAFE_SECONDS))
        stop.set()
        return False

    watchdog.start()
    await run_process(LoopBackend(blocks_the_loop), stop)

    assert fired_while_blocked == [True]


@pytest.mark.anyio
async def test_healthy_slots_do_not_hide_a_hung_one(
    exits: ExitRecorder, watchdog: Watchdog, clock: FakeClock
) -> None:
    healthy_polls = {"count": 0}
    hung_waiting = asyncio.Event()

    async def healthy() -> bool:
        healthy_polls["count"] += 1
        return False

    async def hung() -> bool:
        hung_waiting.set()
        await asyncio.Event().wait()
        return False

    processes = [
        asyncio.create_task(run_process(LoopBackend(cycle), asyncio.Event()))
        for cycle in (healthy, healthy, hung)
    ]
    async with asyncio.timeout(FAILSAFE_SECONDS):
        await hung_waiting.wait()
        clock.advance(PAST_THRESHOLD)
        seen = healthy_polls["count"]
        await _until(lambda: healthy_polls["count"] >= seen + 4)

    assert watchdog.check()
    assert exits.codes == [1]
    for process in processes:
        await _cancel(process)


@pytest.mark.anyio
async def test_a_finished_loop_and_a_normal_shutdown_do_not_trip_the_watchdog(
    exits: ExitRecorder, watchdog: Watchdog, registry: LivenessRegistry, clock: FakeClock
) -> None:
    stop = asyncio.Event()
    finishing = asyncio.Event()
    release = asyncio.Event()

    async def drains_during_shutdown() -> bool:
        finishing.set()
        await release.wait()
        return False

    process = asyncio.create_task(run_process(LoopBackend(drains_during_shutdown), stop))
    async with asyncio.timeout(FAILSAFE_SECONDS):
        await finishing.wait()
    stop.set()
    clock.advance(STALL_SECONDS - 1)
    assert not watchdog.check()
    release.set()
    async with asyncio.timeout(FAILSAFE_SECONDS):
        await process
    clock.advance(STALL_SECONDS * 100)

    assert not watchdog.check()
    assert registry.longest_stall_seconds() == 0.0
    assert exits.codes == []


@pytest.mark.anyio
async def test_an_outage_is_waited_out_and_the_loop_resumes_without_a_restart(
    exits: ExitRecorder,
    watchdog: Watchdog,
    clock: FakeClock,
    events: Events,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = asyncio.Event()
    calls = {"count": 0}
    attempts: list[int] = []

    def record_delay(attempt: int, **_bounds: float) -> float:
        attempts.append(attempt)
        return 0.001

    monkeypatch.setattr(runtime_module, "reconnect_delay", record_delay)

    async def outage_then_recovery() -> bool:
        calls["count"] += 1
        # In total far longer than the stall threshold; retrying counts as progress.
        assert not watchdog.check()
        clock.advance(STALL_SECONDS / 2)
        # Well past database_failure_limit, which used to end the process.
        if calls["count"] <= 8:
            raise DatabaseUnreachableError("synthetic outage") from TimeoutError()
        if calls["count"] >= 11:
            stop.set()
        return False

    await run_process(LoopBackend(outage_then_recovery, database_failure_limit=2), stop)

    assert calls["count"] == 11
    assert attempts == list(range(1, 9))
    unavailable = events.named("worker.database.unavailable")
    assert len(unavailable) == 8
    assert all(record.levelno == logging.WARNING for record in unavailable)
    assert unavailable[0].__dict__["cause_type"] == "TimeoutError"
    (recovered,) = events.named("worker.database.recovered")
    assert recovered.__dict__["retry_count"] == 8
    assert exits.codes == []


@pytest.mark.anyio
async def test_a_slow_failure_followed_by_backoff_does_not_trip_the_watchdog(
    exits: ExitRecorder, watchdog: Watchdog, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failed call and the pause are each within the threshold, but not their sum."""
    stop = asyncio.Event()
    calls = {"count": 0}
    stalled_during_pause: list[bool] = []

    def slow_pause(_attempt: int, **_bounds: float) -> float:
        clock.advance(30)
        stalled_during_pause.append(watchdog.check())
        return 0.001

    monkeypatch.setattr(runtime_module, "reconnect_delay", slow_pause)

    async def cycle() -> bool:
        calls["count"] += 1
        if calls["count"] == 1:
            clock.advance(STALL_SECONDS - 10)
            raise DatabaseUnreachableError("synthetic outage")
        stop.set()
        return False

    await run_process(LoopBackend(cycle), stop)

    assert stalled_during_pause == [False]
    assert exits.codes == []


@pytest.mark.anyio
async def test_a_database_command_timeout_is_not_counted_as_a_cycle_overrun() -> None:
    """Both are ``TimeoutError``; only an overrun may count toward the failure limit."""
    stop = asyncio.Event()
    calls = {"count": 0}

    async def cycle() -> bool:
        calls["count"] += 1
        if calls["count"] <= 4:
            raise TimeoutError
        stop.set()
        return False

    await run_process(
        LoopBackend(cycle, database_failure_limit=2, maximum_reconnect_seconds=0.01), stop
    )

    assert calls["count"] == 5


@pytest.mark.anyio
async def test_errors_unrelated_to_the_database_still_end_the_process() -> None:
    async def cycle() -> bool:
        raise RuntimeError("durable job lease was lost")

    with pytest.raises(RuntimeError, match="lease was lost"):
        await run_process(LoopBackend(cycle), asyncio.Event())


def test_reconnect_delay_grows_to_a_cap_with_jitter() -> None:
    for attempt, ceiling in ((1, 1.0), (2, 2.0), (4, 8.0), (10, 30.0), (10_000, 30.0)):
        delays = {reconnect_delay(attempt, base_seconds=1, maximum_seconds=30) for _ in range(50)}
        assert all(ceiling / 2 <= delay <= ceiling for delay in delays)
        assert len(delays) > 1


def test_only_unreachable_database_errors_are_retried_indefinitely() -> None:
    assert is_connection_error(DatabaseUnreachableError("down"))
    assert is_connection_error(ConnectionResetError())
    assert not is_connection_error(ValueError("bad input"))
    assert not is_connection_error(RuntimeError("durable job lease was lost"))


def test_watchdog_thresholds_come_from_settings() -> None:
    settings = Settings(
        environment=EnvironmentName.TEST,
        worker_watchdog_stall_seconds=400,
        scheduler_watchdog_stall_seconds=200,
    )
    assert create_watchdog(settings, "lilos-worker")._stall_seconds == 400
    assert create_watchdog(settings, "lilos-scheduler")._stall_seconds == 200


def test_default_timeouts_fire_before_the_watchdog() -> None:
    settings = Settings(environment=EnvironmentName.TEST)
    assert settings.worker_watchdog_stall_seconds == 300
    assert settings.scheduler_watchdog_stall_seconds == 180
    with pytest.raises(ValidationError, match="statement timeout < command"):
        Settings(environment=EnvironmentName.TEST, scheduler_watchdog_stall_seconds=100)
    # A dead pooled connection can cost a command timeout and then a connect timeout.
    with pytest.raises(ValidationError, match="statement timeout < command"):
        Settings(environment=EnvironmentName.TEST, scheduler_watchdog_stall_seconds=155)


class FakeSession:
    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def begin(self) -> "FakeSession":
        return self


class FakeLeases:
    """Answer each renewal with the next scripted result, then keep succeeding."""

    def __init__(self, *script: str, on_renewal: Callable[[str], None] | None = None) -> None:
        self.script = list(script)
        self.renewals = 0
        self.on_renewal = on_renewal
        self._renewed = asyncio.Event()

    async def renew_lease(self, *_args: object) -> bool:
        self.renewals += 1
        step = self.script.pop(0) if self.script else "ok"
        if self.on_renewal is not None:
            self.on_renewal(step)
        self._renewed.set()
        if step == "unreachable":
            raise DatabaseUnreachableError("synthetic outage")
        if step == "hang":
            await asyncio.Event().wait()
        return step == "ok"

    async def wait_for_renewals(self, count: int) -> None:
        async with asyncio.timeout(FAILSAFE_SECONDS):
            while self.renewals < count:
                self._renewed.clear()
                await self._renewed.wait()


def _leasing_backend(
    kind: type[WorkerBackend], leases: FakeLeases, handler: Any, **options: Any
) -> WorkerBackend:
    backend = kind.__new__(kind)
    backend.service_name = "lilos-worker"
    backend.instance_key = "test-worker"
    backend.options = RuntimeOptions(
        **{"heartbeat_seconds": 0.001, "lease_seconds": 5, "shutdown_seconds": 30, **options}
    )
    backend.sessions = cast(Any, FakeSession)
    backend.execution = cast(Any, leases)
    backend._execute = handler  # type: ignore[method-assign]
    return backend


def _job() -> Job:
    return cast(Job, SimpleNamespace(id=uuid4(), organization_id=uuid4(), timeout_seconds=60))


@pytest.mark.anyio
@pytest.mark.parametrize("kind", [WorkerBackend, OperationalWorkerBackend])
async def test_a_long_job_that_renews_its_lease_does_not_trip_the_watchdog(
    kind: type[WorkerBackend],
    exits: ExitRecorder,
    watchdog: Watchdog,
    registry: LivenessRegistry,
    clock: FakeClock,
) -> None:
    started = clock.now

    def time_passes(_step: str) -> None:
        clock.advance(100)
        assert not watchdog.check()

    leases = FakeLeases(on_renewal=time_passes)

    async def long_handler(_job: Job) -> JobOutcome:
        await leases.wait_for_renewals(10)
        return JobOutcome(result="succeeded")

    backend = _leasing_backend(kind, leases, long_handler)
    with registry.track() as progress:
        backend.loop_progress = progress
        outcome = await backend._execute_with_lease(_job())

    assert outcome.result == "succeeded"
    assert clock.now - started > STALL_SECONDS * 3
    assert exits.codes == []


@pytest.mark.anyio
@pytest.mark.parametrize("kind", [WorkerBackend, OperationalWorkerBackend])
async def test_a_short_outage_during_a_job_does_not_interrupt_it(
    kind: type[WorkerBackend],
) -> None:
    leases = FakeLeases("unreachable", "unreachable")

    async def handler(_job: Job) -> JobOutcome:
        await leases.wait_for_renewals(4)
        return JobOutcome(result="succeeded")

    outcome = await _leasing_backend(kind, leases, handler)._execute_with_lease(_job())

    assert outcome.result == "succeeded"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", [WorkerBackend, OperationalWorkerBackend])
@pytest.mark.parametrize(
    ("script", "seconds_taken"),
    [
        # Refused renewals while lease time runs out.
        (["unreachable"] * 20, {"unreachable": 0.9999}),
        # A renewal that never returns, started 0.15s before the lease expires.
        (["unreachable", "hang"], {"unreachable": 4.85, "hang": 0.1499}),
    ],
    ids=["unreachable", "hang"],
)
async def test_a_handler_is_stopped_before_an_unrenewable_lease_expires(
    kind: type[WorkerBackend],
    script: list[str],
    seconds_taken: dict[str, float],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past expiry another worker may reclaim the job, so this one must not keep running."""
    monkeypatch.setattr(runtime_module, "monotonic", clock)
    monkeypatch.setattr(worker_runtime_module, "monotonic", clock)
    started = clock.now
    stopped = asyncio.Event()

    def time_passes(step: str) -> None:
        clock.advance(seconds_taken.get(step, 0))

    async def handler(_job: Job) -> JobOutcome:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        raise AssertionError("unreachable")

    backend = _leasing_backend(kind, FakeLeases(*script, on_renewal=time_passes), handler)
    async with asyncio.timeout(FAILSAFE_SECONDS):
        with pytest.raises(OSError):
            await backend._execute_with_lease(_job())

    assert stopped.is_set()
    assert clock.now - started < backend.options.lease_seconds


@pytest.mark.anyio
@pytest.mark.parametrize("kind", [WorkerBackend, OperationalWorkerBackend])
async def test_a_lost_lease_still_stops_the_handler(kind: type[WorkerBackend]) -> None:
    stopped = asyncio.Event()

    @asynccontextmanager
    async def running() -> AsyncIterator[None]:
        try:
            yield
        finally:
            stopped.set()

    async def handler(_job: Job) -> JobOutcome:
        async with running():
            await asyncio.Event().wait()
        raise AssertionError("unreachable")

    with pytest.raises(RuntimeError, match="lease was lost"):
        await _leasing_backend(kind, FakeLeases("lost"), handler)._execute_with_lease(_job())

    assert stopped.is_set()
