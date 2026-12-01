"""Fenced leases for incident processing.

A fence replaces the old "break the lock because its owner is probably dead" behaviour:

- the lock token is `<owner>:<epoch>`, where `epoch` is issued atomically by Redis on every
  acquisition, so tokens from different acquisitions can never collide;
- the holder renews its lease from a heartbeat thread while a run is in progress;
- `guard()` is checked before every state mutation (state transition, tool execution, workflow
  step) and raises `LockLostError` when the lease is no longer ours, so a worker that lost its
  lease cannot write a stale result over the work of the worker that took over.

The guard is propagated through a `ContextVar`, so no domain signature had to change.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from rootlens.errors import LockLostError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rootlens.ports import KeyValueStore

Guard = Callable[[], None]
_CURRENT: ContextVar[Guard | None] = ContextVar("rootlens_fencing_guard", default=None)


@contextmanager
def fenced(fn: Guard) -> Iterator[None]:
    """Install `fn` as the guard for the current thread/context."""
    token = _CURRENT.set(fn)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def guard() -> None:
    """Run the active guard, if any. No-op outside a leased processing run."""
    fn = _CURRENT.get()
    if fn is not None:
        fn()


class IncidentLease:
    """A renewable, fenced lock on one incident.

    `acquire()` is the only way to become the owner. There is deliberately no force-break: a
    crashed worker's lease simply expires, and the recovered delivery waits for it instead of
    stealing a lock that may still belong to a live process.
    """

    def __init__(self, kv: KeyValueStore, name: str, owner: str, ttl_s: float, *,
                 renew_interval_s: float | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._kv, self._name, self._owner = kv, name, owner
        self._ttl_s = max(1.0, float(ttl_s))
        interval = renew_interval_s if renew_interval_s is not None else self._ttl_s / 3.0
        self._renew_interval_s = max(0.05, min(float(interval), self._ttl_s / 2.0))
        self._clock = clock
        self._token: str | None = None
        self._last_renew = 0.0
        self._stop = threading.Event()
        self._beat: threading.Thread | None = None

    @property
    def token(self) -> str | None:
        return self._token

    @property
    def name(self) -> str:
        return self._name

    def acquire(self) -> bool:
        token = self._kv.acquire_lock(self._name, self._ttl_s, owner=self._owner)
        if token is None:
            return False
        self._token = token
        self._last_renew = self._clock()
        self._start_heartbeat()
        return True

    def renew(self) -> bool:
        token = self._token
        if token is None:
            return False
        if self._kv.renew_lock(self._name, token, self._ttl_s):
            self._last_renew = self._clock()
            return True
        return False

    def check(self) -> bool:
        """True while this lease owns the lock. Renews when the TTL is more than half spent."""
        token = self._token
        if token is None:
            return False
        if self._clock() - self._last_renew >= self._renew_interval_s:
            return self.renew()
        return self._kv.lock_token(self._name) == token

    def guard(self) -> None:
        if not self.check():
            raise LockLostError("incident lease lost; refusing to mutate state", lease=self._name)

    def release(self) -> None:
        self._stop.set()
        beat, self._beat = self._beat, None
        if beat is not None and beat is not threading.current_thread():
            beat.join(timeout=self._renew_interval_s * 2)
        token, self._token = self._token, None
        if token is not None:
            try:
                self._kv.release_lock(self._name, token)
            except Exception:  # noqa: BLE001 - cleanup must never mask the run's own outcome
                pass

    # ---- heartbeat --------------------------------------------------------------------------
    def _start_heartbeat(self) -> None:
        self._stop.clear()

        def beat() -> None:
            while not self._stop.wait(self._renew_interval_s):
                try:
                    if not self.renew():
                        return          # lost the lease: the guard will stop the run
                except Exception:  # noqa: BLE001 - a Redis blip is retried on the next beat
                    continue

        self._beat = threading.Thread(target=beat, name=f"lease-{self._name}", daemon=True)
        self._beat.start()

    def __enter__(self) -> IncidentLease:
        if not self.acquire():
            raise LockLostError("lease is held by another worker", lease=self._name)
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()
