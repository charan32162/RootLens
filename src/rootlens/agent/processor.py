"""Queue-driven incident processor: reliable delivery, per-incident locking, retries, dead-letter queue.

Delivery contract (at-least-once, never exactly-once):
- `process_delivery` acknowledges a message only after the incident run finished, or after a
  *permanent* failure has been recorded (retry scheduled or dead-lettered). A message whose incident
  lock is held by another worker is left pending rather than acknowledged, because no work was done.
- A transient PostgreSQL/Redis outage leaves the message pending; the queue re-delivers it after
  the visibility timeout. The incident is never marked FAILED for an outage.
- An unacknowledged message is recovered by `recover_pending`; duplicates are expected and are
  harmless because processing is idempotent (see docs/MESSAGE_IDEMPOTENCY.md).
"""

from __future__ import annotations

import os
import random
import socket
import sys
import uuid
from collections.abc import Callable

from rootlens.agent.fencing import IncidentLease, fenced
from rootlens.agent.workflow import IncidentWorkflow, RunOutcome
from rootlens.audit import AuditLogger
from rootlens.config import Settings
from rootlens.enums import IncidentState
from rootlens.errors import InvalidTransitionError, LockLostError, NotFoundError
from rootlens.ingestion import QUEUE_INCIDENTS
from rootlens.observability import MetricsRegistry, get_logger, log_event
from rootlens.ports import Delivery, KeyValueStore, ReliableQueue, Repository
from rootlens.resilience import DeadLetterQueue, is_transient_infra_error
from rootlens.runtime import Runtime
from rootlens.state_machine import IncidentStateMachine

_log = get_logger("rootlens.processor")
# The lease is renewed by a heartbeat for the whole run, so the TTL only has to survive one missed
# beat, not the entire (possibly multi-minute) workflow. 60s is the Stage 4 default.
LOCK_TTL_S = 60.0


