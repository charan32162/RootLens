"""Transactional outbox dispatcher.

The incident row and the "this incident must be queued" intent are written in one database
transaction (see `IngestionService`), so a crash between persist and publish can no longer strand
an incident. This dispatcher moves committed outbox rows onto the reliable queue:

    claim (FOR UPDATE SKIP LOCKED + lease) -> publish -> mark DISPATCHED
                                              \\-> failure: attempts+1, backoff, FAILED after the cap

Publishing is at-least-once: a crash after the publish and before the mark re-publishes, which the
processor tolerates (processing is idempotent). A published row is never deleted before the
retention window, so operators can audit what was queued and when.

A claim is fenced by `claimed_by`: a worker whose lease expired cannot mark a row dispatched after
another worker took it over.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import timedelta

from rootlens.audit import AuditLogger
from rootlens.observability import MetricsRegistry, get_logger, log_event
from rootlens.ports import OutboxRecord, OutboxStore, ReliableQueue
from rootlens.runtime import Runtime

_log = get_logger("rootlens.outbox")


def _item(payload: dict) -> str | None:
    item = payload.get("item") or payload.get("incident_id")
    return None if item is None else str(item)


class OutboxDispatcher:
    def __init__(self, store: OutboxStore, work: ReliableQueue, runtime: Runtime, audit: AuditLogger, *,
                 owner: str, max_attempts: int = 10, base_delay_s: float = 2.0,
                 max_delay_s: float = 60.0, lease_s: float = 30.0,
                 jitter: Callable[[float, float], float] = random.uniform,
                 metrics: MetricsRegistry | None = None) -> None:
        self._store, self._work, self._rt = store, work, runtime
        self._audit, self._owner, self._metrics = audit, owner, metrics
        self._max_attempts = max(1, int(max_attempts))
        self._base_delay_s, self._max_delay_s = base_delay_s, max_delay_s
        self._lease_s = max(1.0, float(lease_s))
        self._jitter = jitter

    # ---- policy -----------------------------------------------------------------------------
    def backoff_s(self, attempts: int) -> float:
        """2s, 4s, 8s ... capped at 60s, +-20% jitter. `attempts` is the number already made."""
        delay = min(self._base_delay_s * (2 ** max(0, attempts - 1)), self._max_delay_s)
        return max(0.0, delay * self._jitter(0.8, 1.2))

    # ---- dispatch ---------------------------------------------------------------------------
    def dispatch(self, *, limit: int = 50, event_key: str | None = None) -> int:
        """Publish up to `limit` claimable rows. Returns the number published."""
        records = self._store.claim_outbox(self._owner, lease_s=self._lease_s, now=self._rt.now(),
                                           limit=limit, event_key=event_key)
        published = 0
        for record in records:
            if self._publish(record):
                published += 1
        self._gauge()
        return published

    def dispatch_event(self, event_key: str) -> bool:
        """Best-effort single-row attempt right after an ingest commit.

        Never raises: the request has already committed, and a post-commit publish failure must
        not turn a successful ingest into a 500. The worker tick retries from the outbox.
        """
        try:
            self.dispatch(limit=1, event_key=event_key)
            return True
        except Exception as exc:  # noqa: BLE001 - the committed row is the retry contract
            log_event(_log, "outbox_post_commit_dispatch_failed", event_key=event_key,
                      error=f"{type(exc).__name__}: {exc}"[:300])
            return False

    def _publish(self, record: OutboxRecord) -> bool:
        item = _item(record.payload)
        try:
            if item is None:
                raise ValueError("outbox payload has no item or incident_id")
            self._work.enqueue(record.topic, item)
        except Exception as exc:  # noqa: BLE001 - a queue outage must keep the row for retry
            self._on_failure(record, exc)
            return False
        try:
            marked = self._store.mark_outbox_dispatched(record.seq, self._owner, self._rt.now())
        except Exception as exc:  # noqa: BLE001 - published but unmarked: re-published later
            log_event(_log, "outbox_mark_failed", event_key=record.event_key,
                      error=f"{type(exc).__name__}: {exc}"[:300])
            return True
        if not marked:
            # Another worker owned the row by the time we finished; the publish above may be a
            # duplicate, which at-least-once delivery already tolerates.
            log_event(_log, "outbox_claim_lost", event_key=record.event_key)
            return True
        if self._metrics:
            self._metrics.inc("outbox_dispatched_total", topic=record.topic)
        log_event(_log, "outbox_dispatched", event_key=record.event_key, topic=record.topic,
                  attempts=record.attempts + 1)
        return True

    def _on_failure(self, record: OutboxRecord, exc: Exception) -> None:
        attempts = record.attempts + 1
        reason = f"{type(exc).__name__}: {exc}"[:300]
        log_event(_log, "outbox_dispatch_failed", event_key=record.event_key, attempts=attempts, error=reason)
        if self._metrics:
            self._metrics.inc("outbox_dispatch_failed_total", topic=record.topic)
        try:
            if attempts >= self._max_attempts:
                self._store.fail_outbox(record.seq, self._owner, attempts=attempts, error=reason)
                self._audit.record(actor="outbox", action="outbox_event_failed", outcome="error",
                                   resource_type="outbox_event", resource_id=record.event_key,
                                   details={"attempts": attempts, "topic": record.topic,
                                            "error": reason})
                if self._metrics:
                    self._metrics.inc("outbox_dead_lettered_total", topic=record.topic)
                log_event(_log, "outbox_event_failed", event_key=record.event_key, attempts=attempts)
                return
            available_at = self._rt.now() + timedelta(seconds=self.backoff_s(attempts))
            self._store.reschedule_outbox(record.seq, self._owner, attempts=attempts,
                                          available_at=available_at, error=reason)
        except Exception as store_exc:  # noqa: BLE001 - keep the row PENDING; the next tick retries
            log_event(_log, "outbox_failure_record_failed", event_key=record.event_key,
                      error=f"{type(store_exc).__name__}: {store_exc}"[:300])

    # ---- maintenance ------------------------------------------------------------------------
    def prune(self, *, retention_s: float = 604800.0, limit: int = 1000) -> int:
        """Delete DISPATCHED rows older than the retention window. Never touches PENDING/FAILED."""
        older_than = self._rt.now() - timedelta(seconds=max(0.0, retention_s))
        removed = self._store.prune_outbox(older_than, limit=limit)
        if removed:
            log_event(_log, "outbox_pruned", removed=removed)
        self._gauge()
        return removed

    def stats(self) -> dict[str, int]:
        return self._store.outbox_stats()

    def _gauge(self) -> None:
        if not self._metrics:
            return
        try:
            for status, count in self._store.outbox_stats().items():
                self._metrics.set_gauge("outbox_events", count, status=status)
        except Exception:  # noqa: BLE001 - metrics must never break dispatch
            pass
