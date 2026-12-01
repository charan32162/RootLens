"""Evidence collection: executes an (already validated) read-only investigation plan through the registry."""

from __future__ import annotations

from typing import Any

from rootlens import signals
from rootlens.audit import AuditLogger
from rootlens.config import AgentLimits
from rootlens.enums import RiskLevel, ToolCallStatus
from rootlens.models import EvidenceItem, Incident, Investigation, Principal, TimelineEntry
from rootlens.ports import Repository
from rootlens.runtime import Runtime
from rootlens.tools.registry import ToolRegistry
from rootlens.tools.schemas import ToolContext


class EvidenceCollector:
    def __init__(self, registry: ToolRegistry, repo: Repository, runtime: Runtime, audit: AuditLogger,
                 limits: AgentLimits) -> None:
        self._reg, self._repo, self._rt, self._audit, self._limits = registry, repo, runtime, audit, limits

    def collect(self, inc: Incident, inv: Investigation, steps: list[dict[str, Any]], agent_run_id: str) -> None:
        """Run up to `max_tool_calls_per_investigation` steps; append EvidenceItems to `inv`. Mutates `inc.tainted`."""
        ctx = ToolContext(principal=Principal.agent(), incident_id=inc.id, agent_run_id=agent_run_id)
        n = len(inv.evidence)
        for step in steps[: self._limits.max_tool_calls_per_investigation]:
            tool, args = step["tool"], step.get("args", {})
            if not self._reg.has(tool) or self._reg.get(tool).risk != RiskLevel.READ_ONLY:
                continue                                   # defence in depth: planner already filtered these
            result = None
            for attempt in range(1, self._limits.max_retries + 1):
                result = self._reg.execute(tool, args, ctx)
                inv.tool_call_ids.append(result.tool_call_id)
                if result.status != ToolCallStatus.TIMEOUT or attempt == self._limits.max_retries:
                    break
                self._rt.clock.sleep(0.5 * 2 ** (attempt - 1))   # exponential backoff on timeouts only
            assert result is not None
            if not result.ok or result.data is None:
                continue
            n += 1
            item = EvidenceItem(
                id=f"E{n}", tool=tool, summary=signals.summarize(tool, args, result.data),
                data={"args": args, "result": result.data}, untrusted=result.untrusted,
                services=[args["service"]] if "service" in args else [], injection_flags=list(result.injection_flags))
            inv.evidence.append(item)
            if result.injection_flags and not inc.tainted:
                inc.tainted = True
                self._audit.record(actor="rootlens-agent", action="prompt_injection_detected", outcome="tainted",
                                   resource_type="incident", resource_id=inc.id, incident_id=inc.id,
                                   details={"tool": tool, "flags": result.injection_flags, "evidence_id": item.id})
                self._repo.append_timeline(TimelineEntry(
                    id=self._rt.new_id("tl"), incident_id=inc.id, timestamp=self._rt.now(), kind="security",
                    message="Untrusted logs contained prompt-injection content; treated as data. "
                            "All state-changing actions now require human approval.",
                    actor="rootlens-agent", details={"flags": result.injection_flags}))
