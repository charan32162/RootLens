"""Clock and id abstractions so every component is deterministic under test."""

from __future__ import annotations

import itertools
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SimClock:
    """Virtual clock: sleep() advances time instantly. Thread-safe."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC)
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("cannot move the clock backwards")
        with self._lock:
            self._now = self._now + timedelta(seconds=seconds)

    def set(self, when: datetime) -> None:
        with self._lock:
            if when < self._now:
                raise ValueError("cannot move the clock backwards")
            self._now = when


class ScaledClock:
    """Wall-clock-derived virtual time, identical in every process that shares (epoch, speed).

    virtual_now = epoch + (real_now - epoch) * speed. With speed=1 this is plain real time; with speed=20 a 60 s
    verification wait takes 3 s of real time. sleep() really sleeps (seconds / speed). Used by the API + worker
    containers so they agree on time without coordinating.
    """

    def __init__(self, epoch: datetime, speed: float = 1.0, time_fn=time.time, sleep_fn=time.sleep) -> None:
        if speed <= 0:
            raise ValueError("speed must be > 0")
        self._epoch, self._speed, self._time, self._sleep = epoch, speed, time_fn, sleep_fn

    def now(self) -> datetime:
        real = datetime.fromtimestamp(self._time(), tz=UTC)
        return self._epoch + (real - self._epoch) * self._speed

    def sleep(self, seconds: float) -> None:
        self._sleep(max(seconds, 0) / self._speed)


class IdFactory(Protocol):
    def new(self, prefix: str = "") -> str: ...


class UuidFactory:
    def new(self, prefix: str = "") -> str:
        return str(uuid.uuid4())


class SequentialIds:
    """Deterministic ids ('inc-0001') for tests and reproducible evaluations."""

    def __init__(self) -> None:
        self._counters: dict[str, itertools.count] = {}
        self._lock = threading.Lock()

    def new(self, prefix: str = "id") -> str:
        with self._lock:
            counter = self._counters.setdefault(prefix, itertools.count(1))
            return f"{prefix}-{next(counter):04d}"


class Runtime:
    """Bundle of ambient dependencies handed to services."""

    def __init__(self, clock: Clock | None = None, ids: IdFactory | None = None,
                 wall_clock: Clock | None = None) -> None:
        # Simulation time drives the agent workflow. Security-sensitive deadlines (JWT, approval
        # expiry, rate limits) use wall time, so simulation speed can never shorten them.
        self.clock: Clock = clock or SystemClock()
        self.wall_clock: Clock = wall_clock or SystemClock()
        self.ids: IdFactory = ids or UuidFactory()

    def now(self) -> datetime:
        return self.clock.now()

    def wall_now(self) -> datetime:
        return self.wall_clock.now()

    def new_id(self, prefix: str = "") -> str:
        return self.ids.new(prefix)
