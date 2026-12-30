"""In-memory implementations of the persistence, key-value, queue and audit ports.

They intentionally mimic database/Redis semantics: copies on read/write, optimistic concurrency,
TTL expiry (driven by the injected clock), atomic set-if-absent, token-owned locks.
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

from rootlens.enums import ApprovalStatus, IncidentState
from rootlens.errors import ConcurrencyError, DuplicateEventError, NotFoundError, ValidationError
from rootlens.models import (
    AgentRun,
    Approval,
    Event,
    Incident,
    Investigation,
    RemediationPlan,
    TimelineEntry,
    ToolCallRecord,
)
from rootlens.ports import Delivery, OutboxRecord
from rootlens.runtime import Clock


class _MemoryTransaction:
    """Buffers audit appends for one in-memory transaction so rollback also discards audit rows."""

    def __init__(self) -> None:
        self.audit_writes: list[tuple[InMemoryAuditSink, dict[str, Any]]] = []


_MEMORY_TX: ContextVar[_MemoryTransaction | None] = ContextVar("rootlens_memory_tx", default=None)


class InMemoryRepository:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._incidents: dict[str, Incident] = {}
        self._events: dict[str, Event] = {}
        self._timeline: dict[str, list[TimelineEntry]] = defaultdict(list)
        self._investigations: dict[str, dict[str, Investigation]] = defaultdict(dict)
        self._plans: dict[str, dict[str, RemediationPlan]] = defaultdict(dict)
        self._approvals: dict[str, Approval] = {}
        self._tool_calls: dict[str, list[ToolCallRecord]] = defaultdict(list)
        self._unscoped_tool_calls: list[ToolCallRecord] = []
        self._runs: dict[str, dict[str, AgentRun]] = defaultdict(dict)
        self._outbox: dict[int, dict[str, Any]] = {}
        self._outbox_seq = 0

    # unit of work ---------------------------------------------------------------------------
    def _snapshot(self) -> tuple[Any, ...]:
        return (
            copy.deepcopy(self._incidents), copy.deepcopy(self._events), copy.deepcopy(self._timeline),
            copy.deepcopy(self._investigations), copy.deepcopy(self._plans),
            copy.deepcopy(self._approvals), copy.deepcopy(self._tool_calls),
            copy.deepcopy(self._unscoped_tool_calls), copy.deepcopy(self._runs),
            copy.deepcopy(self._outbox), self._outbox_seq,
        )

    def _restore(self, snapshot: tuple[Any, ...]) -> None:
        (
            self._incidents, self._events, self._timeline, self._investigations, self._plans,
            self._approvals, self._tool_calls, self._unscoped_tool_calls, self._runs,
            self._outbox, self._outbox_seq,
        ) = snapshot

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One atomic in-memory unit of work with rollback, matching the SQL adapter contract.

        Nested calls join the outer transaction. Audit appends made by InMemoryAuditSink are
        buffered and committed or discarded together with the repository changes.
        """
        with self._lock:
            if _MEMORY_TX.get() is not None:
                yield
                return
            snapshot = self._snapshot()
            tx = _MemoryTransaction()
            token = _MEMORY_TX.set(tx)
            try:
                yield
            except BaseException:
                self._restore(snapshot)
                raise
            else:
                for sink, record in tx.audit_writes:
                    sink._commit_record(record)
            finally:
                _MEMORY_TX.reset(token)

    # transactional outbox -------------------------------------------------------------------
    def add_outbox_event(self, *, id: str, event_key: str, topic: str, payload: dict[str, Any],
                         created_at: datetime) -> None:
        with self._lock:
            if any(r["event_key"] == event_key for r in self._outbox.values()):
                return                                   # UNIQUE(event_key): already queued
            self._outbox_seq += 1
            self._outbox[self._outbox_seq] = {
                "seq": self._outbox_seq, "id": id, "event_key": event_key, "topic": topic,
                "payload": copy.deepcopy(payload), "status": "PENDING", "attempts": 0,
                "available_at": created_at, "created_at": created_at, "dispatched_at": None,
                "claimed_by": None, "claimed_until": None, "last_error": None,
            }

    def reopen_outbox_event(self, event_key: str, at: datetime) -> bool:
        with self._lock:
            for row in self._outbox.values():
                if row["event_key"] == event_key and row["status"] == "FAILED":
                    row.update(status="PENDING", attempts=0, available_at=at, last_error=None,
                               claimed_by=None, claimed_until=None)
                    return True
            return False

    def claim_outbox(self, owner: str, *, lease_s: float, now: datetime, limit: int = 50,
                     event_key: str | None = None) -> list[OutboxRecord]:
        deadline = now + timedelta(seconds=max(1.0, lease_s))
        claimed: list[OutboxRecord] = []
        with self._lock:
            for seq in sorted(self._outbox):
                row = self._outbox[seq]
                if len(claimed) >= max(1, limit):
                    break
                if row["status"] != "PENDING" or row["available_at"] > now:
                    continue
                if row["claimed_until"] is not None and row["claimed_until"] > now:
                    continue
                if event_key is not None and row["event_key"] != event_key:
                    continue
                row["claimed_by"], row["claimed_until"] = owner, deadline
                claimed.append(OutboxRecord(seq=row["seq"], id=row["id"], event_key=row["event_key"],
                                            topic=row["topic"], payload=copy.deepcopy(row["payload"]),
                                            attempts=row["attempts"], created_at=row["created_at"]))
        return claimed

    def _owned(self, seq: int, owner: str) -> dict[str, Any] | None:
        row = self._outbox.get(seq)
        return row if row is not None and row["claimed_by"] == owner else None

    def mark_outbox_dispatched(self, seq: int, owner: str, at: datetime) -> bool:
        with self._lock:
            row = self._owned(seq, owner)
            if row is None or row["status"] != "PENDING":
                return False
            row.update(status="DISPATCHED", dispatched_at=at, claimed_by=None, claimed_until=None,
                       last_error=None)
            return True

    def reschedule_outbox(self, seq: int, owner: str, *, attempts: int, available_at: datetime,
                          error: str) -> bool:
        with self._lock:
            row = self._owned(seq, owner)
            if row is None:
                return False
            row.update(attempts=attempts, available_at=available_at, last_error=error[:2000],
                       claimed_by=None, claimed_until=None)
            return True

    def fail_outbox(self, seq: int, owner: str, *, attempts: int, error: str) -> bool:
        with self._lock:
            row = self._owned(seq, owner)
            if row is None:
                return False
            row.update(status="FAILED", attempts=attempts, last_error=error[:2000],
                       claimed_by=None, claimed_until=None)
            return True

    def prune_outbox(self, older_than: datetime, limit: int = 1000) -> int:
        removed = 0
        with self._lock:
            for seq in sorted(self._outbox):
                row = self._outbox[seq]
                if removed >= limit:
                    break
                if row["status"] == "DISPATCHED" and (row["dispatched_at"] or row["created_at"]) < older_than:
                    del self._outbox[seq]
                    removed += 1
        return removed

    def outbox_stats(self) -> dict[str, int]:
        with self._lock:
            stats = {"PENDING": 0, "DISPATCHED": 0, "FAILED": 0}
            for row in self._outbox.values():
                stats[row["status"]] = stats.get(row["status"], 0) + 1
            return stats

    # incidents -----------------------------------------------------------------------------
    def create_incident(self, incident: Incident) -> None:
        with self._lock:
            if incident.id in self._incidents:
                raise ValidationError("incident already exists", incident_id=incident.id)
            self._incidents[incident.id] = copy.deepcopy(incident)

    def update_incident(self, incident: Incident) -> None:
        with self._lock:
            stored = self._incidents.get(incident.id)
            if stored is None:
                raise NotFoundError("incident not found", incident_id=incident.id)
            if stored.version != incident.version:
                raise ConcurrencyError("stale incident version", incident_id=incident.id,
                                       expected=stored.version, got=incident.version)
            incident.version += 1
            self._incidents[incident.id] = copy.deepcopy(incident)

    def get_incident(self, incident_id: str) -> Incident:
        with self._lock:
            if incident_id not in self._incidents:
                raise NotFoundError("incident not found", incident_id=incident_id)
            return copy.deepcopy(self._incidents[incident_id])

    def list_incidents(self, states: set[IncidentState] | None = None) -> list[Incident]:
        with self._lock:
            items = [i for i in self._incidents.values() if states is None or i.state in states]
            return [copy.deepcopy(i) for i in sorted(items, key=lambda i: (i.created_at, i.id))]

    # events --------------------------------------------------------------------------------
    def add_event(self, event: Event) -> None:
        with self._lock:
            if any(existing.event_key == event.event_key for existing in self._events.values()):
                raise DuplicateEventError("event already exists", event_key=event.event_key)
            self._events[event.id] = copy.deepcopy(event)

    def event_by_key(self, event_key: str) -> Event | None:
        with self._lock:
            for existing in self._events.values():
                if existing.event_key == event_key:
                    return copy.deepcopy(existing)
            return None

    def link_event(self, event_id: str, incident_id: str) -> None:
        with self._lock:
            if event_id not in self._events:
                raise NotFoundError("event not found", event_id=event_id)
            self._events[event_id].incident_id = incident_id

    def get_event(self, event_id: str) -> Event:
        with self._lock:
            if event_id not in self._events:
                raise NotFoundError("event not found", event_id=event_id)
            return copy.deepcopy(self._events[event_id])

    def events_for_incident(self, incident_id: str) -> list[Event]:
        with self._lock:
            items = [e for e in self._events.values() if e.incident_id == incident_id]
            return [copy.deepcopy(e) for e in sorted(items, key=lambda e: (e.timestamp, e.id))]

    def event_types_by_incident(self, incident_ids: list[str]) -> dict[str, set[str]]:
        wanted = set(incident_ids)
        out: dict[str, set[str]] = {}
        with self._lock:
            for existing in self._events.values():
                if existing.incident_id in wanted:
                    out.setdefault(existing.incident_id, set()).add(existing.event_type)
        return out

    def recent_context_events(self, since: datetime, until: datetime) -> list[Event]:
        with self._lock:
            items = [e for e in self._events.values()
                     if e.incident_id is None and since <= e.timestamp <= until]
            return [copy.deepcopy(e) for e in sorted(items, key=lambda e: (e.timestamp, e.id))]

    # timeline & children ---------------------------------------------------------------------
    def append_timeline(self, entry: TimelineEntry) -> None:
        with self._lock:
            self._timeline[entry.incident_id].append(copy.deepcopy(entry))

    def timeline(self, incident_id: str) -> list[TimelineEntry]:
        with self._lock:
            return [copy.deepcopy(e) for e in self._timeline.get(incident_id, [])]

    def save_investigation(self, inv: Investigation) -> None:
        with self._lock:
            self._investigations[inv.incident_id][inv.id] = copy.deepcopy(inv)

    def investigations(self, incident_id: str) -> list[Investigation]:
        with self._lock:
            return [copy.deepcopy(i) for i in sorted(self._investigations.get(incident_id, {}).values(),
                                                     key=lambda i: i.round)]

    def save_plan(self, plan: RemediationPlan) -> None:
        with self._lock:
            self._plans[plan.incident_id][plan.id] = copy.deepcopy(plan)

    def plans(self, incident_id: str) -> list[RemediationPlan]:
        with self._lock:
            return [copy.deepcopy(p) for p in sorted(self._plans.get(incident_id, {}).values(),
                                                     key=lambda p: (p.attempt, p.created_at))]

    def save_approval(self, approval: Approval) -> None:
        with self._lock:
            self._approvals[approval.id] = copy.deepcopy(approval)

    def transition_approval(self, approval_id: str, *, expected: ApprovalStatus, status: ApprovalStatus,
                            decided_by: str | None = None, decided_at: datetime | None = None,
                            comment: str | None = None) -> bool:
        """Atomic conditional transition; mirrors the single SQL UPDATE."""
        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise NotFoundError("approval not found", approval_id=approval_id)
            if approval.status != expected:
                return False
            approval.status = status
            if decided_by is not None:
                approval.decided_by = decided_by
            if decided_at is not None:
                approval.decided_at = decided_at
            if comment is not None:
                approval.comment = comment
            return True

    def get_approval(self, approval_id: str) -> Approval:
        with self._lock:
            if approval_id not in self._approvals:
                raise NotFoundError("approval not found", approval_id=approval_id)
            return copy.deepcopy(self._approvals[approval_id])

    def approvals(self, incident_id: str) -> list[Approval]:
        with self._lock:
            items = [a for a in self._approvals.values() if a.incident_id == incident_id]
            return [copy.deepcopy(a) for a in sorted(items, key=lambda a: (a.requested_at, a.id))]

    def add_tool_call(self, record: ToolCallRecord) -> None:
        with self._lock:
            if record.incident_id:
                self._tool_calls[record.incident_id].append(copy.deepcopy(record))
            else:
                self._unscoped_tool_calls.append(copy.deepcopy(record))

    def tool_calls(self, incident_id: str) -> list[ToolCallRecord]:
        with self._lock:
            return [copy.deepcopy(r) for r in self._tool_calls.get(incident_id, [])]

    def consume_approval(self, approval_id: str, at: datetime) -> bool:
        """Atomic APPROVED -> CONSUMED; mirrors the single UPDATE used by the SQL adapter."""
        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise NotFoundError("approval not found", approval_id=approval_id)
            if approval.status != ApprovalStatus.APPROVED:
                return False
            approval.status = ApprovalStatus.CONSUMED
            approval.consumed_at = at
            return True

    def save_agent_run(self, run: AgentRun) -> None:
        with self._lock:
            self._runs[run.incident_id][run.id] = copy.deepcopy(run)

    def agent_runs(self, incident_id: str) -> list[AgentRun]:
        with self._lock:
            return [copy.deepcopy(r) for r in sorted(self._runs.get(incident_id, {}).values(),
                                                     key=lambda r: r.started_at)]


