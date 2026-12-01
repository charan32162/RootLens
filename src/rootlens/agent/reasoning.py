"""LLM-backed reasoning steps with strict validation and a rule-based degraded-mode fallback.

Guarantees: the LLM output is schema-validated; it can never lower severity below what monitoring reported;
it can only propose existing READ_ONLY tools; every hypothesis must cite evidence ids that really exist;
on any LLM failure we fall back to deterministic heuristics and mark the incident `degraded`
(which forces human approval for state-changing actions).
"""

from __future__ import annotations

from typing import Any

from rootlens import heuristics
from rootlens.audit import AuditLogger
from rootlens.config import Settings
from rootlens.enums import Category, RiskLevel, RootCause, Severity
from rootlens.errors import CircuitOpenError, LLMError
from rootlens.graph import DependencyGraph
from rootlens.llm import tasks
from rootlens.llm.prompts import build_request
from rootlens.llm.provider import UntrustedBlock
from rootlens.llm.structured import StructuredLLMClient
from rootlens.models import Event, EvidenceItem, Hypothesis, Incident, Investigation
from rootlens.observability import MetricsRegistry
from rootlens.runtime import Runtime
from rootlens.security.injection import sanitize_value
from rootlens.telemetry import TelemetrySource
from rootlens.tools.registry import ToolRegistry


