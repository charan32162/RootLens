
"""PostgreSQL schema (SQLAlchemy 2.x declarative). UNVERIFIED - see integrations/__init__.py.

Design notes
- ids are UUID strings in production (UuidFactory); columns are String(64) so deterministic test ids also work.
- real columns for everything queried/constrained; JSONB only for genuinely schemaless payloads
  (tool args/results, telemetry metadata, signals, evidence data).
- enums are stored as strings with CHECK constraints generated from the Python enums.
- `incident_events` is the association table that links telemetry events to incidents.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from rootlens.enums import (
    ActionStatus,
    ApprovalStatus,
    EventType,
    IncidentState,
    RootCause,
    Severity,
    ToolCallStatus,
)

Json = JSON().with_variant(JSONB(), "postgresql")

# PostgreSQL uses BIGINT; SQLite requires INTEGER for automatic rowid generation.
SequenceId = BigInteger().with_variant(Integer, "sqlite")


class UTCDateTime(TypeDecorator):
    """Timezone-aware datetimes on every backend (SQLite drops tzinfo)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(
        self,
        value: datetime | None,
        dialect: Any,
    ) -> datetime | None:
        return (
            None
            if value is None
            else (
                value.replace(tzinfo=UTC)
                if value.tzinfo is None
                else value.astimezone(UTC)
            )
        )


def _in(col: str, enum: type[Enum]) -> CheckConstraint:
    values = ", ".join(
        f"'{m.name if enum is Severity else m.value}'" for m in enum
    )
    return CheckConstraint(
        f"{col} IN ({values})",
        name=f"ck_{col}_{enum.__name__.lower()}",
    )


class Base(DeclarativeBase):
    pass


class UserRow(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)

    __table_args__ = (
        CheckConstraint(
            "role IN ('VIEWER','OPERATOR','ADMIN')",
            name="ck_users_role",
        ),
    )


class ServiceRow(Base):
    __tablename__ = "services"

    name: Mapped[str] = mapped_column(String(41), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    tier: Mapped[int] = mapped_column(Integer, default=2)


class ServiceDependencyRow(Base):
    __tablename__ = "service_dependencies"

    service: Mapped[str] = mapped_column(
        ForeignKey("services.name"),
        primary_key=True,
    )
    depends_on: Mapped[str] = mapped_column(
        ForeignKey("services.name"),
        primary_key=True,
    )

    __table_args__ = (
        CheckConstraint(
            "service <> depends_on",
            name="ck_no_self_dependency",
        ),
    )


class DeploymentRow(Base):
    __tablename__ = "deployments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    service: Mapped[str] = mapped_column(
        ForeignKey("services.name"),
        index=True,
    )
    version: Mapped[str] = mapped_column(String(64))
    previous_version: Mapped[str | None] = mapped_column(String(64))
    deployed_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    kind: Mapped[str] = mapped_column(String(16), default="deploy")
    status: Mapped[str] = mapped_column(String(16), default="succeeded")


class IncidentRow(Base):
    __tablename__ = "incidents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(16))
    category: Mapped[str | None] = mapped_column(String(32))
    root_cause: Mapped[str | None] = mapped_column(String(40))
    root_cause_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    root_cause_statement: Mapped[str] = mapped_column(Text, default="")
    affected_services: Mapped[list[str]] = mapped_column(Json)
    triage: Mapped[dict[str, Any]] = mapped_column(Json, default=dict)
    tainted: Mapped[bool] = mapped_column(Boolean, default=False)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    agent_steps: Mapped[int] = mapped_column(Integer, default=0)
    investigation_rounds: Mapped[int] = mapped_column(Integer, default=0)
    remediation_attempts: Mapped[int] = mapped_column(Integer, default=0)
    excluded_root_causes: Mapped[list[str]] = mapped_column(Json, default=list)
    tried_actions: Mapped[list[str]] = mapped_column(Json, default=list)
    escalation_reason: Mapped[str | None] = mapped_column(Text)
    resolution_summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    first_event_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_event_at: Mapped[datetime] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    version: Mapped[int] = mapped_column(
        Integer,
        default=0,
    )  # optimistic concurrency token

    __table_args__ = (
        _in("state", IncidentState),
        _in("severity", Severity),
        CheckConstraint(
            "root_cause_confidence BETWEEN 0 AND 1",
            name="ck_incident_confidence",
        ),
        Index("ix_incidents_open", "state", "created_at"),
    )


class TelemetryEventRow(Base):
    __tablename__ = "telemetry_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(41), index=True)
    event_type: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime)
    event_key: Mapped[str] = mapped_column(String(128), unique=True)
    event_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        Json,
        default=dict,
    )

    __table_args__ = (
        _in("event_type", EventType),
        _in("severity", Severity),
    )


class IncidentEventRow(Base):
    __tablename__ = "incident_events"

    incident_id: Mapped[str] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    event_id: Mapped[str] = mapped_column(
        ForeignKey("telemetry_events.id", ondelete="CASCADE"),
        primary_key=True,
        unique=True,
    )


class TimelineRow(Base):
    __tablename__ = "incident_timeline"

    seq: Mapped[int] = mapped_column(
        SequenceId,
        Identity(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(64), unique=True)
    incident_id: Mapped[str] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"),
        index=True,
    )
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime)
    kind: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(64))
    from_state: Mapped[str | None] = mapped_column(String(32))
    to_state: Mapped[str | None] = mapped_column(String(32))
    details: Mapped[dict[str, Any]] = mapped_column(Json, default=dict)


