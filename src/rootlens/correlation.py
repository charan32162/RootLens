"""Deterministic event correlation (runs BEFORE any LLM is involved).

An incoming event is merged into an open incident when a weighted score of
  time proximity, dependency-graph affinity, event-type affinity and severity compatibility
passes a threshold. Hard gates: the event must fall within the time window of the incident and
the services must be related in the dependency graph. Every decision is explainable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rootlens.config import CorrelationConfig
from rootlens.enums import EventType as ET
from rootlens.graph import DependencyGraph
from rootlens.models import Event, Incident

_PERF = {ET.HTTP_5XX_SPIKE.value, ET.LATENCY_SPIKE.value}
_DEPLOY = {ET.DEPLOYMENT_COMPLETED.value, ET.DEPLOYMENT_FAILED.value}
_PAIRS: dict[frozenset[str], float] = {
    frozenset({ET.REDIS_FAILURE.value, ET.QUEUE_BACKLOG.value}): 0.8,
    frozenset({ET.REDIS_FAILURE.value, ET.WORKER_CRASH.value}): 0.8,
    frozenset({ET.MEMORY_PRESSURE.value, ET.WORKER_CRASH.value}): 0.8,
    frozenset({ET.MEMORY_PRESSURE.value, ET.CPU_SPIKE.value}): 0.8,
    frozenset({ET.DB_CONNECTION_SATURATION.value, ET.DB_CONNECTION_FAILURE.value}): 0.9,
    frozenset({ET.DEPENDENCY_FAILURE.value, ET.LATENCY_SPIKE.value}): 0.8,
    frozenset({ET.AUTH_FAILURE.value, ET.HTTP_5XX_SPIKE.value}): 0.8,
}


def type_affinity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if a in _PERF and b in _PERF:
        return 0.9
    pair = frozenset({a, b})
    if pair in _PAIRS:
        return _PAIRS[pair]
    if a in _DEPLOY or b in _DEPLOY:
        return 0.7                    # a deployment can plausibly cause any symptom
    if a in _PERF or b in _PERF:
        return 0.7                    # user-visible symptoms co-occur with most root events
    return 0.3


def severity_compat(a: int, b: int) -> float:
    diff = abs(a - b)
    return 1.0 if diff <= 1 else 0.5 if diff == 2 else 0.2


@dataclass
class CorrelationDecision:
    matched: bool
    incident_id: str | None = None
    score: float = 0.0
    components: dict[str, float] = field(default_factory=dict)
    reason: str = ""


class CorrelationEngine:
    def __init__(self, graph: DependencyGraph, config: CorrelationConfig | None = None) -> None:
        self._graph = graph
        self._cfg = config or CorrelationConfig()

    def _service_affinity(self, source: str, services: list[str]) -> float:
        best = 0.0
        for s in services:
            best = max(best, 1.0 if s == source else self._graph.affinity(source, s))
        return best

    def score(self, event: Event, incident: Incident, incident_types: list[str]) -> CorrelationDecision:
        gap = 0.0
        if event.timestamp > incident.last_event_at:
            gap = (event.timestamp - incident.last_event_at).total_seconds()
        elif event.timestamp < incident.first_event_at:
            gap = (incident.first_event_at - event.timestamp).total_seconds()
        if gap > self._cfg.window_s:
            return CorrelationDecision(False, incident.id, 0.0, {"time": 0.0}, "outside time window")
        time_s = 1.0 - gap / self._cfg.window_s
        svc_s = self._service_affinity(event.source, incident.affected_services)
        if svc_s == 0.0:
            return CorrelationDecision(False, incident.id, 0.0, {"time": time_s, "service": 0.0},
                                       "services unrelated in dependency graph")
        type_s = max((type_affinity(event.event_type, t) for t in incident_types), default=0.3)
        sev_s = severity_compat(int(event.severity), int(incident.severity))
        total = 0.35 * time_s + 0.35 * svc_s + 0.20 * type_s + 0.10 * sev_s
        comps = {"time": round(time_s, 3), "service": round(svc_s, 3), "type": round(type_s, 3),
                 "severity": round(sev_s, 3)}
        matched = total >= self._cfg.threshold
        return CorrelationDecision(matched, incident.id, round(total, 3), comps,
                                   "score above threshold" if matched else "score below threshold")

    def best_match(self, event: Event, open_incidents: list[tuple[Incident, list[str]]]) -> CorrelationDecision:
        best = CorrelationDecision(False, None, 0.0, {}, "no open incidents")
        for incident, types in open_incidents:
            decision = self.score(event, incident, types)
            if decision.matched and decision.score > best.score:
                best = decision
        return best

    def related_context(self, incident_services: list[str], context_events: list[Event]) -> list[Event]:
        """Context events (e.g. deployments) relevant to an incident, by graph distance <= 2."""
        out = []
        for ev in context_events:
            if self._service_affinity(ev.source, incident_services) >= 0.7:
                out.append(ev)
        return out
