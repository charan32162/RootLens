
"""SQLAlchemy implementation of the Repository and AuditSink ports. UNVERIFIED - see integrations/__init__.py.

Verify with the contract suite:
    class TestSqlRepo(RepositoryContract, unittest.TestCase):
        def make_repo(self): return SqlAlchemyRepository(make_session_factory("sqlite+pysqlite:///:memory:"))   # or PostgreSQL
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import create_engine, delete, func, insert, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from rootlens.enums import (
    ActionStatus,
    ApprovalStatus,
    Category,
    IncidentState,
    RiskLevel,
    RootCause,
    Severity,
    ToolCallStatus,
)
from rootlens.errors import ConcurrencyError, DuplicateEventError, NotFoundError, ValidationError
from rootlens.integrations import sqlalchemy_models as m
from rootlens.models import (
    AgentRun,
    Approval,
    Event,
    EvidenceItem,
    Hypothesis,
    Incident,
    Investigation,
    RemediationAction,
    RemediationPlan,
    TimelineEntry,
    ToolCallRecord,
)
from rootlens.ports import OutboxRecord

# The session of an enclosing UnitOfWork.transaction(), if any. Repository calls made inside it
# join that transaction instead of opening (and committing) one of their own.
_AMBIENT: ContextVar[Session | None] = ContextVar("rootlens_ambient_session", default=None)


def make_session_factory(
    url: str,
    *,
    create_schema: bool = False,
) -> sessionmaker[Session]:
    kwargs: dict[str, Any] = {"pool_pre_ping": True}

    # Bounded connect attempts: a stopped/unreachable PostgreSQL must fail in seconds, not hang the
    # API startup retry loop on the OS TCP timeout.
    if make_url(url).get_backend_name() == "postgresql":
        kwargs["connect_args"] = {"connect_timeout": 5}

    if url.startswith("sqlite") and ":memory:" in url:
        kwargs.update(
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )

    engine = create_engine(url, **kwargs)

    if create_schema:
        # Tests / local only; production uses Alembic migrations.
        m.Base.metadata.create_all(engine)

    return sessionmaker(engine, expire_on_commit=False)


def _is_duplicate_event_error(exc: IntegrityError) -> bool:
    """True only for a conflict on the event idempotency key, never for an unrelated constraint."""
    text = f"{getattr(exc, 'orig', exc)}".lower()
    return ("event_key" in text
            or "telemetry_events_pkey" in text
            or "unique constraint failed: telemetry_events" in text)


class SqlAlchemyRepository:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    @contextmanager
    def _tx(self) -> Any:
        ambient = _AMBIENT.get()
        if ambient is not None:
            yield ambient
            return
        with self._sf.begin() as s:
            yield s

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One commit for every repository call made inside this block (T1 of the outbox design).

        Nested calls join the outermost transaction. An exception rolls the whole unit back, so an
        incident can never be visible without its link, timeline entries and outbox row.
        """
        if _AMBIENT.get() is not None:
            yield
            return
        with self._sf.begin() as s:
            token = _AMBIENT.set(s)
            try:
                yield
            finally:
                _AMBIENT.reset(token)

    # ---- transactional outbox -------------------------------------------------------------
    def add_outbox_event(self, *, id: str, event_key: str, topic: str, payload: dict[str, Any],
                         created_at: datetime) -> None:
        values = dict(id=id, event_key=event_key, topic=topic, payload=payload, status="PENDING",
                      attempts=0, available_at=created_at, created_at=created_at)
        with self._tx() as s:
            dialect = s.get_bind().dialect.name
            # ON CONFLICT DO NOTHING: a retried ingest must not abort the surrounding transaction.
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as pg_insert
                s.execute(pg_insert(m.OutboxRow).values(**values)
                          .on_conflict_do_nothing(index_elements=["event_key"]))
            elif dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert
                s.execute(sqlite_insert(m.OutboxRow).values(**values)
                          .on_conflict_do_nothing(index_elements=["event_key"]))
            else:                                   # pragma: no cover - no other backend is supported
                s.execute(insert(m.OutboxRow).values(**values))

    def reopen_outbox_event(self, event_key: str, at: datetime) -> bool:
        with self._tx() as s:
            res = s.execute(
                update(m.OutboxRow)
                .where(m.OutboxRow.event_key == event_key, m.OutboxRow.status == "FAILED")
                .values(status="PENDING", attempts=0, available_at=at, last_error=None,
                        claimed_by=None, claimed_until=None)
            )
            return bool(res.rowcount)

    def claim_outbox(self, owner: str, *, lease_s: float, now: datetime, limit: int = 50,
                     event_key: str | None = None) -> list[OutboxRecord]:
        """Claim rows with SKIP LOCKED and lease them to `owner`; the claim itself is the fence."""
        deadline = now + timedelta(seconds=max(1.0, lease_s))
        claimable = (
            select(m.OutboxRow.seq.label("seq"))
            .where(
                m.OutboxRow.status == "PENDING",
                m.OutboxRow.available_at <= now,
                (m.OutboxRow.claimed_until.is_(None)) | (m.OutboxRow.claimed_until <= now),
                *(() if event_key is None else (m.OutboxRow.event_key == event_key,)),
            )
            .order_by(m.OutboxRow.seq)
            .limit(max(1, limit))
            .with_for_update(skip_locked=True)
            .cte("claimable")
        )
        with self._tx() as s:
            rows = s.execute(
                update(m.OutboxRow)
                .where(m.OutboxRow.seq == claimable.c.seq)
                .values(claimed_by=owner, claimed_until=deadline)
                .returning(m.OutboxRow.seq, m.OutboxRow.id, m.OutboxRow.event_key, m.OutboxRow.topic,
                           m.OutboxRow.payload, m.OutboxRow.attempts, m.OutboxRow.created_at)
            ).all()
        return [OutboxRecord(seq=int(r.seq), id=r.id, event_key=r.event_key, topic=r.topic,
                             payload=dict(r.payload or {}), attempts=int(r.attempts),
                             created_at=r.created_at) for r in rows]

    def mark_outbox_dispatched(self, seq: int, owner: str, at: datetime) -> bool:
        with self._tx() as s:
            res = s.execute(
                update(m.OutboxRow)
                .where(m.OutboxRow.seq == seq, m.OutboxRow.claimed_by == owner,
                       m.OutboxRow.status == "PENDING")
                .values(status="DISPATCHED", dispatched_at=at, claimed_by=None, claimed_until=None,
                        last_error=None)
            )
            return bool(res.rowcount)

    def reschedule_outbox(self, seq: int, owner: str, *, attempts: int, available_at: datetime,
                          error: str) -> bool:
        with self._tx() as s:
            res = s.execute(
                update(m.OutboxRow)
                .where(m.OutboxRow.seq == seq, m.OutboxRow.claimed_by == owner)
                .values(attempts=attempts, available_at=available_at, last_error=error[:2000],
                        claimed_by=None, claimed_until=None)
            )
            return bool(res.rowcount)

    def fail_outbox(self, seq: int, owner: str, *, attempts: int, error: str) -> bool:
        with self._tx() as s:
            res = s.execute(
                update(m.OutboxRow)
                .where(m.OutboxRow.seq == seq, m.OutboxRow.claimed_by == owner)
                .values(status="FAILED", attempts=attempts, last_error=error[:2000],
                        claimed_by=None, claimed_until=None)
            )
            return bool(res.rowcount)

    def prune_outbox(self, older_than: datetime, limit: int = 1000) -> int:
        """Delete only DISPATCHED rows older than the retention window, bounded per call."""
        with self._tx() as s:
            doomed = (
                select(m.OutboxRow.seq)
                .where(m.OutboxRow.status == "DISPATCHED",
                       func.coalesce(m.OutboxRow.dispatched_at, m.OutboxRow.created_at) < older_than)
                .order_by(m.OutboxRow.seq)
                .limit(max(1, limit))
            )
            res = s.execute(delete(m.OutboxRow).where(m.OutboxRow.seq.in_(doomed)))
            return int(res.rowcount or 0)

    def outbox_stats(self) -> dict[str, int]:
        with self._tx() as s:
            rows = s.execute(
                select(m.OutboxRow.status, func.count()).group_by(m.OutboxRow.status)
            ).all()
        stats = {"PENDING": 0, "DISPATCHED": 0, "FAILED": 0}
        for status, count in rows:
            stats[str(status)] = int(count)
        return stats

    # ---- incidents ---------------------------------------------------------

    @staticmethod
    def _inc_cols(i: Incident) -> dict[str, Any]:
        return dict(
            title=i.title,
            state=i.state.value,
            severity=i.severity.name,
            category=i.category.value if i.category else None,
            root_cause=i.root_cause.value if i.root_cause else None,
            root_cause_confidence=i.root_cause_confidence,
            root_cause_statement=i.root_cause_statement,
            affected_services=list(i.affected_services),
            triage=i.triage,
            tainted=i.tainted,
            degraded=i.degraded,
            agent_steps=i.agent_steps,
            investigation_rounds=i.investigation_rounds,
            remediation_attempts=i.remediation_attempts,
            excluded_root_causes=list(i.excluded_root_causes),
            tried_actions=list(i.tried_actions),
            escalation_reason=i.escalation_reason,
            resolution_summary=i.resolution_summary,
            created_at=i.created_at,
            updated_at=i.updated_at,
            first_event_at=i.first_event_at,
            last_event_at=i.last_event_at,
            resolved_at=i.resolved_at,
        )

    @staticmethod
    def _to_inc(r: m.IncidentRow) -> Incident:
        return Incident(
            id=r.id,
            title=r.title,
            state=IncidentState(r.state),
            severity=Severity[r.severity],
            affected_services=list(r.affected_services),
            created_at=r.created_at,
            updated_at=r.updated_at,
            first_event_at=r.first_event_at,
            last_event_at=r.last_event_at,
            category=Category(r.category) if r.category else None,
            triage=dict(r.triage or {}),
            root_cause=RootCause(r.root_cause) if r.root_cause else None,
            root_cause_confidence=r.root_cause_confidence,
            root_cause_statement=r.root_cause_statement,
            tainted=r.tainted,
            degraded=r.degraded,
            agent_steps=r.agent_steps,
            investigation_rounds=r.investigation_rounds,
            remediation_attempts=r.remediation_attempts,
            excluded_root_causes=list(r.excluded_root_causes or []),
            tried_actions=list(r.tried_actions or []),
            escalation_reason=r.escalation_reason,
            resolution_summary=r.resolution_summary,
            resolved_at=r.resolved_at,
            version=r.version,
        )

    def create_incident(self, incident: Incident) -> None:
        try:
            with self._tx() as s:
                s.add(
                    m.IncidentRow(
                        id=incident.id,
                        version=incident.version,
                        **self._inc_cols(incident),
                    )
                )
        except IntegrityError as exc:
            raise ValidationError(
                "incident already exists",
                incident_id=incident.id,
            ) from exc

    def update_incident(self, incident: Incident) -> None:
        with self._tx() as s:
            res = s.execute(
                update(m.IncidentRow)
                .where(
                    m.IncidentRow.id == incident.id,
                    m.IncidentRow.version == incident.version,
                )
                .values(
                    version=incident.version + 1,
                    **self._inc_cols(incident),
                )
            )

            if res.rowcount == 0:
                exists = s.scalar(
                    select(func.count())
                    .select_from(m.IncidentRow)
                    .where(m.IncidentRow.id == incident.id)
                )

                if not exists:
                    raise NotFoundError(
                        "incident not found",
                        incident_id=incident.id,
                    )

                raise ConcurrencyError(
                    "stale incident version",
                    incident_id=incident.id,
                    got=incident.version,
                )

        incident.version += 1

    def get_incident(self, incident_id: str) -> Incident:
        with self._tx() as s:
            row = s.get(m.IncidentRow, incident_id)

            if row is None:
                raise NotFoundError(
                    "incident not found",
                    incident_id=incident_id,
                )

            return self._to_inc(row)

    def list_incidents(
        self,
        states: set[IncidentState] | None = None,
    ) -> list[Incident]:
        with self._tx() as s:
            q = select(m.IncidentRow).order_by(
                m.IncidentRow.created_at,
                m.IncidentRow.id,
            )

            if states is not None:
                q = q.where(
                    m.IncidentRow.state.in_([x.value for x in states])
                )

            return [self._to_inc(r) for r in s.scalars(q)]

    # ---- events ------------------------------------------------------------

    @staticmethod
    def _to_event(
        r: m.TelemetryEventRow,
        incident_id: str | None,
    ) -> Event:
        return Event(
            id=r.id,
            source=r.source,
            event_type=r.event_type,
            severity=Severity[r.severity],
            timestamp=r.timestamp,
            received_at=r.received_at,
            event_key=r.event_key,
            metadata=dict(r.event_metadata or {}),
            incident_id=incident_id,
        )

    def add_event(self, event: Event) -> None:
        try:
            with self._tx() as s:
                s.add(
                    m.TelemetryEventRow(
                        id=event.id,
                        source=event.source,
                        event_type=event.event_type,
                        severity=event.severity.name,
                        timestamp=event.timestamp,
                        received_at=event.received_at,
                        event_key=event.event_key,
                        event_metadata=event.metadata,
                    )
                )

                if event.incident_id:
                    # Flush the parent first: incident_events.event_id is a foreign key and the two
                    # rows are mapped without an ORM relationship.
                    s.flush()
                    s.add(
                        m.IncidentEventRow(
                            incident_id=event.incident_id,
                            event_id=event.id,
                        )
                    )
        except IntegrityError as exc:
            if _is_duplicate_event_error(exc):
                # event_key is UNIQUE: a lost Redis dedupe key must degrade to "duplicate", not a 500.
                raise DuplicateEventError("event already exists", event_key=event.event_key) from exc
            raise                      # any other constraint violation stays visible

    def event_by_key(self, event_key: str) -> Event | None:
        with self._tx() as s:
            row = s.scalar(
                select(m.TelemetryEventRow).where(m.TelemetryEventRow.event_key == event_key)
            )
            if row is None:
                return None
            linked = s.scalar(
                select(m.IncidentEventRow.incident_id).where(m.IncidentEventRow.event_id == row.id)
            )
            return self._to_event(row, linked)

    def link_event(self, event_id: str, incident_id: str) -> None:
        with self._tx() as s:
            if s.get(m.TelemetryEventRow, event_id) is None:
                raise NotFoundError("event not found", event_id=event_id)

            s.execute(
                delete(m.IncidentEventRow).where(
                    m.IncidentEventRow.event_id == event_id
                )
            )

            s.add(
                m.IncidentEventRow(
                    incident_id=incident_id,
                    event_id=event_id,
                )
            )

    def get_event(self, event_id: str) -> Event:
        with self._tx() as s:
            row = s.get(m.TelemetryEventRow, event_id)

            if row is None:
                raise NotFoundError("event not found", event_id=event_id)

            linked = s.scalar(
                select(m.IncidentEventRow.incident_id).where(
                    m.IncidentEventRow.event_id == event_id
                )
            )

            return self._to_event(row, linked)

    def events_for_incident(self, incident_id: str) -> list[Event]:
        with self._tx() as s:
            q = (
                select(m.TelemetryEventRow)
                .join(
                    m.IncidentEventRow,
                    m.IncidentEventRow.event_id == m.TelemetryEventRow.id,
                )
                .where(m.IncidentEventRow.incident_id == incident_id)
                .order_by(
                    m.TelemetryEventRow.timestamp,
                    m.TelemetryEventRow.id,
                )
            )

            return [self._to_event(r, incident_id) for r in s.scalars(q)]

    def event_types_by_incident(self, incident_ids: list[str]) -> dict[str, set[str]]:
        if not incident_ids:
            return {}
        with self._tx() as s:
            rows = s.execute(
                select(m.IncidentEventRow.incident_id, m.TelemetryEventRow.event_type)
                .join(
                    m.TelemetryEventRow,
                    m.TelemetryEventRow.id == m.IncidentEventRow.event_id,
                )
                .where(m.IncidentEventRow.incident_id.in_(incident_ids))
                .distinct()
            )
            out: dict[str, set[str]] = {}
            for incident_id, event_type in rows:
                out.setdefault(incident_id, set()).add(event_type)
            return out

    def recent_context_events(self, since: Any, until: Any) -> list[Event]:
        with self._tx() as s:
            q = (
                select(m.TelemetryEventRow)
                .outerjoin(
                    m.IncidentEventRow,
                    m.IncidentEventRow.event_id == m.TelemetryEventRow.id,
                )
                .where(
                    m.IncidentEventRow.event_id.is_(None),
                    m.TelemetryEventRow.timestamp >= since,
                    m.TelemetryEventRow.timestamp <= until,
                )
                .order_by(
                    m.TelemetryEventRow.timestamp,
                    m.TelemetryEventRow.id,
                )
            )

            return [self._to_event(r, None) for r in s.scalars(q)]

    # ---- timeline ----------------------------------------------------------

    def append_timeline(self, e: TimelineEntry) -> None:
        with self._tx() as s:
            s.add(
                m.TimelineRow(
                    id=e.id,
                    incident_id=e.incident_id,
                    timestamp=e.timestamp,
                    kind=e.kind,
                    message=e.message,
                    actor=e.actor,
                    from_state=e.from_state.value if e.from_state else None,
                    to_state=e.to_state.value if e.to_state else None,
                    details=e.details,
                )
            )

    def timeline(self, incident_id: str) -> list[TimelineEntry]:
        with self._tx() as s:
            rows = s.scalars(
                select(m.TimelineRow)
                .where(m.TimelineRow.incident_id == incident_id)
                .order_by(m.TimelineRow.seq)
            )

            return [
                TimelineEntry(
                    r.id,
                    r.incident_id,
                    r.timestamp,
                    r.kind,
                    r.message,
                    r.actor,
                    IncidentState(r.from_state) if r.from_state else None,
                    IncidentState(r.to_state) if r.to_state else None,
                    dict(r.details or {}),
                )
                for r in rows
            ]

    # ---- investigations ----------------------------------------------------

    def save_investigation(self, inv: Investigation) -> None:
        with self._tx() as s:
            s.merge(
                m.InvestigationRow(
                    id=inv.id,
                    incident_id=inv.incident_id,
                    round=inv.round,
                    started_at=inv.started_at,
                    completed_at=inv.completed_at,
                    signals=inv.signals,
                    tool_call_ids=list(inv.tool_call_ids),
                    rejected_hypotheses=inv.rejected_hypotheses,
                    total_hypotheses=inv.total_hypotheses,
                )
            )

            s.flush()

            s.execute(
                delete(m.EvidenceRow).where(
                    m.EvidenceRow.investigation_id == inv.id
                )
            )
            s.execute(
                delete(m.HypothesisRow).where(
                    m.HypothesisRow.investigation_id == inv.id
                )
            )

            s.add_all(
                m.EvidenceRow(
                    investigation_id=inv.id,
                    id=e.id,
                    position=i,
                    tool=e.tool,
                    summary=e.summary,
                    data=e.data,
                    untrusted=e.untrusted,
                    services=e.services,
                    injection_flags=e.injection_flags,
                )
                for i, e in enumerate(inv.evidence)
            )

            s.add_all(
                m.HypothesisRow(
                    id=h.id,
                    investigation_id=inv.id,
                    position=i,
                    root_cause=h.root_cause.value,
                    statement=h.statement,
                    confidence=h.confidence,
                    supporting_evidence=h.supporting_evidence,
                    contradicting_evidence=h.contradicting_evidence,
                    rationale=h.rationale,
                    affected_components=h.affected_components,
                )
                for i, h in enumerate(inv.hypotheses)
            )

    def investigations(self, incident_id: str) -> list[Investigation]:
        with self._tx() as s:
            out = []

            for r in s.scalars(
                select(m.InvestigationRow)
                .where(m.InvestigationRow.incident_id == incident_id)
                .order_by(m.InvestigationRow.round)
            ):
                ev = s.scalars(
                    select(m.EvidenceRow)
                    .where(m.EvidenceRow.investigation_id == r.id)
                    .order_by(m.EvidenceRow.position)
                )

                hy = s.scalars(
                    select(m.HypothesisRow)
                    .where(m.HypothesisRow.investigation_id == r.id)
                    .order_by(m.HypothesisRow.position)
                )

                out.append(
                    Investigation(
                        id=r.id,
                        incident_id=r.incident_id,
                        round=r.round,
                        started_at=r.started_at,
                        completed_at=r.completed_at,
                        signals=dict(r.signals or {}),
                        tool_call_ids=list(r.tool_call_ids or []),
                        rejected_hypotheses=r.rejected_hypotheses,
                        total_hypotheses=r.total_hypotheses,
                        evidence=[
                            EvidenceItem(
                                e.id,
                                e.tool,
                                e.summary,
                                dict(e.data),
                                e.untrusted,
                                list(e.services or []),
                                list(e.injection_flags or []),
                            )
                            for e in ev
                        ],
                        hypotheses=[
                            Hypothesis(
                                h.id,
                                RootCause(h.root_cause),
                                h.statement,
                                h.confidence,
                                list(h.supporting_evidence or []),
                                list(h.contradicting_evidence or []),
                                h.rationale,
                                list(h.affected_components or []),
                            )
                            for h in hy
                        ],
                    )
                )

            return out

    # ---- plans -------------------------------------------------------------

    def save_plan(self, p: RemediationPlan) -> None:
        with self._tx() as s:
            s.merge(
                m.RemediationPlanRow(
                    id=p.id,
                    incident_id=p.incident_id,
                    attempt=p.attempt,
                    root_cause=p.root_cause.value,
                    created_at=p.created_at,
                    summary=p.summary,
                    verification_passed=p.verification_passed,
                )
            )

            s.flush()

            s.execute(
                delete(m.RemediationActionRow).where(
                    m.RemediationActionRow.plan_id == p.id
                )
            )

            s.add_all(
                m.RemediationActionRow(
                    id=a.id,
                    plan_id=p.id,
                    position=i,
                    tool=a.tool,
                    args=a.args,
                    risk=a.risk.name,
                    rationale=a.rationale,
                    expected_effect=a.expected_effect,
                    fingerprint=a.fingerprint,
                    status=a.status.value,
                    requires_approval=a.requires_approval,
                    policy_reasons=a.policy_reasons,
                    approval_id=a.approval_id,
                    result=a.result,
                    executed_at=a.executed_at,
                )
                for i, a in enumerate(p.actions)
            )

    def plans(self, incident_id: str) -> list[RemediationPlan]:
        with self._tx() as s:
            out = []

            for r in s.scalars(
                select(m.RemediationPlanRow)
                .where(m.RemediationPlanRow.incident_id == incident_id)
                .order_by(
                    m.RemediationPlanRow.attempt,
                    m.RemediationPlanRow.created_at,
                )
            ):
                acts = s.scalars(
                    select(m.RemediationActionRow)
                    .where(m.RemediationActionRow.plan_id == r.id)
                    .order_by(m.RemediationActionRow.position)
                )

                out.append(
                    RemediationPlan(
                        r.id,
                        r.incident_id,
                        r.attempt,
                        RootCause(r.root_cause),
                        r.created_at,
                        [
                            RemediationAction(
                                a.id,
                                a.tool,
                                dict(a.args),
                                RiskLevel[a.risk],
                                a.rationale,
                                a.expected_effect,
                                a.fingerprint,
                                ActionStatus(a.status),
                                a.requires_approval,
                                list(a.policy_reasons or []),
                                a.approval_id,
                                dict(a.result or {}),
                                a.executed_at,
                            )
                            for a in acts
                        ],
                        r.summary,
                        r.verification_passed,
                    )
                )

            return out

    # ---- approvals ---------------------------------------------------------

    @staticmethod
    def _to_appr(r: m.ApprovalRow) -> Approval:
        return Approval(
            r.id,
            r.incident_id,
            r.plan_id,
            r.action_id,
            r.fingerprint,
            r.tool,
            dict(r.args),
            RiskLevel[r.risk],
            r.requested_at,
            r.expires_at,
            ApprovalStatus(r.status),
            r.decided_by,
            r.decided_at,
            r.comment,
            r.consumed_at,
        )

    def save_approval(self, a: Approval) -> None:
        with self._tx() as s:
            s.merge(
                m.ApprovalRow(
                    id=a.id,
                    incident_id=a.incident_id,
                    plan_id=a.plan_id,
                    action_id=a.action_id,
                    fingerprint=a.fingerprint,
                    tool=a.tool,
                    args=a.args,
                    risk=a.risk.name,
                    status=a.status.value,
                    requested_at=a.requested_at,
                    expires_at=a.expires_at,
                    decided_by=a.decided_by,
                    decided_at=a.decided_at,
                    comment=a.comment,
                    consumed_at=a.consumed_at,
                )
            )

    def transition_approval(self, approval_id: str, *, expected: ApprovalStatus, status: ApprovalStatus,
                            decided_by: str | None = None, decided_at: Any = None,
                            comment: str | None = None) -> bool:
        """Single conditional UPDATE: only one concurrent caller can move the approval out of `expected`."""
        values: dict[str, Any] = {"status": status.value}
        if decided_by is not None:
            values["decided_by"] = decided_by
        if decided_at is not None:
            values["decided_at"] = decided_at
        if comment is not None:
            values["comment"] = comment
        with self._tx() as s:
            result = s.execute(
                update(m.ApprovalRow)
                .where(
                    m.ApprovalRow.id == approval_id,
                    m.ApprovalRow.status == expected.value,
                )
                .values(**values)
            )
            if result.rowcount:
                return True
            if s.get(m.ApprovalRow, approval_id) is None:
                raise NotFoundError("approval not found", approval_id=approval_id)
            return False

    def consume_approval(self, approval_id: str, at: Any) -> bool:
        """Single conditional UPDATE: concurrent consumers cannot both win the same approval."""
        with self._tx() as s:
            result = s.execute(
                update(m.ApprovalRow)
                .where(
                    m.ApprovalRow.id == approval_id,
                    m.ApprovalRow.status == ApprovalStatus.APPROVED.value,
                )
                .values(status=ApprovalStatus.CONSUMED.value, consumed_at=at)
            )
            if result.rowcount:
                return True
            if s.get(m.ApprovalRow, approval_id) is None:
                raise NotFoundError("approval not found", approval_id=approval_id)
            return False

    def get_approval(self, approval_id: str) -> Approval:
        with self._tx() as s:
            row = s.get(m.ApprovalRow, approval_id)

            if row is None:
                raise NotFoundError(
                    "approval not found",
                    approval_id=approval_id,
                )

            return self._to_appr(row)

    def approvals(self, incident_id: str) -> list[Approval]:
        with self._tx() as s:
            q = (
                select(m.ApprovalRow)
                .where(m.ApprovalRow.incident_id == incident_id)
                .order_by(
                    m.ApprovalRow.requested_at,
                    m.ApprovalRow.id,
                )
            )

            return [self._to_appr(r) for r in s.scalars(q)]

    # ---- tool calls & runs -------------------------------------------------

    def add_tool_call(self, c: ToolCallRecord) -> None:
        with self._tx() as s:
            s.add(
                m.ToolCallRow(
                    id=c.id,
                    incident_id=c.incident_id,
                    agent_run_id=c.agent_run_id,
                    tool=c.tool,
                    args=c.args,
                    risk=c.risk.name,
                    principal=c.principal,
                    status=c.status.value,
                    started_at=c.started_at,
                    duration_ms=c.duration_ms,
                    error=c.error,
                    result_summary=c.result_summary,
                )
            )

    def tool_calls(self, incident_id: str) -> list[ToolCallRecord]:
        with self._tx() as s:
            return [
                ToolCallRecord(
                    r.id,
                    r.tool,
                    dict(r.args),
                    RiskLevel[r.risk],
                    r.principal,
                    ToolCallStatus(r.status),
                    r.started_at,
                    r.duration_ms,
                    r.incident_id,
                    r.agent_run_id,
                    r.error,
                    r.result_summary,
                )
                for r in s.scalars(
                    select(m.ToolCallRow)
                    .where(m.ToolCallRow.incident_id == incident_id)
                    .order_by(m.ToolCallRow.seq)
                )
            ]

    def save_agent_run(self, run: AgentRun) -> None:
        with self._tx() as s:
            s.merge(
                m.AgentRunRow(
                    id=run.id,
                    incident_id=run.incident_id,
                    started_at=run.started_at,
                    ended_at=run.ended_at,
                    status=run.status,
                    steps=run.steps,
                    llm_calls=run.llm_calls,
                    degraded=run.degraded,
                    notes=list(run.notes),
                )
            )

    def agent_runs(self, incident_id: str) -> list[AgentRun]:
        with self._tx() as s:
            return [
                AgentRun(
                    r.id,
                    r.incident_id,
                    r.started_at,
                    r.status,
                    r.steps,
                    r.llm_calls,
                    r.degraded,
                    r.ended_at,
                    list(r.notes or []),
                )
                for r in s.scalars(
                    select(m.AgentRunRow)
                    .where(m.AgentRunRow.incident_id == incident_id)
                    .order_by(m.AgentRunRow.started_at)
                )
            ]


