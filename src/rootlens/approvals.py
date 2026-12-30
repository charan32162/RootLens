"""Human-approval workflow. Approvals are bound to one exact action (tool + args + incident), expire,
are single-use, and can only be granted by a human OPERATOR/ADMIN - never by the agent."""

from __future__ import annotations

import threading
from datetime import timedelta

from rootlens.audit import AuditLogger
from rootlens.enums import ApprovalStatus, Role
from rootlens.errors import ApprovalError, PermissionDeniedError
from rootlens.models import Approval, Principal, RemediationAction, RemediationPlan
from rootlens.ports import Repository
from rootlens.runtime import Runtime


class ApprovalService:
    def __init__(self, repo: Repository, runtime: Runtime, audit: AuditLogger, ttl_s: float = 1800.0) -> None:
        self._repo, self._rt, self._audit, self._ttl = repo, runtime, audit, ttl_s
        self._lock = threading.RLock()

    def request(self, plan: RemediationPlan, action: RemediationAction) -> Approval:
        with self._lock:
            for existing in self._repo.approvals(plan.incident_id):
                if existing.fingerprint == action.fingerprint and existing.status in (
                        ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
                    return existing
            now = self._rt.wall_now()
            appr = Approval(id=self._rt.new_id("appr"), incident_id=plan.incident_id, plan_id=plan.id,
                            action_id=action.id, fingerprint=action.fingerprint, tool=action.tool,
                            args=dict(action.args), risk=action.risk, requested_at=now,
                            expires_at=now + timedelta(seconds=self._ttl))
            with self._repo.transaction():
                self._repo.save_approval(appr)
                self._audit.record(actor="rootlens-agent", action="approval_requested", outcome="pending",
                                   resource_type="approval", resource_id=appr.id, incident_id=plan.incident_id,
                                   details={"tool": action.tool, "args": action.args, "risk": action.risk.name})
            return appr

    def decide(self, approval_id: str, principal: Principal, approve: bool, comment: str = "") -> Approval:
        with self._lock:
            appr = self._repo.get_approval(approval_id)
            if principal.is_agent or principal.role not in (Role.OPERATOR, Role.ADMIN):
                self._audit.record(actor=principal.id, action="approval_decision", outcome="denied",
                                   resource_type="approval", resource_id=approval_id,
                                   incident_id=appr.incident_id, details={"reason": "insufficient role"})
                raise PermissionDeniedError("only an operator or admin can decide approvals", principal=principal.id)
            now = self._rt.wall_now()
            if now >= appr.expires_at:
                # Expiry is also a conditional PENDING transition so it cannot overwrite a decision.
                with self._repo.transaction():
                    expired = self._repo.transition_approval(
                        approval_id, expected=ApprovalStatus.PENDING, status=ApprovalStatus.EXPIRED
                    )
                    if expired:
                        self._audit.record(actor=principal.id, action="approval_decision", outcome="expired",
                                           resource_type="approval", resource_id=approval_id,
                                           incident_id=appr.incident_id)
                if expired:
                    raise ApprovalError("approval request has expired", approval_id=approval_id)
                current = self._repo.get_approval(approval_id)
                raise ApprovalError(f"approval is already {current.status.value}", approval_id=approval_id)
            target = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            accepted_comment = comment[:500]
            # One conditional UPDATE decides the winner and commits with its audit record atomically;
            # the loser never records a decision audit.
            with self._repo.transaction():
                won = self._repo.transition_approval(
                    approval_id, expected=ApprovalStatus.PENDING, status=target,
                    decided_by=principal.id, decided_at=now, comment=accepted_comment,
                )
                if won:
                    self._audit.record(actor=principal.id, action="approval_decision",
                                       outcome="approved" if approve else "rejected", resource_type="approval",
                                       resource_id=approval_id, incident_id=appr.incident_id,
                                       details={"tool": appr.tool, "args": appr.args, "comment": accepted_comment})
            if not won:
                current = self._repo.get_approval(approval_id)
                raise ApprovalError(f"approval is already {current.status.value}", approval_id=approval_id)
            appr.status, appr.decided_by, appr.decided_at, appr.comment = (
                target, principal.id, now, accepted_comment
            )
            return appr

    def validate_for_execution(self, approval: Approval | None, fingerprint: str) -> str | None:
        """Return None if `approval` authorises exactly this action now, else the reason it does not."""
        if approval is None:
            return "no approval supplied"
        try:
            current = self._repo.get_approval(approval.id)       # never trust the caller's copy
        except Exception:                                         # noqa: BLE001 - unknown id
            return "approval not found"
        if current.fingerprint != fingerprint:
            return "approval does not match this action"
        if current.status != ApprovalStatus.APPROVED:
            return f"approval is {current.status.value}"
        if self._rt.wall_now() >= current.expires_at:
            return "approval expired"
        return None

    def consume(self, approval_id: str) -> bool:
        """Single-use and race-free: one conditional UPDATE decides the winner across processes."""
        with self._lock:
            return self._repo.consume_approval(approval_id, self._rt.wall_now())

    def expire_pending(self, incident_id: str) -> int:
        """Atomically expire every still-pending approval of an incident (used on escalation)."""
        with self._lock:
            expired = 0
            for appr in self._repo.approvals(incident_id):
                if appr.status != ApprovalStatus.PENDING:
                    continue
                with self._repo.transaction():
                    if not self._repo.transition_approval(
                        appr.id, expected=ApprovalStatus.PENDING, status=ApprovalStatus.EXPIRED
                    ):
                        continue
                    self._audit.record(actor="system", action="approval_expired", outcome="expired",
                                       resource_type="approval", resource_id=appr.id,
                                       incident_id=incident_id)
                    expired += 1
            return expired

    def expire_stale(self, incident_id: str) -> list[Approval]:
        with self._lock:
            now, expired = self._rt.wall_now(), []
            for appr in self._repo.approvals(incident_id):
                if appr.status == ApprovalStatus.PENDING and now >= appr.expires_at:
                    with self._repo.transaction():
                        if not self._repo.transition_approval(
                            appr.id, expected=ApprovalStatus.PENDING, status=ApprovalStatus.EXPIRED
                        ):
                            continue
                        self._audit.record(actor="system", action="approval_expired", outcome="expired",
                                           resource_type="approval", resource_id=appr.id,
                                           incident_id=incident_id)
                    appr.status = ApprovalStatus.EXPIRED
                    expired.append(appr)
            return expired

    def pending(self, incident_id: str) -> list[Approval]:
        return [a for a in self._repo.approvals(incident_id) if a.status == ApprovalStatus.PENDING]