class ReasoningService:
    def __init__(self, llm: StructuredLLMClient, registry: ToolRegistry, graph: DependencyGraph,
                 telemetry: TelemetrySource, settings: Settings, audit: AuditLogger, runtime: Runtime,
                 metrics: MetricsRegistry | None = None) -> None:
        self._llm, self._reg, self._graph, self._tel = llm, registry, graph, telemetry
        self._settings, self._audit, self._rt, self._metrics = settings, audit, runtime, metrics

    # ---- helpers ---------------------------------------------------------------------------------
    def _ask(self, inc: Incident, task: str, state: dict[str, Any], run_id: str, *, untrusted: tuple[UntrustedBlock, ...] = (),
             catalog: tuple[dict[str, Any], ...] = ()) -> tuple[dict[str, Any], bool]:
        req = build_request(task, state, tasks.SCHEMAS[task], untrusted=untrusted, tool_catalog=catalog,
                            token_budget=self._settings.prompt_token_budget, model=self._settings.llm_model)
        try:
            return self._llm.call(req, incident_id=inc.id, agent_run_id=run_id), False
        except (LLMError, CircuitOpenError) as exc:
            self._audit.record(actor="rootlens-agent", action="llm_degraded", outcome="fallback", incident_id=inc.id,
                               resource_type="incident", resource_id=inc.id,
                               details={"task": task, "error": f"{type(exc).__name__}: {exc}"[:300]})
            if self._metrics:
                self._metrics.inc("llm_fallbacks_total", task=task)
            return heuristics.run(task, state), True

    # ---- triage ----------------------------------------------------------------------------------
    def triage(self, inc: Incident, events: list[Event], run_id: str) -> tuple[dict[str, Any], bool]:
        state = {
            "incident": {"id": inc.id, "severity": inc.severity.label, "services": inc.affected_services,
                         "first_event_at": inc.first_event_at.isoformat()},
            "events": [{"type": e.event_type, "source": e.source, "severity": e.severity.label,
                        "numbers": {k: v for k, v in e.metadata.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}}
                       for e in events],
            "dependents": {s: sorted(self._graph.dependents(s)) for s in inc.affected_services if self._graph.has(s)},
        }
        untrusted = (UntrustedBlock("event_metadata", str([sanitize_value(e.metadata) for e in events])),)
        out, degraded = self._ask(inc, tasks.TRIAGE, state, run_id, untrusted=untrusted)
        known = set(self._tel.services())
        out["affected_services"] = [s for s in out["affected_services"] if s in known] or list(inc.affected_services)
        out["severity"] = Severity(max(Severity.parse(out["severity"]), inc.severity)).label   # LLM cannot downgrade
        return out, degraded

    # ---- investigation plan ----------------------------------------------------------------------
    def plan_investigation(self, inc: Incident, round_no: int, run_id: str) -> tuple[list[dict[str, Any]], bool]:
        services = [{"name": s, "kind": self._tel.snapshot(s).kind,
                     "dependencies": sorted(self._graph.direct_dependencies(s)) if self._graph.has(s) else []}
                    for s in inc.affected_services]
        state = {"incident": {"id": inc.id, "severity": inc.severity.label}, "category": (inc.category or Category.UNKNOWN).value,
                 "round": round_no, "max_steps": self._settings.limits.max_tool_calls_per_investigation, "services": services}
        catalog = tuple(self._reg.catalog(max_risk=RiskLevel.READ_ONLY))
        out, degraded = self._ask(inc, tasks.PLAN_INVESTIGATION, state, run_id, catalog=catalog)
        safe: list[dict[str, Any]] = []
        rejected: list[str] = []
        for step in out["steps"]:
            tool = step["tool"]
            if self._reg.has(tool) and self._reg.get(tool).risk == RiskLevel.READ_ONLY:
                safe.append({"tool": tool, "args": step.get("args", {}), "reason": step.get("reason", "")})
            else:
                rejected.append(tool)
        if rejected:   # a model proposing non-read-only/unknown tools during investigation is itself a red flag
            inc.tainted = True
            self._audit.record(actor="rootlens-agent", action="llm_disallowed_tool_proposed", outcome="rejected",
                               resource_type="incident", resource_id=inc.id, incident_id=inc.id, details={"tools": rejected})
        return safe, degraded

    # ---- hypotheses ------------------------------------------------------------------------------
    def hypotheses(self, inc: Incident, inv: Investigation, signal_map: dict[str, Any], run_id: str) -> bool:
        """Fill `inv.hypotheses`. Returns True if degraded (LLM unusable / fallback)."""
        state = {"incident": {"id": inc.id, "severity": inc.severity.label, "services": inc.affected_services},
                 "signals": signal_map,
                 "evidence_index": [{"id": e.id, "tool": e.tool, "summary": e.summary} for e in inv.evidence]}
        samples = "\n".join(f"[{e.id}] " + "; ".join(f"{m['level']} x{m['count']}: {m['message']}" for m in e.data["result"]["top_messages"])
                            for e in inv.evidence if e.tool == "query_recent_logs")
        out, degraded = self._ask(inc, tasks.GENERATE_HYPOTHESES, state, run_id,
                                  untrusted=(UntrustedBlock("log_samples", samples,
                                                            tuple(signal_map["injection_suspected"].get("flags", []))),))
        valid_ids = {e.id for e in inv.evidence}
        kept: list[Hypothesis] = []
        total = len(out["hypotheses"])
        for i, h in enumerate(out["hypotheses"]):
            cited = set(h["supporting_evidence"]) | set(h["contradicting_evidence"])
            if not cited <= valid_ids:      # hallucinated citation -> reject the whole hypothesis
                self._audit.record(actor="rootlens-agent", action="hypothesis_rejected", outcome="hallucinated_evidence",
                                   incident_id=inc.id, details={"root_cause": h["root_cause"], "unknown_ids": sorted(cited - valid_ids)})
                continue
            kept.append(Hypothesis(
                id=self._rt.new_id("hyp"), root_cause=RootCause(h["root_cause"]), statement=h["statement"],
                confidence=round(float(h["confidence"]), 3), supporting_evidence=list(h["supporting_evidence"]),
                contradicting_evidence=list(h["contradicting_evidence"]), rationale=h.get("rationale", ""),
                affected_components=list(h.get("affected_components", []))))
        inv.total_hypotheses, inv.rejected_hypotheses = total, total - len(kept)
        if not kept or inv.rejected_hypotheses:   # any hallucinated citation => model output is unreliable: use rules
            fallback = heuristics.hypotheses(state)["hypotheses"]
            kept = [Hypothesis(self._rt.new_id("hyp"), RootCause(h["root_cause"]), h["statement"], h["confidence"],
                               h["supporting_evidence"], h["contradicting_evidence"], h["rationale"], h["affected_components"])
                    for h in fallback]
            degraded = True
        kept.sort(key=lambda h: -h.confidence)
        if not degraded:                      # independent cross-check: LLM top-1 vs rule-based top-1
            rule_top = heuristics.hypotheses(state)["hypotheses"][0]
            if rule_top["confidence"] >= 0.6 and rule_top["root_cause"] != kept[0].root_cause.value:
                degraded = True
                self._audit.record(actor="rootlens-agent", action="llm_heuristic_disagreement", outcome="flagged",
                                   incident_id=inc.id, details={"llm": kept[0].root_cause.value, "rules": rule_top["root_cause"]})
        inv.hypotheses = kept
        return degraded


def evidence_by_id(inv: Investigation) -> dict[str, EvidenceItem]:
    return {e.id: e for e in inv.evidence}