class InvestigationRow(Base):
    __tablename__ = "investigations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"),
        index=True,
    )
    round: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    signals: Mapped[dict[str, Any]] = mapped_column(Json, default=dict)
    tool_call_ids: Mapped[list[str]] = mapped_column(Json, default=list)
    rejected_hypotheses: Mapped[int] = mapped_column(Integer, default=0)
    total_hypotheses: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (UniqueConstraint("incident_id", "round"),)


class EvidenceRow(Base):
    __tablename__ = "evidence_items"

    investigation_id: Mapped[str] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(Json)
    untrusted: Mapped[bool] = mapped_column(Boolean, default=False)
    services: Mapped[list[str]] = mapped_column(Json, default=list)
    injection_flags: Mapped[list[str]] = mapped_column(Json, default=list)


class HypothesisRow(Base):
    __tablename__ = "hypotheses"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE"),
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer)
    root_cause: Mapped[str] = mapped_column(String(40))
    statement: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    supporting_evidence: Mapped[list[str]] = mapped_column(Json, default=list)
    contradicting_evidence: Mapped[list[str]] = mapped_column(Json, default=list)
    rationale: Mapped[str] = mapped_column(Text, default="")
    affected_components: Mapped[list[str]] = mapped_column(Json, default=list)

    __table_args__ = (
        _in("root_cause", RootCause),
        CheckConstraint(
            "confidence BETWEEN 0 AND 1",
            name="ck_hyp_confidence",
        ),
    )


class RemediationPlanRow(Base):
    __tablename__ = "remediation_plans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"),
        index=True,
    )
    attempt: Mapped[int] = mapped_column(Integer)
    root_cause: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    summary: Mapped[str] = mapped_column(Text, default="")
    verification_passed: Mapped[bool | None] = mapped_column(Boolean)


class RemediationActionRow(Base):
    __tablename__ = "remediation_actions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("remediation_plans.id", ondelete="CASCADE"),
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(64))
    args: Mapped[dict[str, Any]] = mapped_column(Json)
    risk: Mapped[str] = mapped_column(String(16))
    rationale: Mapped[str] = mapped_column(Text)
    expected_effect: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(24))
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    policy_reasons: Mapped[list[str]] = mapped_column(Json, default=list)
    approval_id: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[dict[str, Any]] = mapped_column(Json, default=dict)
    executed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (_in("status", ActionStatus),)


class ApprovalRow(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"),
        index=True,
    )
    plan_id: Mapped[str] = mapped_column(String(64))
    action_id: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    tool: Mapped[str] = mapped_column(String(64))
    args: Mapped[dict[str, Any]] = mapped_column(Json)
    risk: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    comment: Mapped[str] = mapped_column(Text, default="")
    consumed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (_in("status", ApprovalStatus),)


class AgentRunRow(Base):
    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"),
        index=True,
    )
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(16))
    steps: Mapped[int] = mapped_column(Integer, default=0)
    llm_calls: Mapped[int] = mapped_column(Integer, default=0)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[list[str]] = mapped_column(Json, default=list)


class ToolCallRow(Base):
    __tablename__ = "tool_calls"

    seq: Mapped[int] = mapped_column(
        SequenceId,
        Identity(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(64), unique=True)
    incident_id: Mapped[str | None] = mapped_column(
        String(64),
        index=True,
    )
    agent_run_id: Mapped[str | None] = mapped_column(String(64))
    tool: Mapped[str] = mapped_column(String(64), index=True)
    args: Mapped[dict[str, Any]] = mapped_column(Json)
    risk: Mapped[str] = mapped_column(String(16))
    principal: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    duration_ms: Mapped[float] = mapped_column(Float)
    error: Mapped[dict[str, Any] | None] = mapped_column(Json)
    result_summary: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (_in("status", ToolCallStatus),)


class OutboxRow(Base):
    """Transactional outbox: a durable "this must be published" intent written in the same
    transaction as the state change it describes (see docs/TRANSACTIONAL_OUTBOX.md).

    `seq` orders dispatch; `event_key` makes the intent idempotent per (incident, purpose);
    `claimed_by` is the fenced lease holder (`<owner>:<epoch>`) so a worker that lost its lease
    cannot mark a row dispatched after another worker claimed it.
    """

    __tablename__ = "outbox_events"

    seq: Mapped[int] = mapped_column(
        SequenceId,
        Identity(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(64), unique=True)
    event_key: Mapped[str] = mapped_column(String(200), unique=True)
    topic: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(Json, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    dispatched_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    claimed_by: Mapped[str | None] = mapped_column(String(128))
    claimed_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','DISPATCHED','FAILED')",
            name="ck_outbox_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_outbox_attempts"),
        Index("ix_outbox_claim", "status", "available_at", "seq"),
        Index("ix_outbox_created", "created_at"),
    )


class AuditLogRow(Base):
    __tablename__ = "audit_logs"

    seq: Mapped[int] = mapped_column(
        SequenceId,
        Identity(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(64), unique=True)
    timestamp: Mapped[str] = mapped_column(String(40))
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), index=True)
    outcome: Mapped[str] = mapped_column(String(32))
    resource_type: Mapped[str] = mapped_column(String(32), default="")
    resource_id: Mapped[str] = mapped_column(String(64), default="")
    incident_id: Mapped[str | None] = mapped_column(String(64), index=True)
    details: Mapped[dict[str, Any]] = mapped_column(Json)
    prev_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
    )  # UNIQUE => the chain cannot fork
    hash: Mapped[str] = mapped_column(String(64), unique=True)
