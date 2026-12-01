"""Background worker process: processes queued incidents, recovers abandoned deliveries, resumes approved ones,
runs simulation commands, reconciles stuck incidents.   python -m rootlens.integrations.worker
"""

from __future__ import annotations

import random
import signal
import threading
import time
from collections.abc import Callable
from typing import TypeVar

from rootlens.core import RootLensCore
from rootlens.ingestion import QUEUE_INCIDENTS
from rootlens.integrations.bootstrap import SIM_COMMANDS, build_core_from_env
from rootlens.observability import configure_logging, get_logger, log_event
from rootlens.resilience import is_transient_infra_error

_log = get_logger("rootlens.worker")

# Bounded so a SIGTERM during an outage waits at most ~3.75s before the loop notices.
RETRY_ATTEMPTS = 5
BASE_DELAY_S = 0.25
MAX_DELAY_S = 2.0
JITTER_MIN = 0.5
JITTER_MAX = 1.0

T = TypeVar("T")


class _WorkerStopping(Exception):
    """Internal: a shutdown signal arrived while the worker was backing off."""


class ReconcileScheduler:
    """Rate-limits the database sweep so it runs on an interval instead of on every tick."""

    def __init__(self, interval_s: float, now: Callable[[], float] = time.monotonic) -> None:
        self._interval = max(0.0, interval_s)
        self._now = now
        self._next = 0.0

    def due(self) -> bool:
        now = self._now()
        if now < self._next:
            return False
        self._next = now + self._interval
        return True


def _log_retry(attempt: int, exc: BaseException, wait_s: float) -> None:
    log_event(_log, "worker_retry", attempt=attempt, delay_s=round(wait_s, 3),
              error=f"{type(exc).__name__}: {exc}"[:200])


