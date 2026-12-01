"""Tool risk policy: decides ALLOW / REQUIRE_APPROVAL / DENY for every tool call.

The same engine is consulted when a remediation plan is built (to know which actions will need a human)
AND again, independently, when the registry executes the call - so a bug or a manipulated planner can
never bypass the gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rootlens.config import PolicyConfig
from rootlens.enums import PolicyEffect, RiskLevel, Role
from rootlens.tools.schemas import ToolContext, ToolSpec


@dataclass
class PolicyDecision:
    effect: PolicyEffect
    reasons: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.effect == PolicyEffect.ALLOW


class ActionPolicy:
    def __init__(self, config: PolicyConfig | None = None, max_remediation_attempts: int = 3) -> None:
        self.config = config or PolicyConfig()
        self._max_attempts = max_remediation_attempts

    def decide(self, spec: ToolSpec, args: dict[str, Any], ctx: ToolContext, approval_valid: bool = False) -> PolicyDecision:
        cfg, principal = self.config, ctx.principal
        if spec.risk == RiskLevel.FORBIDDEN:
            return PolicyDecision(PolicyEffect.DENY, [f"{spec.name} is a FORBIDDEN tool and can never be executed"])
        if spec.risk == RiskLevel.READ_ONLY:
            if principal.is_agent or principal.role >= Role.VIEWER:
                return PolicyDecision(PolicyEffect.ALLOW, ["read-only tool"])
            return PolicyDecision(PolicyEffect.DENY, ["unknown principal role"])

        # ---- state-changing tools ----
        if not principal.is_agent:
            if principal.role < Role.OPERATOR:
                return PolicyDecision(PolicyEffect.DENY, [f"role {principal.role.name} cannot run state-changing tools"])
            return PolicyDecision(PolicyEffect.ALLOW, [f"executed directly by human {principal.role.name.lower()} {principal.id}"])

        if ctx.remediation_attempts >= self._max_attempts:
            return PolicyDecision(PolicyEffect.DENY, ["remediation attempt budget exhausted"])
        if approval_valid:
            return PolicyDecision(PolicyEffect.ALLOW, ["valid human approval for this exact action"])

        reasons: list[str] = []
        if spec.risk > cfg.autonomous_max_risk:
            reasons.append(f"{spec.risk.name} exceeds the autonomous limit ({cfg.autonomous_max_risk.name})")
        if ctx.tainted and cfg.approval_when_tainted:
            reasons.append("incident observations contained suspected prompt-injection content")
        if ctx.degraded and cfg.approval_when_degraded:
            reasons.append("LLM reasoning was unavailable or invalid (degraded mode)")
        if ctx.confidence < cfg.min_confidence_autonomous:
            reasons.append(f"root-cause confidence {ctx.confidence:.2f} < {cfg.min_confidence_autonomous:.2f}")
        target = args.get(spec.service_arg) if spec.service_arg else None
        if target in cfg.protected_services:
            reasons.append(f"{target} is a protected service")
        if reasons:
            return PolicyDecision(PolicyEffect.REQUIRE_APPROVAL, reasons)
        return PolicyDecision(PolicyEffect.ALLOW, ["within autonomous policy limits"])