def consumer_id() -> str:
    """Distinct per process, stable for its lifetime: the stream consumer-group member name."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class IncidentProcessor:
    def __init__(self, repo: Repository, kv: KeyValueStore, work: ReliableQueue, dlq: DeadLetterQueue,
                 workflow: IncidentWorkflow, runtime: Runtime, audit: AuditLogger, settings: Settings,
                 metrics: MetricsRegistry | None = None, *, consumer: str | None = None,
                 visibility_timeout_s: float = 60.0, retry_base_s: float = 5.0, retry_max_s: float = 60.0,
                 jitter: Callable[[float, float], float] = random.uniform,
                 lock_ttl_s: float = LOCK_TTL_S, lock_renew_s: float | None = None) -> None:
        self._repo, self._kv, self._work, self._dlq = repo, kv, work, dlq
        self._wf, self._rt, self._audit, self._settings, self._metrics = workflow, runtime, audit, settings, metrics
        self._sm = IncidentStateMachine(repo, runtime, audit, metrics)
        self._consumer = consumer or consumer_id()
        self._visibility_ms = max(0, int(visibility_timeout_s * 1000))
        self._retry_base_s, self._retry_max_s = retry_base_s, retry_max_s
        self._jitter = jitter
        self._lock_ttl_s = max(1.0, float(lock_ttl_s))
        self._lock_renew_s = lock_renew_s

    @property
    def owner(self) -> str:
        """This process's fenced identity: used for incident leases and outbox claims."""
        return self._consumer

    # ---- one incident ----------------------------------------------------------------------
    def process_incident(self, incident_id: str, *, attempts: int | None = None,
                         takeover: bool = False) -> RunOutcome | None:
        """Process one incident under an exclusive lock. Returns None if another worker holds it."""
        return self._run_incident(incident_id, attempts=attempts, takeover=takeover)[0]

    def _run_incident(self, incident_id: str, *, attempts: int | None = None,
                      takeover: bool = False) -> tuple[RunOutcome | None, bool]:
        """Process one incident under a fenced, renewable lease.

        The returned flag says the lease was held elsewhere (nothing happened), so the delivery must
        stay pending rather than be acknowledged.

        `takeover` no longer breaks a live lock: a recovered delivery waits for the dead worker's
        lease to expire. Force-breaking could steal the lock from a worker that is merely slow, which
        is exactly the split-brain that fencing exists to prevent.
        """
        lease = IncidentLease(self._kv, f"incident:{incident_id}", self._consumer, self._lock_ttl_s,
                              renew_interval_s=self._lock_renew_s)
        if not lease.acquire():
            if self._metrics:
                self._metrics.inc("incident_duplicate_processing_prevented_total")
            if takeover:
                log_event(_log, "incident_lease_deferred", incident_id=incident_id,
                          reason="previous owner's lease is still live")
            return None, True
        try:
            with fenced(lease.guard):
                outcome = self._wf.run(incident_id)
            self._kv.delete(f"retries:{incident_id}")
            return outcome, False
        except LockLostError:
            # We lost the lease mid-run: another worker owns the incident now. Do not record a
            # failure and do not write anything; the delivery is retried by its new owner.
            log_event(_log, "incident_lease_lost", incident_id=incident_id, lease=lease.token)
            if self._metrics:
                self._metrics.inc("incident_lease_lost_total")
            return None, True
        except Exception as exc:  # noqa: BLE001 - last-resort boundary: never lose an incident
            if is_transient_infra_error(exc):
                raise                                  # an outage is not an incident failure: back off instead
            return self._on_failure(incident_id, exc, attempts=attempts), False
        finally:
            try:
                lease.release()
            except Exception as release_exc:  # noqa: BLE001 - cleanup must not hide the real failure
                if sys.exc_info()[0] is None:
                    raise                              # nothing else in flight: surface the cleanup failure
                log_event(_log, "incident_lock_release_failed", incident_id=incident_id,
                          error=f"{type(release_exc).__name__}: {release_exc}"[:300])

    def backoff_s(self, attempts: int) -> float:
        """Exponential with full jitter, capped: 5s, 10s, 20s, 40s, 60s... (+-20%)."""
        delay = min(self._retry_base_s * (2 ** max(0, attempts - 1)), self._retry_max_s)
        return max(0.0, delay * self._jitter(0.8, 1.2))

    def _on_failure(self, incident_id: str, exc: Exception,
                    attempts: int | None = None) -> RunOutcome | None:
        counter = self._kv.incr(f"retries:{incident_id}", ttl_s=3600)
        tries = max(int(attempts or 0), counter)
        log_event(_log, "incident_processing_error", incident_id=incident_id, attempt=tries,
                  deliveries=attempts, error=f"{type(exc).__name__}: {exc}")
        self._audit.record(actor="processor", action="processing_error", outcome="error", incident_id=incident_id,
                           details={"attempt": tries, "deliveries": attempts,
                                    "error": f"{type(exc).__name__}: {exc}"[:300]})
        permanent = isinstance(exc, InvalidTransitionError)      # a logic error will not fix itself on retry
        if not permanent and tries < self._settings.limits.max_retries:
            delay = self.backoff_s(tries)
            self._work.schedule_retry(QUEUE_INCIDENTS, incident_id, attempts=tries, delay_s=delay)
            log_event(_log, "incident_retry_scheduled", incident_id=incident_id, attempt=tries,
                      delay_s=round(delay, 3))
            if self._metrics:
                self._metrics.inc("incident_retries_scheduled_total")
            return None
        self._dead_letter(incident_id, exc, tries)
        return RunOutcome(incident_id, IncidentState.FAILED, "FAILED", 0)

    def _dead_letter(self, incident_id: str, exc: Exception, tries: int) -> None:
        reason = f"{type(exc).__name__}: {exc}"[:300]
        self._dlq.push(incident_id, reason, tries, self._rt.now())
        self._audit.record(actor="processor", action="incident_dead_lettered", outcome="error",
                           resource_type="incident", resource_id=incident_id, incident_id=incident_id,
                           details={"attempts": tries, "reason": reason})
        log_event(_log, "incident_dead_lettered", incident_id=incident_id, attempts=tries, reason=reason)
        if self._metrics:
            self._metrics.inc("incidents_dead_lettered_total")
        try:
            inc = self._repo.get_incident(incident_id)
        except NotFoundError:
            # The message can outlive its row (a rolled-back creation); keep the dead letter, skip the state.
            inc = None
        if inc is not None and not inc.is_terminal:
            inc.escalation_reason = f"processing failed after {tries} attempts: {type(exc).__name__}"
            self._sm.transition(inc, IncidentState.FAILED, reason=inc.escalation_reason, actor="processor")

    # ---- delivery --------------------------------------------------------------------------
    def process_delivery(self, delivery: Delivery, *, recovered: bool = False) -> RunOutcome | None:
        """Process one claimed message and acknowledge it only when the work was actually done."""
        try:
            outcome, busy = self._run_incident(delivery.item, attempts=delivery.attempts, takeover=recovered)
        except Exception as exc:  # noqa: BLE001 - transient outages keep the message pending
            if is_transient_infra_error(exc):
                log_event(_log, "delivery_deferred", incident_id=delivery.item,
                          delivery_id=delivery.id, attempts=delivery.attempts,
                          error=f"{type(exc).__name__}: {exc}"[:300])
                return None
            raise
        if busy:
            # Another worker holds the incident lock. Acknowledging here would consume the message
            # without doing the work; leave it pending so it is delivered again.
            log_event(_log, "delivery_deferred_locked", incident_id=delivery.item,
                      delivery_id=delivery.id, attempts=delivery.attempts)
            return None
        self._work.ack(QUEUE_INCIDENTS, delivery.id)
        if self._metrics:
            self._metrics.inc("incident_deliveries_acked_total")
        return outcome

    def process_next(self) -> RunOutcome | None:
        deliveries = self._work.claim(QUEUE_INCIDENTS, self._consumer, count=1)
        return None if not deliveries else self.process_delivery(deliveries[0])

    def process_all(self, limit: int = 100) -> list[RunOutcome]:
        out: list[RunOutcome] = []
        for delivery in self._work.claim(QUEUE_INCIDENTS, self._consumer, count=limit):
            result = self.process_delivery(delivery)
            if result is not None:
                out.append(result)
        return out

    def recover_pending(self, *, limit: int = 100) -> list[RunOutcome]:
        """Promote due retries, then re-claim messages abandoned by a crashed or stopped worker."""
        self._work.promote_due(QUEUE_INCIDENTS)
        out: list[RunOutcome] = []
        for delivery in self._work.recover(QUEUE_INCIDENTS, self._consumer,
                                           min_idle_ms=self._visibility_ms, count=limit):
            if self._metrics:
                self._metrics.inc("incident_deliveries_recovered_total")
            log_event(_log, "delivery_recovered", incident_id=delivery.item,
                      delivery_id=delivery.id, attempts=delivery.attempts)
            result = self.process_delivery(delivery, recovered=True)
            if result is not None:
                out.append(result)
        return out

    # ---- sweepers --------------------------------------------------------------------------
    def resume_waiting(self) -> list[RunOutcome]:
        """Sweeper (run periodically): resume incidents waiting for approval whose decision arrived while another
        worker held the lock, and escalate those whose approval expired."""
        out: list[RunOutcome] = []
        for inc in self._repo.list_incidents({IncidentState.WAITING_FOR_APPROVAL}):
            res = self.process_incident(inc.id)
            if res is not None:
                out.append(res)
        return out

    def reconcile(self, stale_after_s: float = 30.0) -> list[RunOutcome]:
        """Safety net independent of the queue: re-run open incidents (not waiting for a human) that have not
        progressed for `stale_after_s`, e.g. because a message was lost before enqueue or a worker died.
        The per-incident lock makes this safe to run from every worker."""
        now, out = self._rt.now(), []
        for inc in self._repo.list_incidents():
            if inc.is_terminal or inc.state == IncidentState.WAITING_FOR_APPROVAL:
                continue
            if (now - inc.updated_at).total_seconds() >= stale_after_s:
                res = self.process_incident(inc.id)
                if res is not None:
                    out.append(res)
        return out