class SqlAuditSink:
    """Append-only audit table. UNIQUE(prev_hash) makes a forked chain impossible:
    the loser gets ConcurrencyError and AuditLogger re-reads the head and retries.

    When called inside `SqlAlchemyRepository.transaction()`, reads and writes join that same
    session, so an approval transition and its audit row commit or roll back together.
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    @contextmanager
    def _session(self) -> Iterator[Session]:
        ambient = _AMBIENT.get()
        if ambient is not None:
            yield ambient
            return
        with self._sf.begin() as s:
            yield s

    @staticmethod
    def _row(r: dict[str, Any]) -> m.AuditLogRow:
        return m.AuditLogRow(
            id=r["id"],
            timestamp=r.get("timestamp", ""),
            actor=r.get("actor", ""),
            action=r.get("action", ""),
            outcome=r.get("outcome", ""),
            resource_type=r.get("resource_type", ""),
            resource_id=r.get("resource_id", ""),
            incident_id=r.get("incident_id"),
            details=r.get("details", {}),
            prev_hash=r["prev_hash"],
            hash=r["hash"],
        )

    def append(self, r: dict[str, Any]) -> None:
        ambient = _AMBIENT.get()
        if ambient is not None:
            # A savepoint keeps the enclosing transaction usable after a stale-head conflict, so
            # AuditLogger can re-read the head and retry without rolling back the approval change.
            try:
                with ambient.begin_nested():
                    ambient.add(self._row(r))
                    ambient.flush()
            except IntegrityError as exc:
                raise ConcurrencyError("audit chain head moved", prev_hash=r["prev_hash"]) from exc
            return
        try:
            with self._sf.begin() as s:
                s.add(self._row(r))
        except IntegrityError as exc:
            raise ConcurrencyError(
                "audit chain head moved",
                prev_hash=r["prev_hash"],
            ) from exc

    def all(self) -> list[dict[str, Any]]:
        with self._session() as s:
            return [
                dict(
                    id=a.id,
                    timestamp=a.timestamp,
                    actor=a.actor,
                    action=a.action,
                    outcome=a.outcome,
                    resource_type=a.resource_type,
                    resource_id=a.resource_id,
                    incident_id=a.incident_id,
                    details=dict(a.details or {}),
                    prev_hash=a.prev_hash,
                    hash=a.hash,
                )
                for a in s.scalars(
                    select(m.AuditLogRow).order_by(m.AuditLogRow.seq)
                )
            ]

    def last_hash(self) -> str:
        with self._session() as s:
            return (
                s.scalar(
                    select(m.AuditLogRow.hash)
                    .order_by(m.AuditLogRow.seq.desc())
                    .limit(1)
                )
                or "0" * 64
            )


__all__ = ["SqlAlchemyRepository", "SqlAuditSink", "make_session_factory"]

