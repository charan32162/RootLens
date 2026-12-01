"""Remediation planning. The LLM never picks actions: root cause -> fixed playbook -> policy check.

Targets come from application-computed signals (service names that came from telemetry), never from log text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rootlens.enums import ActionStatus, PolicyEffect, RootCause
from rootlens.errors import ToolValidationError
from rootlens.models import Incident, Principal, RemediationAction, RemediationPlan, action_fingerprint
from rootlens.runtime import Runtime
from rootlens.tools.policy import ActionPolicy
from rootlens.tools.registry import ToolRegistry
from rootlens.tools.schemas import ToolContext


@dataclass
class Candidate:
    tool: str
    args: dict[str, Any]
    rationale: str
    expected_effect: str


def playbook(root_cause: RootCause, sig: dict[str, Any]) -> list[Candidate]:
    g = lambda k: sig.get(k, {})            # noqa: E731
    match root_cause:
        case RootCause.BAD_DEPLOYMENT:
            d = g("recent_deployment")
            return [Candidate("simulate_rollback", {"service": d["service"]},
                              f"Roll back {d['service']} from {d['version']} to the previous version",
                              "error rate and latency return to baseline")] if d.get("service") else []
        case RootCause.DB_CONNECTION_EXHAUSTION:
            top = g("db_saturated").get("top_consumer")
            out = [Candidate("simulate_service_restart", {"service": top},
                             f"Restart {top} to release leaked database connections", "connections return to baseline")] if top else []
            d = g("recent_deployment")
            if d.get("service"):
                out.append(Candidate("simulate_rollback", {"service": d["service"]}, "Roll back the recent deployment", "leak removed"))
            return out
        case RootCause.REDIS_OUTAGE:
            return [Candidate("simulate_service_restart", {"service": "redis"}, "Restart Redis", "Redis accepts connections; dependents recover")]
        case RootCause.MEMORY_LEAK:
            svc = g("memory_growth").get("service")
            return [Candidate("simulate_service_restart", {"service": svc}, f"Restart {svc} to reclaim leaked memory",
                              "memory returns to baseline (temporary until the leak is fixed)")] if svc else []
        case RootCause.QUEUE_BACKLOG:
            q = g("queue_backlog")
            if not q.get("service"):
                return []
            target = min(20, max(6, int(q.get("replicas", 2)) * 3))
            return [Candidate("simulate_scale_workers", {"service": q["service"], "replicas": target},
                              f"Scale {q['service']} to {target} workers to drain the backlog", "queue depth falls to baseline"),
                    Candidate("simulate_clear_queue", {"service": q["service"]},
                              "Drop queued jobs (data loss) if scaling is insufficient", "queue empties")]
        case RootCause.DEPENDENCY_TIMEOUT:
            f = g("flag_enabled_recently")
            return [Candidate("simulate_disable_feature_flag", {"service": f["service"], "flag": f["flag"]},
                              f"Disable feature flag {f['flag']} that routes traffic to the slow dependency",
                              "latency returns to baseline")] if f.get("service") else []
        case RootCause.AUTH_CONFIG_FAILURE:
            c = g("credential_changed")
            return [Candidate("simulate_rotate_config", {"service": c["service"]}, f"Rotate the credentials/config of {c['service']}",
                              "authentication succeeds again")] if c.get("service") else []
    return []   # FALSE_ALARM and UNKNOWN: no automated action


class RemediationPlanner:
    def __init__(self, registry: ToolRegistry, policy: ActionPolicy, runtime: Runtime) -> None:
        self._reg, self._policy, self._rt = registry, policy, runtime

    def build_plan(self, inc: Incident, sig: dict[str, Any], attempts_before: int, prior_plans: list[RemediationPlan]) -> RemediationPlan | None:
        """Next untried candidate for the incident's root cause, annotated with the policy decision.
        Returns None when the playbook is exhausted (caller escalates / re-investigates)."""
        assert inc.root_cause is not None
        attempt = len(prior_plans) + 1
        if inc.root_cause == RootCause.FALSE_ALARM:
            if any(not p.actions for p in prior_plans):
                return None
            return RemediationPlan(self._rt.new_id("plan"), inc.id, attempt, inc.root_cause, self._rt.now(), [],
                                   "No remediation required: the anomaly resolved on its own. Verifying health.")
        ctx = ToolContext(Principal.agent(), inc.id, confidence=inc.root_cause_confidence, tainted=inc.tainted,
                          degraded=inc.degraded, remediation_attempts=attempts_before)
        for cand in playbook(inc.root_cause, sig):
            spec = self._reg.get(cand.tool)
            try:
                args = spec.validate(cand.args)
            except ToolValidationError:
                continue
            fp = action_fingerprint(inc.id, cand.tool, args)
            if fp in inc.tried_actions:
                continue
            decision = self._policy.decide(spec, args, ctx, approval_valid=False)
            if decision.effect == PolicyEffect.DENY:
                continue
            action = RemediationAction(
                id=self._rt.new_id("act"), tool=cand.tool, args=args, risk=spec.risk, rationale=cand.rationale,
                expected_effect=cand.expected_effect, fingerprint=fp,
                requires_approval=decision.effect == PolicyEffect.REQUIRE_APPROVAL, policy_reasons=decision.reasons,
                status=ActionStatus.PLANNED)
            return RemediationPlan(self._rt.new_id("plan"), inc.id, attempt, inc.root_cause, self._rt.now(), [action],
                                   f"{cand.rationale} ({spec.risk.name}, "
                                   f"{'needs human approval' if action.requires_approval else 'autonomous'})")
        return None