def _retry_transient(
    fn: Callable[[], T],
    *,
    sleep: Callable[[float], object] = time.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
    stopped: Callable[[], bool] = lambda: False,
    attempts: int = RETRY_ATTEMPTS,
    base_delay_s: float = BASE_DELAY_S,
    max_delay_s: float = MAX_DELAY_S,
    on_retry: Callable[[int, BaseException, float], None] | None = _log_retry,
) -> T:
    """Retry only connection-level failures, with bounded exponential backoff and full jitter.

    Programming/data errors propagate on the first attempt. The backoff wait goes through `sleep`, and
    `main` passes `stop.wait`, so SIGTERM interrupts the wait instead of delaying shutdown.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    delay = base_delay_s
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if not is_transient_infra_error(exc) or attempt >= attempts:
                raise
            if stopped():
                raise _WorkerStopping from exc
            wait = min(delay, max_delay_s) * jitter(JITTER_MIN, JITTER_MAX)
            if on_retry:
                on_retry(attempt, exc, wait)
            sleep(wait)
            if stopped():
                raise _WorkerStopping from exc
            delay *= 2
    raise AssertionError("unreachable")  # pragma: no cover


def _dispatch_outbox(core: RootLensCore) -> int:
    """Publish committed queue intents before claiming work, so a just-created incident is visible."""
    outbox = getattr(core, "outbox", None)
    if outbox is None:
        return 0
    return int(outbox.dispatch(limit=getattr(core.settings.queue, "outbox_batch", 50)))


def _apply_retention(core: RootLensCore) -> int:
    """Safe stream trimming: only entries that are provably settled (see docs/QUEUE_RETENTION.md)."""
    queue = core.settings.queue
    work = getattr(core, "work", None)
    trim = getattr(work, "trim", None)
    if trim is None or not getattr(queue, "trim_enabled", False):
        return 0
    return int(trim(QUEUE_INCIDENTS, keep_min=getattr(queue, "trim_keep_min", 1000),
                    max_age_s=getattr(queue, "trim_max_age_s", 86_400.0)))


def _prune_outbox(core: RootLensCore) -> int:
    outbox = getattr(core, "outbox", None)
    if outbox is None:
        return 0
    return int(outbox.prune(retention_s=getattr(core.settings.queue, "outbox_retention_s", 604_800.0)))


def _process_cycle(core: RootLensCore, *, reconcile: bool = True) -> int:
    """One unit of work: publish, recover abandoned deliveries, deliver, resume approvals, sweep."""
    done = _dispatch_outbox(core)
    done += len(core.processor.recover_pending())
    done += len(core.processor.process_all())
    done += len(core.processor.resume_waiting())
    if reconcile:
        done += len(core.processor.reconcile(stale_after_s=core.settings.queue.reconcile_stale_s))
    return done


def _run_tick(core: RootLensCore, *, sleep: Callable[[float], object],
              jitter: Callable[[float, float], float], stopped: Callable[[], bool],
              sweeper: ReconcileScheduler | None = None,
              trimmer: ReconcileScheduler | None = None,
              pruner: ReconcileScheduler | None = None) -> int:
    done = 0
    while True:
        cmd = _retry_transient(lambda: core.queue.dequeue(SIM_COMMANDS),
                               sleep=sleep, jitter=jitter, stopped=stopped)
        if cmd is None:
            break
        try:
            core.trigger_scenario(cmd)
        except Exception as exc:  # noqa: BLE001 - a bad command must not kill the worker
            log_event(_log, "simulation_command_failed", command=cmd, error=str(exc))
        done += 1
    # One combined cycle: a DB/Redis outage costs one bounded retry budget per tick, not five.
    done += _retry_transient(lambda: _process_cycle(core, reconcile=sweeper is None or sweeper.due()),
                             sleep=sleep, jitter=jitter, stopped=stopped)
    if trimmer is None or trimmer.due():
        done += _retry_transient(lambda: _apply_retention(core), sleep=sleep, jitter=jitter, stopped=stopped)
    if pruner is None or pruner.due():
        done += _retry_transient(lambda: _prune_outbox(core), sleep=sleep, jitter=jitter, stopped=stopped)
    return done


def run_once(core: RootLensCore, *, sleep: Callable[[float], object] = time.sleep,
             jitter: Callable[[float, float], float] = random.uniform,
             stopped: Callable[[], bool] = lambda: False,
             sweeper: ReconcileScheduler | None = None,
             trimmer: ReconcileScheduler | None = None,
             pruner: ReconcileScheduler | None = None) -> int:
    """One scheduler tick. Returns the number of units of work done (0 = idle or dependencies unavailable).

    Transient infrastructure errors are retried with backoff; if they persist, the tick logs and returns 0 so
    the process stays alive and tries again on the next tick. Programming errors still propagate.
    """
    try:
        return _run_tick(core, sleep=sleep, jitter=jitter, stopped=stopped, sweeper=sweeper,
                         trimmer=trimmer, pruner=pruner)
    except _WorkerStopping:
        return 0
    except Exception as exc:
        if is_transient_infra_error(exc):
            log_event(_log, "worker_dependencies_unavailable",
                      error=f"{type(exc).__name__}: {exc}"[:300])
            return 0
        raise


def main() -> None:
    configure_logging()
    core, _ = build_core_from_env()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    sweeper = ReconcileScheduler(core.settings.queue.reconcile_interval_s)
    trimmer = ReconcileScheduler(core.settings.queue.trim_interval_s)
    pruner = ReconcileScheduler(core.settings.queue.outbox_prune_interval_s)
    log_event(_log, "worker_started", consumer=core.processor.owner,
              queue_mode=core.settings.queue.mode,
              visibility_timeout_s=core.settings.queue.visibility_timeout_s,
              lock_ttl_s=core.settings.queue.lock_ttl_s,
              outbox_enabled=getattr(core, "outbox", None) is not None,
              trim_enabled=core.settings.queue.trim_enabled)
    while not stop.is_set():
        if run_once(core, sleep=stop.wait, stopped=stop.is_set, sweeper=sweeper,
                    trimmer=trimmer, pruner=pruner) == 0:
            stop.wait(1.0)
    log_event(_log, "worker_stopped")


if __name__ == "__main__":
    main()
