"""Shared test fixtures (stdlib unittest; pytest can collect these too)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from rootlens.adapters.memory import InMemoryAuditSink, InMemoryKeyValueStore, InMemoryQueue, InMemoryRepository  # noqa: E402
from rootlens.audit import AuditLogger  # noqa: E402
from rootlens.config import Settings  # noqa: E402
from rootlens.correlation import CorrelationEngine  # noqa: E402
from rootlens.graph import default_topology  # noqa: E402
from rootlens.ingestion import IngestionService  # noqa: E402
from rootlens.observability import MetricsRegistry  # noqa: E402
from rootlens.runtime import Runtime, SequentialIds, SimClock  # noqa: E402
from rootlens.state_machine import IncidentStateMachine  # noqa: E402


@dataclass
class Stack:
    clock: SimClock
    wall_clock: SimClock
    rt: Runtime
    repo: InMemoryRepository
    kv: InMemoryKeyValueStore
    queue: InMemoryQueue
    sink: InMemoryAuditSink
    audit: AuditLogger
    metrics: MetricsRegistry
    graph: Any
    settings: Settings
    ingestion: IngestionService
    sm: IncidentStateMachine

    def event(self, source="payment-api", event_type="http_5xx_spike", severity="high", offset_s=0.0, **meta):
        return {"source": source, "event_type": event_type, "severity": severity,
                "timestamp": (self.clock.now() + timedelta(seconds=offset_s)).isoformat(),
                "metadata": meta or {"error_rate": 0.38}}


def make_stack() -> Stack:
    clock = SimClock()
    wall_clock = SimClock()
    rt = Runtime(clock, SequentialIds(), wall_clock=wall_clock)
    repo, kv, queue, sink = InMemoryRepository(), InMemoryKeyValueStore(clock), InMemoryQueue(), InMemoryAuditSink()
    audit = AuditLogger(sink, rt)
    metrics = MetricsRegistry()
    graph = default_topology()
    settings = Settings()
    ing = IngestionService(repo, kv, queue, rt, audit, CorrelationEngine(graph, settings.correlation), settings, metrics)
    return Stack(clock, wall_clock, rt, repo, kv, queue, sink, audit, metrics, graph, settings, ing,
                 IncidentStateMachine(repo, rt, audit, metrics))


__all__ = ["make_stack", "Stack", "timedelta"]


# ---- tool-level stack ---------------------------------------------------------------------------
from rootlens.approvals import ApprovalService  # noqa: E402
from rootlens.simulation.environment import SimulationEnvironment  # noqa: E402
from rootlens.simulation.scenarios import SimulationEngine  # noqa: E402
from rootlens.tools.builtin import ToolDeps, register_builtin_tools  # noqa: E402
from rootlens.tools.policy import ActionPolicy  # noqa: E402
from rootlens.tools.registry import ToolRegistry  # noqa: E402


@dataclass
class ToolStack:
    base: Stack
    env: SimulationEnvironment
    engine: SimulationEngine
    approvals: ApprovalService
    registry: ToolRegistry

    def __getattr__(self, item):
        return getattr(self.base, item)

    def run_scenario(self, name: str):
        run = self.engine.trigger(name)
        self.engine.play(run, self.base.ingestion.ingest)
        return run


def make_tool_stack() -> ToolStack:
    base = make_stack()
    env = SimulationEnvironment(base.clock)
    approvals = ApprovalService(base.repo, base.rt, base.audit, base.settings.limits.approval_ttl_s)
    policy = ActionPolicy(base.settings.policy, base.settings.limits.max_remediation_attempts)
    reg = ToolRegistry(base.repo, base.rt, base.audit, policy, approvals, base.metrics)
    register_builtin_tools(reg, ToolDeps(env, env, base.graph, base.repo, base.rt))
    return ToolStack(base, env, SimulationEngine(env, base.clock), approvals, reg)
