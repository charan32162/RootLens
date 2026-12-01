"""Domain models (plain dataclasses) and serialisation helpers."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from rootlens.enums import (
    ActionStatus,
    ApprovalStatus,
    Category,
    IncidentState,
    RiskLevel,
    Role,
    RootCause,
    Severity,
    ToolCallStatus,
)

SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


def serialize(obj: Any) -> Any:
    """Recursively convert dataclasses / enums / datetimes into JSON-safe values."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: serialize(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Severity):
        return obj.label
    if isinstance(obj, Enum):
        return obj.name.lower() if isinstance(obj, (RiskLevel, Role)) else obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [serialize(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(serialize(v) for v in obj)
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(serialize(obj), sort_keys=True, separators=(",", ":"), default=str)


def action_fingerprint(incident_id: str, tool: str, args: dict[str, Any]) -> str:
    """Stable identity of 'this tool, with these args, for this incident' - binds approvals to actions."""
    return hashlib.sha256(f"{incident_id}|{tool}|{canonical_json(args)}".encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    id: str
    role: Role

    @classmethod
    def agent(cls) -> "Principal":
        return cls(id="rootlens-agent", role=Role.AGENT)

    @property
    def is_agent(self) -> bool:
        return self.role == Role.AGENT

    @property
    def is_human_operator(self) -> bool:
        return self.role in (Role.OPERATOR, Role.ADMIN)


@dataclass
class Event:
    id: str
    source: str
    event_type: str
    severity: Severity
    timestamp: datetime
    received_at: datetime
    event_key: str
    metadata: dict[str, Any] = field(default_factory=dict)
    incident_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return serialize(self)


@dataclass
class Incident:
    id: str
    title: str
    state: IncidentState
    severity: Severity
    affected_services: list[str]
    created_at: datetime
    updated_at: datetime
    first_event_at: datetime
    last_event_at: datetime
    category: Category | None = None
    triage: dict[str, Any] = field(default_factory=dict)
    root_cause: RootCause | None = None
    root_cause_confidence: float = 0.0
    root_cause_statement: str = ""
    tainted: bool = False                 # untrusted data contained injection attempts
    degraded: bool = False                # LLM unavailable/invalid -> heuristic fallback used
    agent_steps: int = 0
    investigation_rounds: int = 0
    remediation_attempts: int = 0
    excluded_root_causes: list[str] = field(default_factory=list)
    tried_actions: list[str] = field(default_factory=list)   # action fingerprints already attempted
    escalation_reason: str | None = None
    resolution_summary: str | None = None
    resolved_at: datetime | None = None
    version: int = 0                      # optimistic concurrency token

    @property
    def is_terminal(self) -> bool:
        return self.state in (IncidentState.RECOVERED, IncidentState.ESCALATED, IncidentState.FAILED)

    def to_dict(self) -> dict[str, Any]:
        return serialize(self)


@dataclass
class TimelineEntry:
    id: str
    incident_id: str
    timestamp: datetime
    kind: str
    message: str
    actor: str = "system"
    from_state: IncidentState | None = None
    to_state: IncidentState | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvidenceItem:
    id: str
    tool: str
    summary: str
    data: dict[str, Any]
    untrusted: bool = False
    services: list[str] = field(default_factory=list)
    injection_flags: list[str] = field(default_factory=list)


@dataclass
class Hypothesis:
    id: str
    root_cause: RootCause
    statement: str
    confidence: float
    supporting_evidence: list[str] = field(default_factory=list)       # EvidenceItem ids
    contradicting_evidence: list[str] = field(default_factory=list)    # EvidenceItem ids
    rationale: str = ""
    affected_components: list[str] = field(default_factory=list)


@dataclass
class Investigation:
    id: str
    incident_id: str
    round: int
    started_at: datetime
    evidence: list[EvidenceItem] = field(default_factory=list)
    signals: dict[str, Any] = field(default_factory=dict)
    hypotheses: list[Hypothesis] = field(default_factory=list)
    tool_call_ids: list[str] = field(default_factory=list)
    completed_at: datetime | None = None
    rejected_hypotheses: int = 0          # LLM hypotheses dropped for citing non-existent evidence
    total_hypotheses: int = 0


@dataclass
class RemediationAction:
    id: str
    tool: str
    args: dict[str, Any]
    risk: RiskLevel
    rationale: str
    expected_effect: str
    fingerprint: str
    status: ActionStatus = ActionStatus.PLANNED
    requires_approval: bool = False
    policy_reasons: list[str] = field(default_factory=list)
    approval_id: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    executed_at: datetime | None = None


@dataclass
class RemediationPlan:
    id: str
    incident_id: str
    attempt: int
    root_cause: RootCause
    created_at: datetime
    actions: list[RemediationAction] = field(default_factory=list)
    summary: str = ""
    verification_passed: bool | None = None


@dataclass
class Approval:
    id: str
    incident_id: str
    plan_id: str
    action_id: str
    fingerprint: str
    tool: str
    args: dict[str, Any]
    risk: RiskLevel
    requested_at: datetime
    expires_at: datetime
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: str | None = None
    decided_at: datetime | None = None
    comment: str = ""
    consumed_at: datetime | None = None


@dataclass
class ToolCallRecord:
    id: str
    tool: str
    args: dict[str, Any]
    risk: RiskLevel
    principal: str
    status: ToolCallStatus
    started_at: datetime
    duration_ms: float
    incident_id: str | None = None
    agent_run_id: str | None = None
    error: dict[str, Any] | None = None
    result_summary: str = ""


@dataclass
class AgentRun:
    id: str
    incident_id: str
    started_at: datetime
    status: str = "RUNNING"               # RUNNING | PAUSED | COMPLETED | ESCALATED | FAILED
    steps: int = 0
    llm_calls: int = 0
    degraded: bool = False
    ended_at: datetime | None = None
    notes: list[str] = field(default_factory=list)
