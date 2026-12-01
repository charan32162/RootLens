"""Retry with exponential backoff, circuit breaker and dead-letter queue."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, TypeVar

from rootlens.errors import CircuitOpenError, RootLensError
from rootlens.ports import WorkQueue
from rootlens.runtime import Clock

T = TypeVar("T")


def is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, RootLensError) and exc.retryable


def is_transient_infra_error(exc: BaseException) -> bool:
    """True only for connection-level failures that a retry can plausibly fix.

    Deliberately narrow: retryable *domain* errors (LLMTimeoutError, ToolTimeoutError,
    ConcurrencyError, RateLimitExceeded) are not infrastructure outages. Programming/data errors
    (ValueError, ProgrammingError, IntegrityError, InvalidTransitionError, ...) are not retried.
    Driver imports are lazy so the core stays dependency-free when the extras are absent.
    """
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    try:
        from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
    except ImportError:
        pass
    else:
        if isinstance(exc, (OperationalError, InterfaceError)):
            return True
        if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
            return True
    try:
        from psycopg import InterfaceError as PsycopgInterfaceError
        from psycopg import OperationalError as PsycopgOperationalError
    except ImportError:
        pass
    else:
        if isinstance(exc, (PsycopgOperationalError, PsycopgInterfaceError)):
            return True
    try:
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError
    except ImportError:
        pass
    else:
        if isinstance(exc, (RedisConnectionError, RedisTimeoutError)):
            return True
    return False


def retry(
    fn: Callable[[], T],
    *,
    attempts: int,
    sleep: Callable[[float], None],
    base_delay_s: float = 0.5,
    factor: float = 2.0,
    max_delay_s: float = 8.0,
    should_retry: Callable[[BaseException], bool] = is_retryable,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> T:
    """Call `fn` up to `attempts` times with exponential backoff (deterministic, no jitter).

    Non-retryable errors propagate immediately; the last error propagates when attempts run out.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    delay = base_delay_s
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised below unless retryable
            if attempt >= attempts or not should_retry(exc):
                raise
            wait = min(delay, max_delay_s)
            if on_retry:
                on_retry(attempt, exc, wait)
            sleep(wait)
            delay *= factor
    raise AssertionError("unreachable")  # pragma: no cover


class CircuitBreaker:
    """Opens after `failure_threshold` consecutive failures; half-opens after `reset_timeout_s`."""

    def __init__(self, clock: Clock, failure_threshold: int = 3, reset_timeout_s: float = 30.0,
                 name: str = "breaker") -> None:
        self._clock = clock
        self._threshold = failure_threshold
        self._reset = timedelta(seconds=reset_timeout_s)
        self.name = name
        self._failures = 0
        self._opened_at: datetime | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state_locked()

    def _state_locked(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._clock.now() - self._opened_at >= self._reset:
            return "half_open"
        return "open"

    def call(self, fn: Callable[[], T]) -> T:
        with self._lock:
            if self._state_locked() == "open":
                raise CircuitOpenError(f"circuit '{self.name}' is open")
        try:
            result = fn()
        except Exception:
            with self._lock:
                self._failures += 1
                if self._failures >= self._threshold or self._opened_at is not None:
                    self._opened_at = self._clock.now()   # (re)open; half-open failure re-opens at once
            raise
        with self._lock:
            self._failures = 0
            self._opened_at = None
        return result


class DeadLetterQueue:
    """Parks work items that exhausted their retries so they can be inspected/replayed."""

    def __init__(self, queue: WorkQueue, name: str = "dead-letter") -> None:
        self._queue = queue
        self._name = name

    def push(self, item: str, reason: str, attempts: int, at: datetime) -> None:
        self._queue.enqueue(self._name, json.dumps(
            {"item": item, "reason": reason, "attempts": attempts, "at": at.isoformat()}))

    def drain(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while (raw := self._queue.dequeue(self._name)) is not None:
            out.append(json.loads(raw))
        return out

    def size(self) -> int:
        return self._queue.size(self._name)