class InMemoryKeyValueStore:
    """Redis-like key-value store with TTL driven by the injected clock.

    Locks are the exception: their TTL is wall-clock, exactly like a Redis key expiry, so a lease
    does not silently expire because the simulated clock fast-forwarded during a workflow.
    """

    def __init__(self, clock: Clock, *, lock_clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock_clock = lock_clock
        self._data: dict[str, tuple[str, datetime | None]] = {}
        self._locks: dict[str, tuple[str, float]] = {}
        self._lock = threading.RLock()

    def _live(self, key: str) -> tuple[str, datetime | None] | None:
        item = self._data.get(key)
        if item is None:
            return None
        if item[1] is not None and item[1] <= self._clock.now():
            del self._data[key]
            return None
        return item

    def _expiry(self, ttl_s: float | None) -> datetime | None:
        return None if ttl_s is None else self._clock.now() + timedelta(seconds=ttl_s)

    def set_nx(self, key: str, value: str, ttl_s: float) -> bool:
        with self._lock:
            if self._live(key) is not None:
                return False
            self._data[key] = (value, self._expiry(ttl_s))
            return True

    def get(self, key: str) -> str | None:
        with self._lock:
            item = self._live(key)
            return None if item is None else item[0]

    def set(self, key: str, value: str, ttl_s: float | None = None) -> None:
        with self._lock:
            self._data[key] = (value, self._expiry(ttl_s))

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def incr(self, key: str, ttl_s: float | None = None) -> int:
        with self._lock:
            item = self._live(key)
            if item is None:
                self._data[key] = ("1", self._expiry(ttl_s))
                return 1
            value = int(item[0]) + 1
            self._data[key] = (str(value), item[1])
            return value

    def _live_lock(self, name: str) -> tuple[str, float] | None:
        item = self._locks.get(name)
        if item is None:
            return None
        if item[1] <= self._lock_clock():
            del self._locks[name]
            return None
        return item

    def acquire_lock(self, name: str, ttl_s: float, *, owner: str | None = None) -> str | None:
        # A monotonic epoch per acquisition makes tokens from different acquisitions unique, so a
        # stale holder can never renew or release the lock of the worker that took over.
        with self._lock:
            if self._live_lock(name) is not None:
                return None
            epoch = self.incr(f"lockseq:{name}")
            token = f"{owner or 'anonymous'}:{epoch}" if owner else uuid.uuid4().hex
            self._locks[name] = (token, self._lock_clock() + max(0.001, ttl_s))
            return token

    def renew_lock(self, name: str, token: str, ttl_s: float) -> bool:
        with self._lock:
            item = self._live_lock(name)
            if item is None or item[0] != token:
                return False
            self._locks[name] = (token, self._lock_clock() + max(0.001, ttl_s))
            return True

    def lock_token(self, name: str) -> str | None:
        with self._lock:
            item = self._live_lock(name)
            return None if item is None else item[0]

    def release_lock(self, name: str, token: str) -> bool:
        with self._lock:
            item = self._live_lock(name)
            if item is not None and item[0] == token:   # only the owner may release
                del self._locks[name]
                return True
            return False

    def break_lock(self, name: str) -> bool:
        """Force-release a lock. Administrative/test only: incident processing never calls it."""
        with self._lock:
            return self._locks.pop(name, None) is not None


class InMemoryQueue:
    """FIFO queue that also implements reliable delivery, matching the Redis adapters.

    `dequeue` is the raw list pop used for simulation commands and dead letters. `claim` keeps an
    item pending until `ack`; `recover` re-delivers pending items after a visibility timeout; and
    `schedule_retry`/`promote_due` implement delayed retries. Duplicate delivery is expected.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._queues: dict[str, deque[tuple[str, int]]] = defaultdict(deque)
        self._pending: dict[str, tuple[str, str, float, int]] = {}      # id -> (queue, item, claimed_at, attempts)
        self._retries: dict[str, tuple[float, str, str, int]] = {}      # member -> (due, queue, item, attempts)
        self._now = now
        self._seq = 0
        self._lock = threading.RLock()

    def _new_id(self) -> str:
        self._seq += 1
        return f"{self._seq}-0"

    def enqueue(self, queue: str, item: str) -> str:
        with self._lock:
            self._queues[queue].append((item, 0))
            return self._new_id()

    def dequeue(self, queue: str) -> str | None:
        with self._lock:
            q = self._queues[queue]
            return q.popleft()[0] if q else None

    def claim(self, queue: str, consumer: str, *, count: int = 1, block_ms: int = 0) -> list[Delivery]:
        out: list[Delivery] = []
        with self._lock:
            q = self._queues[queue]
            while q and len(out) < max(1, count):
                item, made = q.popleft()
                delivery_id = self._new_id()
                self._pending[delivery_id] = (queue, item, self._now(), made + 1)
                out.append(Delivery(queue, delivery_id, item, made + 1))
        return out

    def ack(self, queue: str, *delivery_ids: str) -> int:
        with self._lock:
            acked = 0
            for delivery_id in delivery_ids:
                pending = self._pending.get(delivery_id)
                if pending is not None and pending[0] == queue:
                    del self._pending[delivery_id]
                    acked += 1
            return acked

    def schedule_retry(self, queue: str, item: str, *, attempts: int, delay_s: float) -> None:
        with self._lock:
            self._retries[f"{queue}\x00{item}"] = (self._now() + max(0.0, delay_s), queue, item, int(attempts))

    def promote_due(self, queue: str) -> int:
        promoted = 0
        with self._lock:
            for member, (due, q, item, attempts) in list(self._retries.items()):
                if q == queue and due <= self._now():
                    self._queues[q].append((item, attempts))
                    del self._retries[member]
                    promoted += 1
        return promoted

    def recover(self, queue: str, consumer: str, *, min_idle_ms: int, count: int = 100) -> list[Delivery]:
        cutoff = self._now() - max(0, min_idle_ms) / 1000.0
        out: list[Delivery] = []
        with self._lock:
            for delivery_id, (q, item, claimed_at, attempts) in list(self._pending.items()):
                if q != queue or claimed_at > cutoff or len(out) >= count:
                    continue
                self._pending[delivery_id] = (q, item, self._now(), attempts + 1)
                out.append(Delivery(queue, delivery_id, item, attempts + 1))   # redelivery is a new attempt
        return out

    def size(self, queue: str) -> int:
        with self._lock:
            pending = sum(1 for q, _item, _at, _n in self._pending.values() if q == queue)
            retries = sum(1 for _due, q, _item, _n in self._retries.values() if q == queue)
            return len(self._queues[queue]) + pending + retries

    def trim(self, queue: str, *, keep_min: int = 1000, max_age_s: float = 86400.0) -> int:
        """Mirror the Redis retention rule: only trim undelivered entries, never below keep_min.

        The in-memory queue keeps no entry timestamps, so the age bound is applied by the Redis
        adapter only; the pending/keep_min safeguards are identical.
        """
        with self._lock:
            if any(q == queue for q, _item, _at, _n in self._pending.values()):
                return 0                                     # settled boundary unprovable while pending
            if any(q == queue for _due, q, _item, _n in self._retries.values()):
                return 0
            q = self._queues[queue]
            removable = max(0, len(q) - max(0, keep_min))
            for _ in range(removable):
                q.popleft()
            return removable


class InMemoryAuditSink:
    def __init__(self) -> None:
        self._records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def append(self, record: dict[str, Any]) -> None:
        with self._lock:
            tx = _MEMORY_TX.get()
            if tx is not None:
                tx.audit_writes.append((self, copy.deepcopy(record)))
                return
            self._records.append(copy.deepcopy(record))

    def _commit_record(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._records.append(copy.deepcopy(record))

    def _visible_records(self) -> list[dict[str, Any]]:
        records = list(self._records)
        tx = _MEMORY_TX.get()
        if tx is not None:
            records.extend(copy.deepcopy(r) for sink, r in tx.audit_writes if sink is self)
        return records

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._visible_records())

    def last_hash(self) -> str:
        with self._lock:
            records = self._visible_records()
            return records[-1]["hash"] if records else "0" * 64
