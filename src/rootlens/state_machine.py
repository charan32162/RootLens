"""Explicit incident state machine. All state changes in the system go through `transition`."""

from __future__ import annotations

from typing import Any

from rootlens.agent.fencing import guard as fence_guard
from rootlens.audit import AuditLogger
from rootlens.enums import IncidentState as S
from rootlens.errors import ConcurrencyError, InvalidTransitionError
from rootlens.models import Incident, TimelineEntry
from rootlens.observability import MetricsRegistry
from rootlens.ports import Repository
from rootlens.runtime import Runtime

TERMINAL = frozenset({S.RECOVERED, S.ESCALATED, S.FAILED})

ALLOWED: dict[S, frozenset[S]] = {
    S.DETECTED: frozenset({S.TRIAGING, S.ESCALATED, S.FAILED}),
    S.TRIAGING: frozenset({S.INVESTIGATING, S.ESCALATED, S.FAILED}),
    S.INVESTIGATING: frozenset({S.HYPOTHESIS_GENERATED, S.ESCALATED, S.FAILED}),
    S.HYPOTHESIS_GENERATED: frozenset({S.ROOT_CAUSE_IDENTIFIED, S.INVESTIGATING, S.ESCALATED, S.FAILED}),
    S.ROOT_CAUSE_IDENTIFIED: frozenset({S.REMEDIATION_PLANNED, S.ESCALATED, S.FAILED}),
    S.REMEDIATION_PLANNED: frozenset({S.WAITING_FOR_APPROVAL, S.REMEDIATING, S.VERIFYING, S.ESCALATED, S.FAILED}),
    S.WAITING_FOR_APPROVAL: frozenset({S.REMEDIATING, S.REMEDIATION_PLANNED, S.ESCALATED, S.FAILED}),
    S.REMEDIATING: frozenset({S.VERIFYING, S.REMEDIATION_PLANNED, S.ESCALATED, S.FAILED}),
    S.VERIFYING: frozenset({S.RECOVERED, S.REMEDIATION_PLANNED, S.INVESTIGATING, S.ESCALATED, S.FAILED}),
    S.RECOVERED: frozenset(),
    S.ESCALATED: frozenset(),
    S.FAILED: frozenset(),
}

# A human operator may close any non-recovered incident as recovered (manual resolve).
HUMAN_ONLY: dict[S, frozenset[S]] = {s: frozenset({S.RECOVERED}) for s in S if s != S.RECOVERED}


class IncidentStateMachine:
    def __init__(self, repo: Repository, runtime: Runtime, audit: AuditLogger,
                 metrics: MetricsRegistry | None = None) -> None:
        self._repo = repo
        self._rt = runtime
        self._audit = audit
        self._metrics = metrics

    @staticmethod
    def can_transition(current: S, target: S, human: bool = False) -> bool:
        if target in ALLOWED[current]:
            return True
        return human and target in HUMAN_ONLY.get(current, frozenset())

    def save(self, incident: Incident) -> None:
        """Persist non-state changes (counters etc.) with the same concurrent-ingestion merge as `transition`."""
        self._persist(incident, loaded_state=incident.state)

    def _persist(self, incident: Incident, loaded_state: S) -> None:
        """Optimistic-concurrency write. Ingestion may concurrently merge events into the incident (it only touches
        affected_services / severity / first+last event time). If the state is unchanged we merge those fields and
        retry once; if another workflow writer moved the state we must NOT overwrite it, so the error propagates."""
        try:
            self._repo.update_incident(incident)
            return
        except ConcurrencyError:
            fresh = self._repo.get_incident(incident.id)
            if fresh.state != loaded_state:
                raise
            incident.affected_services = list(dict.fromkeys([*incident.affected_services, *fresh.affected_services]))
            incident.severity = max(incident.severity, fresh.severity)
            incident.first_event_at = min(incident.first_event_at, fresh.first_event_at)
            incident.last_event_at = max(incident.last_event_at, fresh.last_event_at)
            incident.version = fresh.version
            self._repo.update_incident(incident)

    def transition(self, incident: Incident, target: S, *, reason: str, actor: str = "rootlens-agent",
                   human: bool = False, details: dict[str, Any] | None = None) -> Incident:
        """Validate, persist (optimistic concurrency), log to the timeline and the audit trail."""
        # Fencing: prove we still own the incident *before* writing a state change.
        fence_guard()
        current = incident.state
        if not self.can_transition(current, target, human):
            self._audit.record(actor=actor, action="state_transition", outcome="rejected",
                               resource_type="incident", resource_id=incident.id, incident_id=incident.id,
                               details={"from": current, "to": target, "reason": reason})
            raise InvalidTransitionError(f"{current.value} -> {target.value} is not allowed",
                                         incident_id=incident.id, from_state=current.value, to_state=target.value)
        now = self._rt.now()
        incident.state = target
        incident.updated_at = now
        if target in TERMINAL:
            incident.resolved_at = now
        self._persist(incident, loaded_state=current)
        self._repo.append_timeline(TimelineEntry(
            id=self._rt.new_id("tl"), incident_id=incident.id, timestamp=now, kind="state_transition",
            message=f"{current.value} -> {target.value}: {reason}", actor=actor,
            from_state=current, to_state=target, details=details or {}))
        self._audit.record(actor=actor, action="state_transition", outcome="success",
                           resource_type="incident", resource_id=incident.id, incident_id=incident.id,
                           details={"from": current, "to": target, "reason": reason, **(details or {})})
        if self._metrics:
            self._metrics.inc("incident_state_transitions_total", to_state=target.value)
            if target in TERMINAL:
                self._metrics.inc("incidents_resolved_total", outcome=target.value)
                self._metrics.observe("incident_processing_duration_seconds",
                                      (now - incident.created_at).total_seconds(), outcome=target.value)
        return incident
