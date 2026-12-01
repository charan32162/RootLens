"""Verification loop: after remediation, wait, then require N consecutive healthy checks vs baseline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rootlens.config import AgentLimits
from rootlens.models import Principal
from rootlens.runtime import Runtime
from rootlens.tools.registry import ToolRegistry
from rootlens.tools.schemas import ToolContext


@dataclass
class VerificationOutcome:
    passed: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    failed_services: list[str] = field(default_factory=list)


class Verifier:
    def __init__(self, registry: ToolRegistry, runtime: Runtime, limits: AgentLimits) -> None:
        self._reg, self._rt, self._limits = registry, runtime, limits

    def verify(self, incident_id: str, services: list[str], agent_run_id: str) -> VerificationOutcome:
        ctx = ToolContext(Principal.agent(), incident_id, agent_run_id)
        self._rt.clock.sleep(self._limits.verify_wait_s)             # let the system settle
        outcome = VerificationOutcome(passed=True)
        for i in range(self._limits.verify_checks):
            failed: list[str] = []
            for svc in services:
                res = self._reg.execute("verify_service_health", {"service": svc}, ctx)
                ok = res.ok and res.data is not None and res.data["healthy"] and res.data["within_baseline"]
                outcome.checks.append({"check": i + 1, "service": svc, "passed": bool(ok),
                                       "violations": res.data["violations"] if res.data else [],
                                       "metrics": res.data["metrics"] if res.data else {}})
                if not ok:
                    failed.append(svc)
            if failed:                                               # fail fast: no point waiting for more checks
                outcome.passed, outcome.failed_services = False, failed
                return outcome
            if i < self._limits.verify_checks - 1:
                self._rt.clock.sleep(self._limits.verify_interval_s)
        return outcome
