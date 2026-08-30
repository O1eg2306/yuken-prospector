"""Request throttling.

A fixed sleep between calls looks equivalent but breaks under concurrency,
doesn't account for retries, and has no memory of past requests. A sliding
window counts real calls over real time.
"""

from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindowRateLimiter:
    """At most `max_calls` in any `period` seconds."""

    def __init__(self, max_calls: int, period: float, name: str = "default"):
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        self.max_calls = max_calls
        self.period = period
        self.name = name
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Block until a slot is free. Returns seconds waited — a consistently
        non-zero value means the threshold is set too close to the real limit."""
        waited = 0.0
        while True:
            with self._lock:
                # monotonic, not time(): wall-clock can jump backwards on NTP sync
                now = time.monotonic()

                while self._calls and now - self._calls[0] >= self.period:
                    self._calls.popleft()

                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return waited

                sleep_for = self.period - (now - self._calls[0]) + 0.05

            # Sleeping inside the lock would turn parallel work into a queue.
            time.sleep(sleep_for)
            waited += sleep_for

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        return False


class PerDomainDelay:
    """Minimum gap between requests to the same host.

    Not about API quotas — about not hammering a small business site that
    may be on cheap shared hosting.
    """

    def __init__(self, min_interval: float = 1.5):
        self.min_interval = min_interval
        self._last_seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, domain: str) -> float:
        with self._lock:
            now = time.monotonic()
            last = self._last_seen.get(domain)
            sleep_for = 0.0
            if last is not None and now - last < self.min_interval:
                sleep_for = self.min_interval - (now - last)
            # Reserve the slot before sleeping, or two threads compute the
            # same delay and wake together.
            self._last_seen[domain] = now + sleep_for

        if sleep_for > 0:
            time.sleep(sleep_for)
        return sleep_for
