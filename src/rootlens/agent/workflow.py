"""Incident workflow: an explicit state machine driven by one handler per state.

DETECTED -> TRIAGING -> INVESTIGATING -> HYPOTHESIS_GENERATED -> ROOT_CAUSE_IDENTIFIED -> REMEDIATION_PLANNED
  -> [WAITING_FOR_APPROVAL ->] REMEDIATING -> VERIFYING -> RECOVERED | ESCALATED | FAILED

Safety properties enforced here: every loop is bounded (agent steps, investigation rounds, remediation
attempts, tool calls); verification gates RECOVERED; escalation is the default when anything is unclear.
The graph is implemented directly (no framework) so each transition is unit-testable; a LangGraph
adapter would wrap these same handlers (see integrations/langgraph_adapter.py).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from rootlens import signals as signal_mod
from rootlens.agent.evidence import EvidenceCollector
from rootlens.agent.fencing import guard as fence_guard
from rootlens.agent.rca import select_root_cause
from rootlens.agent.reasoning import ReasoningService
from rootlens.agent.remediation import RemediationPlanner
from rootlens.agent.verification import Verifier
from rootlens.approvals import ApprovalService
from rootlens.audit import AuditLogger
from rootlens.config import Settings
from rootlens.enums import ActionStatus, ApprovalStatus, Category, IncidentState as S, Severity, ToolCallStatus
from rootlens.models import (
    AgentRun,
    Incident,
    Investigation,
    Principal,
    RemediationPlan,
    RemediationAction,
    TimelineEntry,
    ToolCallRecord,
    action_fingerprint,
)
from rootlens.observability import MetricsRegistry, NoopTracer, Tracer, bind_context, reset_context
from rootlens.ports import Repository
from rootlens.runtime import Runtime
from rootlens.state_machine import IncidentStateMachine
from rootlens.tools.registry import ToolRegistry
from rootlens.tools.schemas import ToolContext

AGENT = "rootlens-agent"


class PausedForApproval(Exception):
    """Raised when the workflow must wait for a human decision (not an error)."""


@dataclass
class RunOutcome:
    incident_id: str
    state: S
    status: str            # COMPLETED | ESCALATED | FAILED | PAUSED | NOOP
    steps: int


class IncidentWorkflow:
    def __init__(self, repo: Repository, runtime: Runtime, audit: AuditLogger, sm: IncidentStateMachine,
                 registry: ToolRegistry, approvals: ApprovalService, reasoning: ReasoningService,
                 collector: EvidenceCollector, planner: RemediationPlanner, verifier: Verifier,
                 settings: Settings, metrics: MetricsRegistry | None = None, tracer: Tracer | None = None) -> None:
        self.tracer: Tracer = tracer or NoopTracer()
        self.repo, self.rt, self.audit, self.sm = repo, runtime, audit, sm
        self.reg, self.approvals, self.reasoning = registry, approvals, reasoning
        self.collector, self.planner, self.verifier = collector, planner, verifier
        self.settings, self.limits, self.metrics = settings, settings.limits, metrics
        self._handlers: dict[S, Callable[[Incident, AgentRun], Incident]] = {
            S.DETECTED: self._detected, S.TRIAGING: self._triaging, S.INVESTIGATING: self._investigating,
            S.HYPOTHESIS_GENERATED: self._hypothesis_generated, S.ROOT_CAUSE_IDENTIFIED: self._root_cause_identified,
            S.REMEDIATION_PLANNED: self._remediation_planned, S.WAITING_FOR_APPROVAL: self._waiting,
            S.REMEDIATING: self._remediating, S.VERIFYING: self._verifying,
        }

    # ---- main loop -----------------------------------------------------------------------------
    def run(self, incident_id: str) -> RunOutcome:
        inc = self.repo.get_incident(incident_id)
        if inc.is_terminal:
            return RunOutcome(inc.id, inc.state, "NOOP", 0)
        run = AgentRun(self.rt.new_id("run"), inc.id, self.rt.now())
        self.repo.save_agent_run(run)
        self.audit.record(actor=AGENT, action="agent_run_started", outcome="started", resource_type="agent_run",
                          resource_id=run.id, incident_id=inc.id, details={"state": inc.state})
        status = "COMPLETED"
        token = bind_context(incident_id=inc.id, agent_run_id=run.id)
        try:
            with self.tracer.span("agent.run", incident_id=inc.id, agent_run_id=run.id):
                while not inc.is_terminal:
                    inc = self.advance(inc, run)
        except PausedForApproval:
            status = "PAUSED"
            self.sm.save(inc)                        # persist agent_steps
        finally:
            reset_context(token)
        if status != "PAUSED":
            status = {S.RECOVERED: "COMPLETED", S.ESCALATED: "ESCALATED", S.FAILED: "FAILED"}[inc.state]
        run.status, run.degraded, run.ended_at = status, inc.degraded, self.rt.now()
        self.repo.save_agent_run(run)
        self.audit.record(actor=AGENT, action="agent_run_finished", outcome=status.lower(), resource_type="agent_run",
                          resource_id=run.id, incident_id=inc.id, details={"state": inc.state, "steps": run.steps})
        if self.metrics:
            self.metrics.observe("agent_run_duration_seconds", (run.ended_at - run.started_at).total_seconds(), status=status)
            self.metrics.inc("agent_runs_total", status=status)
            if inc.is_terminal:
                rec = self.metrics.counter_value("incidents_resolved_total", outcome="RECOVERED")
                tot = sum(self.metrics.counter_value("incidents_resolved_total", outcome=o) for o in ("RECOVERED", "ESCALATED", "FAILED"))
                self.metrics.set_gauge("incident_recovery_rate", rec / tot if tot else 0.0)
        return RunOutcome(inc.id, inc.state, status, run.steps)

    def advance(self, inc: Incident, run: AgentRun) -> Incident:
        """Execute exactly one state handler. Public so other orchestrators (e.g. LangGraph) can drive the same logic.
        Raises PausedForApproval when a human decision is needed."""
        # Fencing checkpoint: a worker that lost its incident lease must not start another step.
        fence_guard()
        if inc.agent_steps >= self.limits.max_agent_steps:
            return self._escalate(inc, run, f"agent step budget exhausted ({self.limits.max_agent_steps})")
        inc.agent_steps += 1
        run.steps += 1
        return self._handlers[inc.state](inc, run)

    # ---- helpers ----------------------------------------------------------------------------------
    def _note(self, inc: Incident, kind: str, message: str, **details: object) -> None:
        self.repo.append_timeline(TimelineEntry(self.rt.new_id("tl"), inc.id, self.rt.now(), kind, message, AGENT, details=dict(details)))

    def _go(self, inc: Incident, target: S, reason: str, **details: object) -> Incident:
        return self.sm.transition(inc, target, reason=reason, actor=AGENT, details=dict(details))

    def _escalate(self, inc: Incident, run: AgentRun, reason: str) -> Incident:
        inc.escalation_reason = reason
        for appr in self.approvals.pending(inc.id):          # nothing may stay approvable after escalation
            appr.status = ApprovalStatus.EXPIRED
            self.repo.save_approval(appr)
        self.audit.record(actor=AGENT, action="incident_escalated", outcome="escalated", resource_type="incident",
                          resource_id=inc.id, incident_id=inc.id, details={"reason": reason})
        run.notes.append(f"escalated: {reason}")
        return self._go(inc, S.ESCALATED, f"Escalated to a human: {reason}", cause=reason)

    def _latest_investigation(self, inc: Incident) -> Investigation:
        return self.repo.investigations(inc.id)[-1]

    def _latest_plan(self, inc: Incident) -> RemediationPlan:
        return self.repo.plans(inc.id)[-1]

    def _tool_idempotent(self, name: str) -> bool:
        return not self.reg.has(name) or self.reg.get(name).idempotent

    def _prior_execution(self, inc: Incident, action: RemediationAction) -> ToolCallRecord | None:
        """Durable evidence that this exact action already ran, even if its status write was lost."""
        for call in self.repo.tool_calls(inc.id):
            if call.tool != action.tool or call.status not in (
                    ToolCallStatus.SUCCESS, ToolCallStatus.ERROR, ToolCallStatus.TIMEOUT):
                continue
            if action_fingerprint(inc.id, call.tool, call.args) == action.fingerprint:
                return call
        return None

    def _next_plan(self, inc: Incident) -> RemediationPlan | None:
        """Create & persist the next remediation plan (counts as an attempt); None if budget/playbook exhausted."""
        if inc.remediation_attempts >= self.limits.max_remediation_attempts:
            return None
        sig = self._latest_investigation(inc).signals
        plan = self.planner.build_plan(inc, sig, inc.remediation_attempts, self.repo.plans(inc.id))
        if plan is None:
            return None
        inc.remediation_attempts += 1
        self.repo.save_plan(plan)
        return plan

    # ---- state handlers ---------------------------------------------------------------------------
    def _detected(self, inc: Incident, run: AgentRun) -> Incident:
        return self._go(inc, S.TRIAGING, "agent run started")

    def _triaging(self, inc: Incident, run: AgentRun) -> Incident:
        out, degraded = self.reasoning.triage(inc, self.repo.events_for_incident(inc.id), run.id)
        inc.category, inc.triage = Category(out["category"]), out
        inc.severity = Severity.parse(out["severity"])
        inc.affected_services = list(dict.fromkeys(out["affected_services"]))
        inc.degraded = inc.degraded or degraded
        run.llm_calls += 1
        return self._go(inc, S.INVESTIGATING, f"triaged as {out['category']}/{out['severity']}: {out['impact']}",
                        category=out["category"], degraded=degraded)

    def _investigating(self, inc: Incident, run: AgentRun) -> Incident:
        inc.investigation_rounds += 1
        steps, degraded = self.reasoning.plan_investigation(inc, inc.investigation_rounds, run.id)
        inv = Investigation(self.rt.new_id("inv"), inc.id, inc.investigation_rounds, self.rt.now())
        self.collector.collect(inc, inv, steps, run.id)
        inv.signals = signal_mod.extract(inv.evidence, inc.first_event_at, self.rt.now())
        degraded = self.reasoning.hypotheses(inc, inv, inv.signals, run.id) or degraded
        inv.completed_at = self.rt.now()
        self.repo.save_investigation(inv)
        run.llm_calls += 2
        if degraded and not inc.degraded:
            inc.degraded = True
            self._note(inc, "security", "LLM reasoning unavailable/unreliable: using rule-based fallback; "
                                        "state-changing actions require human approval.")
        return self._go(inc, S.HYPOTHESIS_GENERATED, f"{len(inv.hypotheses)} hypotheses from {len(inv.evidence)} evidence items",
                        round=inv.round, evidence=len(inv.evidence), rejected_hypotheses=inv.rejected_hypotheses)

    def _hypothesis_generated(self, inc: Incident, run: AgentRun) -> Incident:
        inv = self._latest_investigation(inc)
        sel = select_root_cause(inv.hypotheses, set(inc.excluded_root_causes))
        if sel.hypothesis is None:
            if inc.investigation_rounds < self.limits.max_investigation_rounds:
                return self._go(inc, S.INVESTIGATING, f"ambiguous ({sel.reason}); widening the investigation")
            return self._escalate(inc, run, f"no sufficiently confident root cause: {sel.reason}")
        h = sel.hypothesis
        inc.root_cause, inc.root_cause_confidence, inc.root_cause_statement = h.root_cause, h.confidence, h.statement
        return self._go(inc, S.ROOT_CAUSE_IDENTIFIED, f"{h.root_cause.value} ({h.confidence:.2f}): {h.statement}",
                        evidence=h.supporting_evidence)

    def _root_cause_identified(self, inc: Incident, run: AgentRun) -> Incident:
        plan = self._next_plan(inc)
        if plan is None:
            return self._escalate(inc, run, f"no safe remediation available for {inc.root_cause.value if inc.root_cause else 'unknown'}")
        return self._go(inc, S.REMEDIATION_PLANNED, plan.summary, plan_id=plan.id, attempt=plan.attempt)

    def _remediation_planned(self, inc: Incident, run: AgentRun) -> Incident:
        plan = self._latest_plan(inc)
        if not plan.actions:
            return self._go(inc, S.VERIFYING, "no action required; verifying system health")
        needs = [a for a in plan.actions if a.requires_approval]
        if not needs:
            return self._go(inc, S.REMEDIATING, "plan is within autonomous policy limits",
                            actions=[a.tool for a in plan.actions])
        ids = []
        for a in needs:
            a.status = ActionStatus.PENDING_APPROVAL
            ids.append(self.approvals.request(plan, a).id)
            a.approval_id = ids[-1]
        self.repo.save_plan(plan)
        return self._go(inc, S.WAITING_FOR_APPROVAL, "human approval required: " + "; ".join(
            f"{a.tool}({a.args}) because {', '.join(a.policy_reasons)}" for a in needs), approvals=ids)

    def _waiting(self, inc: Incident, run: AgentRun) -> Incident:
        plan = self._latest_plan(inc)
        self.approvals.expire_stale(inc.id)
        mine = [a for a in self.repo.approvals(inc.id) if a.plan_id == plan.id]
        if any(a.status == ApprovalStatus.EXPIRED for a in mine):
            return self._escalate(inc, run, "approval request expired without a decision")
        rejected = [a for a in mine if a.status == ApprovalStatus.REJECTED]
        if rejected:
            for a in plan.actions:
                a.status = ActionStatus.REJECTED if a.approval_id in {r.id for r in rejected} else a.status
                inc.tried_actions.append(a.fingerprint)
            self.repo.save_plan(plan)
            self._note(inc, "approval", f"Operator {rejected[0].decided_by} rejected {rejected[0].tool}: {rejected[0].comment}")
            nxt = self._next_plan(inc)
            if nxt is None:
                return self._escalate(inc, run, "operator rejected the proposed remediation and no alternative remains")
            return self._go(inc, S.REMEDIATION_PLANNED, f"replanned after rejection: {nxt.summary}", plan_id=nxt.id)
        if mine and all(a.status == ApprovalStatus.APPROVED for a in mine):
            return self._go(inc, S.REMEDIATING, "all required approvals granted", approved_by=[a.decided_by for a in mine])
        raise PausedForApproval

    def _remediating(self, inc: Incident, run: AgentRun) -> Incident:
        plan = self._latest_plan(inc)
        approvals = {a.fingerprint: a for a in self.repo.approvals(inc.id) if a.status == ApprovalStatus.APPROVED}
        failed = False
        for action in plan.actions:
            if action.status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED, ActionStatus.DENIED):
                failed = failed or action.status in (ActionStatus.FAILED, ActionStatus.DENIED)
                continue                     # settled by an interrupted earlier attempt: never repeat the side effect
            prior = self._prior_execution(inc, action)
            if prior is not None and prior.status == ToolCallStatus.SUCCESS:
                # The side effect ran but the plan write was lost (crash/DB failure). Treat it as executed
                # and let verification decide whether it actually worked: never repeat the side effect.
                action.status = ActionStatus.SUCCEEDED
                action.result = {"recovered": True, "tool_call_id": prior.id}
                action.executed_at = prior.started_at
                inc.tried_actions.append(action.fingerprint)
                self.repo.save_plan(plan)
                self._note(inc, "remediation_action",
                           f"{action.tool}({action.args}) not repeated: already executed in {prior.id}",
                           tool_call_id=prior.id, recovered=True)
                continue
            if prior is not None and not self._tool_idempotent(action.tool):
                return self._escalate(
                    inc, run, f"{action.tool} ran but its outcome was never persisted; "
                               f"refusing to repeat a non-idempotent action")
            ctx = ToolContext(Principal.agent(), inc.id, run.id, confidence=inc.root_cause_confidence, tainted=inc.tainted,
                              degraded=inc.degraded, remediation_attempts=inc.remediation_attempts - 1,
                              approval=approvals.get(action.fingerprint))
            res = self.reg.execute(action.tool, action.args, ctx)
            inc.tried_actions.append(action.fingerprint)
            action.executed_at = self.rt.now()
            action.result = res.data or {"error": res.error}
            ok = res.ok and bool(res.data and res.data.get("success"))
            action.status = ActionStatus.SUCCEEDED if ok else (ActionStatus.DENIED if not res.ok and res.error
                                                               and res.error.get("code") == "tool_not_authorized" else ActionStatus.FAILED)
            failed = failed or not ok
            # Persist the outcome before the timeline note: if the DB disappears mid-loop, the next attempt
            # sees the settled status and does not execute the action a second time.
            self.repo.save_plan(plan)
            self._note(inc, "remediation_action", f"{action.tool}({action.args}) -> {action.status.value}: {res.summary}",
                       tool_call_id=res.tool_call_id)
            if self.metrics:
                self.metrics.inc("remediation_actions_total", tool=action.tool, outcome=action.status.value)
        self.repo.save_plan(plan)
        if not failed:
            return self._go(inc, S.VERIFYING, "remediation executed; verifying recovery")
        nxt = self._next_plan(inc)
        if nxt is None:
            return self._escalate(inc, run, "remediation action failed and no alternative remains")
        return self._go(inc, S.REMEDIATION_PLANNED, f"action failed; replanned: {nxt.summary}", plan_id=nxt.id)

    def _verifying(self, inc: Incident, run: AgentRun) -> Incident:
        plan = self._latest_plan(inc)
        services = list(dict.fromkeys(inc.affected_services + [a.args["service"] for a in plan.actions if "service" in a.args]))
        out = self.verifier.verify(inc.id, services, run.id)
        plan.verification_passed = out.passed
        self.repo.save_plan(plan)
        self._note(inc, "verification", f"verification {'PASSED' if out.passed else 'FAILED'} for {services}"
                   + ("" if out.passed else f"; unhealthy: {out.failed_services}"), checks=len(out.checks))
        if self.metrics:
            self.metrics.inc("verification_total", result="passed" if out.passed else "failed")
        if out.passed:
            inc.resolution_summary = f"{inc.root_cause.value if inc.root_cause else 'unknown'}: {plan.summary}. Verified healthy."
            return self._go(inc, S.RECOVERED, "verification passed; services healthy at baseline", services=services)
        nxt = self._next_plan(inc)
        if nxt is not None:
            return self._go(inc, S.REMEDIATION_PLANNED, f"verification failed; trying next option: {nxt.summary}", plan_id=nxt.id)
        if inc.root_cause and inc.investigation_rounds < self.limits.max_investigation_rounds \
                and inc.remediation_attempts < self.limits.max_remediation_attempts:
            inc.excluded_root_causes.append(inc.root_cause.value)
            inc.root_cause, inc.root_cause_confidence = None, 0.0
            return self._go(inc, S.INVESTIGATING, "remediation did not restore health; re-investigating without the failed root cause")
        return self._escalate(inc, run, "verification failed and no remediation options remain")
