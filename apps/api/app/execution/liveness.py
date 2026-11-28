"""Stall detection for background processes, which have no external health check.

Each polling loop records progress as it goes. A watchdog on its own OS thread exits the
process when any loop stops recording it, so the platform restarts the process. The
thread keeps running when the asyncio event loop itself is blocked.

Exiting abandons in-flight jobs without cleanup. That is the same as any other process
crash: their leases expire and ``ExecutionService.claim`` and
``sweep_abandoned_leases`` reclaim them.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic

logger = logging.getLogger("lilos")

# How long the final log line may take before the process exits without it.
_LOG_GRACE_SECONDS = 5.0


class LoopProgress:
    """When one polling loop last did something."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._last = clock()

    def beat(self) -> None:
        self._last = self._clock()

    def seconds_since_progress(self) -> float:
        return self._clock() - self._last


class LivenessRegistry:
    """The loops currently running in this process.

    Loops are tracked separately so that healthy worker slots cannot hide a hung one.
    """

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._loops: set[LoopProgress] = set()

    @contextmanager
    def track(self) -> Iterator[LoopProgress]:
        """Watch a loop for as long as the block runs; a finished loop cannot stall."""
        progress = LoopProgress(self._clock)
        with self._lock:
            self._loops.add(progress)
        try:
            yield progress
        finally:
            with self._lock:
                self._loops.discard(progress)

    def longest_stall_seconds(self) -> float:
        with self._lock:
            return max((loop.seconds_since_progress() for loop in self._loops), default=0.0)


liveness = LivenessRegistry()


class Watchdog:
    """Exit the process when a tracked loop makes no progress for too long.

    It keeps watching during a graceful shutdown: jobs that are finishing still record
    progress, and loops that have finished are no longer tracked.
    """

    def __init__(
        self,
        registry: LivenessRegistry,
        *,
        event_prefix: str,
        stall_seconds: float,
        check_seconds: float | None = None,
    ) -> None:
        self._registry = registry
        self._event_name = f"{event_prefix}.watchdog.stalled"
        self._stall_seconds = stall_seconds
        self._check_seconds = check_seconds or min(5.0, stall_seconds / 4)
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="lilos-watchdog", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._check_seconds + 1)

    def check(self) -> bool:
        """Exit the process if a loop has stalled. Returns only when ``_exit`` is faked."""
        stalled_for = self._registry.longest_stall_seconds()
        if stalled_for <= self._stall_seconds:
            return False
        self._exit(stalled_for)
        return True

    def _watch(self) -> None:
        while not self._stopped.wait(self._check_seconds):
            if self.check():
                return

    def _exit(self, stalled_for: float) -> None:
        # The hung thread may hold the logging lock or stdout, so a second timer makes
        # sure the process exits even if this log call never returns.
        fallback = threading.Timer(_LOG_GRACE_SECONDS, os._exit, args=(1,))
        fallback.daemon = True
        fallback.start()
        try:
            logger.critical(
                "Durable process stalled; exiting so it is restarted",
                extra={
                    "event_name": self._event_name,
                    "operation": "watchdog",
                    "outcome": "failure",
                    "normalized_error_code": "PROCESS_STALLED",
                    "seconds_since_progress": round(stalled_for, 1),
                    "stall_threshold_seconds": self._stall_seconds,
                },
            )
        finally:
            fallback.cancel()
            os._exit(1)
