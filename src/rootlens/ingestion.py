"""Event ingestion: strict validation, idempotency, correlation, incident creation, enqueueing."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from rootlens.audit import AuditLogger
from rootlens.config import Settings
from rootlens.correlation import CorrelationDecision, CorrelationEngine
from rootlens.enums import EventType, IncidentState, Severity
from rootlens.errors import ConcurrencyError, DuplicateEventError, ValidationError
from rootlens.models import SERVICE_NAME_RE, Event, Incident, TimelineEntry, canonical_json
from rootlens.observability import MetricsRegistry
from rootlens.ports import KeyValueStore, OutboxStore, ReliableQueue, Repository, UnitOfWork
from rootlens.runtime import Runtime
from rootlens.state_machine import TERMINAL

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rootlens.agent.outbox import OutboxDispatcher

QUEUE_INCIDENTS = "incidents"
MAX_METADATA_KEYS = 25
MAX_STRING = 500
_FUTURE_SKEW = timedelta(minutes=5)


def outbox_key(incident_id: str) -> str:
    """One queue intent per incident: the unique key that makes enqueueing idempotent."""
    return f"incident:{incident_id}:queued"


@dataclass
class IngestResult:
    status: str                       # created | correlated | context | duplicate
    event_id: str | None = None
    incident_id: str | None = None
    decision: CorrelationDecision | None = None


def parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str):
        try:
            ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError("timestamp is not ISO-8601", field="timestamp") from exc
    else:
        raise ValidationError("timestamp must be an ISO-8601 string", field="timestamp")
    if ts.tzinfo is None:
        raise ValidationError("timestamp must include a timezone offset", field="timestamp")
    return ts.astimezone(UTC)


def validate_metadata(meta: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(meta, dict):
        return ["metadata must be an object"]
    if len(meta) > MAX_METADATA_KEYS:
        errors.append(f"metadata has more than {MAX_METADATA_KEYS} keys")
    for key, value in meta.items():
        if not isinstance(key, str) or not key or len(key) > 64:
            errors.append("metadata keys must be non-empty strings <= 64 chars")
            continue
        items = value if isinstance(value, list) else [value]
        if isinstance(value, list) and len(value) > 20:
            errors.append(f"metadata.{key}: list longer than 20")
        for item in items:
            if isinstance(item, (dict, list, set, tuple)):
                errors.append(f"metadata.{key}: nested structures are not allowed")
            elif isinstance(item, str) and len(item) > MAX_STRING:
                errors.append(f"metadata.{key}: string longer than {MAX_STRING} chars")
            elif item is not None and not isinstance(item, (str, int, float, bool)):
                errors.append(f"metadata.{key}: unsupported type {type(item).__name__}")
    return errors


class IngestionService:
    def __init__(self, repo: Repository, kv: KeyValueStore, work: ReliableQueue, runtime: Runtime,
                 audit: AuditLogger, correlator: CorrelationEngine, settings: Settings,
                 metrics: MetricsRegistry | None = None, *, uow: UnitOfWork | None = None,
                 outbox: OutboxStore | None = None, dispatcher: OutboxDispatcher | None = None) -> None:
        self._repo, self._kv, self._work = repo, kv, work
        self._rt, self._audit, self._corr = runtime, audit, correlator
        self._settings, self._metrics = settings, metrics
        self._uow: UnitOfWork = (uow if uow is not None
                                 else _NoUnitOfWork() if outbox is None
                                 else cast(UnitOfWork, repo))
        self._outbox, self._dispatcher = outbox, dispatcher
        self._local_lock = threading.Lock()

    # validation ------------------------------------------------------------------------------
    def parse(self, raw: dict[str, Any]) -> Event:
        errors: list[str] = []
        if not isinstance(raw, dict):
            raise ValidationError("event must be a JSON object", errors=["event must be a JSON object"])
        unknown = set(raw) - {"source", "event_type", "severity", "timestamp", "metadata", "event_id"}
        if unknown:
            errors.append(f"unknown fields: {sorted(unknown)}")
        source = raw.get("source")
        if not isinstance(source, str) or not SERVICE_NAME_RE.match(source):
            errors.append("source must match ^[a-z][a-z0-9-]{1,40}$")
        etype = raw.get("event_type")
        if etype not in {e.value for e in EventType}:
            errors.append(f"event_type must be one of {sorted(e.value for e in EventType)}")
        try:
            severity = Severity.parse(raw.get("severity"))
        except ValueError:
            severity = Severity.INFO
            errors.append("severity must be one of info|low|medium|high|critical")
        ts = None
        try:
            ts = parse_timestamp(raw.get("timestamp"))
            if ts > self._rt.now() + _FUTURE_SKEW:
                errors.append("timestamp is in the future")
        except ValidationError as exc:
            errors.append(exc.message)
        meta = raw.get("metadata", {})
        errors += validate_metadata(meta)
        event_id = raw.get("event_id")
        if event_id is not None and (not isinstance(event_id, str) or not 1 <= len(event_id) <= 128):
            errors.append("event_id must be a string of 1-128 chars")
        if errors:
            raise ValidationError("invalid event", errors=errors)
        assert ts is not None and isinstance(source, str) and isinstance(etype, str)
        key = event_id or hashlib.sha256(
            canonical_json({"s": source, "t": etype, "ts": ts.isoformat(), "m": meta}).encode()).hexdigest()
        return Event(id=self._rt.new_id("evt"), source=source, event_type=etype, severity=severity,
                     timestamp=ts, received_at=self._rt.now(), event_key=key, metadata=dict(meta))

    @staticmethod
    def is_context_only(event: Event) -> bool:
        return event.severity == Severity.INFO or (
            event.event_type == EventType.DEPLOYMENT_COMPLETED.value and event.severity <= Severity.LOW)

    # ingestion -------------------------------------------------------------------------------
    def ingest(self, raw: dict[str, Any], *, actor: str = "ingest-api", force_new: bool = False) -> IngestResult:
        try:
            event = self.parse(raw)
        except ValidationError as exc:
            self._count("events_rejected_total")
            self._audit.record(actor=actor, action="event_rejected", outcome="invalid",
                               details={"errors": exc.details.get("errors", [])})
            raise
        ttl = self._settings.dedupe_ttl_s
        if not self._kv.set_nx(f"event:{event.event_key}", json.dumps({"event_id": event.id}), ttl):
            self._count("events_duplicate_total")
            prior = json.loads(self._kv.get(f"event:{event.event_key}") or "{}")
            # Re-assert the queue intent: a duplicate is what a producer sends after a timeout, and
            # the original enqueue may have been the step that was lost. Idempotent by event_key.
            self._requeue(prior.get("incident_id"))
            self._audit.record(actor=actor, action="event_duplicate", outcome="ignored",
                               details={"event_key": event.event_key})
            return IngestResult("duplicate", prior.get("event_id"), prior.get("incident_id"))
        try:
            return self._store_and_route(event, force_new, actor, ttl)
        except DuplicateEventError:
            # The Redis dedupe key was lost or expired, but the database still holds the event.
            # Degrade to the same idempotent answer instead of surfacing a constraint violation.
            self._count("events_duplicate_total")
            prior = self._repo.event_by_key(event.event_key)
            self._kv.set(f"event:{event.event_key}", json.dumps(
                {"event_id": prior.id if prior else None,
                 "incident_id": prior.incident_id if prior else None}), ttl)
            self._requeue(prior.incident_id if prior else None)
            self._audit.record(actor=actor, action="event_duplicate", outcome="ignored",
                               details={"event_key": event.event_key, "source": "unique_constraint"})
            return IngestResult("duplicate", prior.id if prior else None,
                                prior.incident_id if prior else None)
        except Exception:
            self._kv.delete(f"event:{event.event_key}")      # let the producer's retry through; never swallow an event
            raise

    def _store_and_route(self, event: Event, force_new: bool, actor: str, ttl: int) -> IngestResult:
        self._repo.add_event(event)
        self._count("events_ingested_total", event_type=event.event_type)

        if self.is_context_only(event) and not force_new:
            self._audit.record(actor=actor, action="event_ingested", outcome="context",
                               resource_type="event", resource_id=event.id,
                               details={"source": event.source, "event_type": event.event_type})
            return IngestResult("context", event.id)

        with self._local_lock:
            token = self._kv.acquire_lock("correlation", 10)
            if token is None:
                raise ConcurrencyError("correlation lock busy")
            try:
                result = self._attach_or_create(event, force_new, actor)
            finally:
                self._kv.release_lock("correlation", token)
        self._kv.set(f"event:{event.event_key}",
                     json.dumps({"event_id": event.id, "incident_id": result.incident_id}), ttl)
        return result

    def _attach_or_create(self, event: Event, force_new: bool, actor: str) -> IngestResult:
        decision = CorrelationDecision(False, reason="forced new incident" if force_new else "")
        if not force_new:
            # Filter non-terminal incidents in storage and read every incident's event types in one
            # query: this path runs under the global correlation lock on every ingested event, so it
            # must not scale with the total number of incidents or issue one query per open incident.
            open_states = {state for state in IncidentState if state not in TERMINAL}
            live = self._repo.list_incidents(states=open_states)
            types_by_incident = self._repo.event_types_by_incident([inc.id for inc in live])
            open_incidents = [(inc, sorted(types_by_incident.get(inc.id, set()))) for inc in live]
            decision = self._corr.best_match(event, open_incidents)
        if decision.matched and decision.incident_id:
            return self._merge(event, decision, actor)
        return self._create(event, decision, actor)

    def _merge(self, event: Event, decision: CorrelationDecision, actor: str) -> IngestResult:
        assert decision.incident_id
        inc = self._repo.get_incident(decision.incident_id)
        notes = []
        if event.source not in inc.affected_services:
            inc.affected_services.append(event.source)
            notes.append(f"affected service added: {event.source}")
        if event.severity > inc.severity:
            notes.append(f"severity raised {inc.severity.label} -> {event.severity.label}")
            inc.severity = event.severity
        inc.last_event_at = max(inc.last_event_at, event.timestamp)
        inc.first_event_at = min(inc.first_event_at, event.timestamp)
        inc.updated_at = self._rt.now()
        # Link, incident update and timeline entry commit together: a crash cannot leave an event
        # attached to an incident without the incident knowing about it.
        with self._uow.transaction():
            self._repo.link_event(event.id, inc.id)
            self._repo.update_incident(inc)
            self._repo.append_timeline(TimelineEntry(
                id=self._rt.new_id("tl"), incident_id=inc.id, timestamp=event.timestamp, kind="event",
                message=f"{event.event_type} on {event.source} correlated (score {decision.score})",
                actor=actor, details={"event_id": event.id, "components": decision.components, "notes": notes}))
        self._audit.record(actor=actor, action="event_correlated", outcome="success", resource_type="incident",
                           resource_id=inc.id, incident_id=inc.id,
                           details={"event_id": event.id, "score": decision.score, "components": decision.components})
        self._count("events_correlated_total")
        return IngestResult("correlated", event.id, inc.id, decision)

    def _create(self, event: Event, decision: CorrelationDecision, actor: str) -> IngestResult:
        now = self._rt.now()
        services = [event.source]
        lookback = timedelta(seconds=self._settings.correlation.deployment_lookback_s)
        candidates = [c for c in self._repo.recent_context_events(event.timestamp - lookback, event.timestamp)
                      if c.id != event.id and self.is_context_only(c)]
        context = self._corr.related_context(services, candidates)
        inc = Incident(
            id=self._rt.new_id("inc"), title=f"{event.event_type.replace('_', ' ')} on {event.source}",
            state=IncidentState.DETECTED, severity=event.severity, affected_services=services,
            created_at=now, updated_at=now, first_event_at=event.timestamp,
            last_event_at=event.timestamp)
        # T1: incident, event link, context links, timeline entries and the outbox intent commit in
        # exactly one transaction. Either all of them exist or none of them do.
        with self._uow.transaction():
            self._repo.create_incident(inc)
            self._repo.link_event(event.id, inc.id)
            for c in context:
                self._repo.link_event(c.id, inc.id)
                self._repo.append_timeline(TimelineEntry(
                    id=self._rt.new_id("tl"), incident_id=inc.id, timestamp=c.timestamp,
                    kind="context_event",
                    message=f"{c.event_type} on {c.source} attached as context", actor=actor,
                    details={"event_id": c.id, "metadata": c.metadata}))
            self._repo.append_timeline(TimelineEntry(
                id=self._rt.new_id("tl"), incident_id=inc.id, timestamp=event.timestamp, kind="event",
                message=f"Incident detected: {event.event_type} on {event.source} ({event.severity.label})",
                actor=actor, details={"event_id": event.id, "correlation": decision.reason}))
            if self._outbox is not None:
                self._add_outbox(inc.id, now)
        # The audit chain is deliberately outside T1: it is a separate append-only log with its own
        # hash chain, and failing to audit must not roll back a persisted incident.
        self._audit.record(actor=actor, action="incident_created", outcome="success", resource_type="incident",
                           resource_id=inc.id, incident_id=inc.id,
                           details={"event_id": event.id, "context_events": [c.id for c in context]})
        if self._outbox is None:
            self._work.enqueue(QUEUE_INCIDENTS, inc.id)
        else:
            self._dispatch(inc.id)
        self._count("incidents_created_total")
        return IngestResult("created", event.id, inc.id, decision)

    def _count(self, name: str, **labels: str) -> None:
        if self._metrics:
            self._metrics.inc(name, 1.0, **labels)

    # ---- outbox -----------------------------------------------------------------------------
    def _add_outbox(self, incident_id: str, at: datetime) -> None:
        assert self._outbox is not None
        self._outbox.add_outbox_event(id=self._rt.new_id("obx"), event_key=outbox_key(incident_id),
                                      topic=QUEUE_INCIDENTS, payload={"incident_id": incident_id},
                                      created_at=at)

    def _dispatch(self, incident_id: str) -> None:
        if self._dispatcher is not None:
            self._dispatcher.dispatch_event(outbox_key(incident_id))

    def _requeue(self, incident_id: str | None) -> None:
        """Re-assert a queue intent for a duplicate event (idempotent, and repairs a lost publish)."""
        if not incident_id:
            return
        if self._outbox is None:
            return                                   # legacy path: the original enqueue already ran
        try:
            now = self._rt.now()
            self._outbox.reopen_outbox_event(outbox_key(incident_id), now)
            self._add_outbox(incident_id, now)
            self._dispatch(incident_id)
        except Exception as exc:  # noqa: BLE001 - a duplicate must still be answered as a duplicate
            self._audit.record(actor="ingest", action="outbox_requeue_failed", outcome="error",
                               incident_id=incident_id,
                               details={"error": f"{type(exc).__name__}: {exc}"[:300]})


class _NoUnitOfWork:
    """Rollback/no-outbox mode: repository calls keep their own transaction boundaries."""

    def transaction(self) -> Any:
        from contextlib import nullcontext
        return nullcontext()

