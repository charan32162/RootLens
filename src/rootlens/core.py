"""RootLensCore: composition root + facade. Assembles the domain with simulated infrastructure adapters.

Swapping adapters (PostgreSQL repository, Redis store/queue, OpenAI provider, real telemetry/executor)
happens only here (or in the integration layer's equivalent builder); domain modules are untouched.
"""

from __future__ import annotations

from typing import Any

from rootlens.adapters.memory import InMemoryAuditSink, InMemoryKeyValueStore, InMemoryQueue, InMemoryRepository
from rootlens.agent.evidence import EvidenceCollector
from rootlens.agent.outbox import OutboxDispatcher
from rootlens.agent.processor import IncidentProcessor, consumer_id
from rootlens.agent.reasoning import ReasoningService
from rootlens.agent.remediation import RemediationPlanner
from rootlens.agent.verification import Verifier
from rootlens.agent.workflow import IncidentWorkflow, RunOutcome
from rootlens.approvals import ApprovalService
from rootlens.audit import AuditLogger
from rootlens.config import Settings
from rootlens.correlation import CorrelationEngine
from rootlens.enums import IncidentState, Role
from rootlens.errors import NotFoundError
from rootlens.graph import DependencyGraph, default_topology
from rootlens.ingestion import IngestionService, IngestResult
from rootlens.llm.mock import MockLLMProvider
from rootlens.llm.provider import LLMProvider
from rootlens.llm.structured import StructuredLLMClient
from rootlens.models import Incident, Principal
from rootlens.observability import MetricsRegistry, NoopTracer, Tracer
from rootlens.reporting import build_report, report_json, report_markdown
from rootlens.resilience import CircuitBreaker, DeadLetterQueue
from rootlens.runtime import Clock, IdFactory, Runtime, SequentialIds, SimClock
from rootlens.security.auth import require_role
from rootlens.simulation.environment import SimulationEnvironment
from rootlens.simulation.scenarios import ScenarioRun, SimulationEngine
from rootlens.state_machine import IncidentStateMachine
from rootlens.tools.builtin import ToolDeps, register_builtin_tools
from rootlens.tools.policy import ActionPolicy
from rootlens.tools.registry import ToolRegistry


class RootLensCore:
    def __init__(self, *, settings: Settings, runtime: Runtime, repo: Any, kv: Any, queue: Any, sink: Any, graph: DependencyGraph,
                 telemetry: Any, executor: Any, provider: LLMProvider, work: Any = None,
                 engine: SimulationEngine | None = None, env: SimulationEnvironment | None = None,
                 tracer: Tracer | None = None, uow: Any = None, outbox: Any = None) -> None:
        self.tracer: Tracer = tracer or NoopTracer()
        self.settings, self.rt, self.repo, self.kv, self.queue, self.graph = settings, runtime, repo, kv, queue, graph
        # `queue` serves simulation commands and dead letters; `work` delivers incidents reliably.
        self.work = work if work is not None else (queue if hasattr(queue, "claim") else InMemoryQueue())
        self.metrics = MetricsRegistry()
        self.audit = AuditLogger(sink, runtime)
        self.sm = IncidentStateMachine(repo, runtime, self.audit, self.metrics)
        self.env, self.engine, self.provider = env, engine, provider
        self.approvals = ApprovalService(repo, runtime, self.audit, settings.limits.approval_ttl_s)
        self.policy = ActionPolicy(settings.policy, settings.limits.max_remediation_attempts)
        self.registry = ToolRegistry(repo, runtime, self.audit, self.policy, self.approvals, self.metrics, tracer=self.tracer)
        register_builtin_tools(self.registry, ToolDeps(telemetry, executor, graph, repo, runtime), settings.limits.tool_timeout_s)
        # Transactional outbox. The store is auto-detected so every composition (including the
        # in-memory test core) exercises the same write path; ROOTLENS_QUEUE_OUTBOX_ENABLED=0 is
        # the rollback lever back to "persist, then enqueue".
        owner = consumer_id()
        outbox_store = outbox if outbox is not None else (
            repo if hasattr(repo, "add_outbox_event") else None)
        self.outbox: OutboxDispatcher | None = None
        if outbox_store is not None and settings.queue.outbox_enabled:
            self.outbox = OutboxDispatcher(
                outbox_store, self.work, runtime, self.audit, owner=owner,
                max_attempts=settings.queue.outbox_max_attempts,
                base_delay_s=settings.queue.outbox_retry_base_s,
                max_delay_s=settings.queue.outbox_retry_max_s,
                lease_s=settings.queue.outbox_lease_s, metrics=self.metrics)
        self.ingestion = IngestionService(repo, kv, self.work, runtime, self.audit,
                                          CorrelationEngine(graph, settings.correlation), settings, self.metrics,
                                          uow=uow if uow is not None else (outbox_store or repo),
                                          outbox=outbox_store if self.outbox is not None else None,
                                          dispatcher=self.outbox)
        self.owner = owner
        self.breaker = CircuitBreaker(runtime.clock, failure_threshold=3, reset_timeout_s=30, name="llm")
        self.llm = StructuredLLMClient(provider, runtime, self.audit, breaker=self.breaker, retries=settings.limits.max_retries,
                                       timeout_s=settings.limits.llm_timeout_s, metrics=self.metrics, cache=kv,
                                       cache_ttl_s=settings.llm_cache_ttl_s, model=settings.llm_model, tracer=self.tracer)
        reasoning = ReasoningService(self.llm, self.registry, graph, telemetry, settings, self.audit, runtime, self.metrics)
        self.workflow = IncidentWorkflow(
            repo, runtime, self.audit, self.sm, self.registry, self.approvals, reasoning,
            EvidenceCollector(self.registry, repo, runtime, self.audit, settings.limits),
            RemediationPlanner(self.registry, self.policy, runtime), Verifier(self.registry, runtime, settings.limits),
            settings, self.metrics, self.tracer)
        self.dlq = DeadLetterQueue(queue)
        self.processor = IncidentProcessor(repo, kv, self.work, self.dlq, self.workflow, runtime, self.audit,
                                           settings, self.metrics, consumer=owner,
                                           visibility_timeout_s=settings.queue.visibility_timeout_s,
                                           retry_base_s=settings.queue.retry_base_s,
                                           retry_max_s=settings.queue.retry_max_s,
                                           lock_ttl_s=settings.queue.lock_ttl_s,
                                           lock_renew_s=settings.queue.lock_renew_s)

    @classmethod
    def build_simulated(cls, *, provider: LLMProvider | None = None, settings: Settings | None = None,
                        clock: Clock | None = None, ids: IdFactory | None = None, tracer: Tracer | None = None,
                        wall_clock: Clock | None = None) -> "RootLensCore":
        clock = clock or SimClock()
        env = SimulationEnvironment(clock)
        queue = InMemoryQueue()
        return cls(settings=settings or Settings(), runtime=Runtime(clock, ids or SequentialIds(),
                                                                     wall_clock=wall_clock), repo=InMemoryRepository(),
                   kv=InMemoryKeyValueStore(clock), queue=queue, work=queue, sink=InMemoryAuditSink(),
                   graph=default_topology(), telemetry=env, executor=env, provider=provider or MockLLMProvider(),
                   engine=SimulationEngine(env, clock), env=env, tracer=tracer)

    # ---- facade ------------------------------------------------------------------------------------
    def ingest(self, raw: dict[str, Any], **kw: Any) -> IngestResult:
        return self.ingestion.ingest(raw, **kw)

    def process_pending(self) -> list[RunOutcome]:
        return self.processor.process_all()

    def trigger_scenario(self, name: str) -> tuple[ScenarioRun, list[IngestResult]]:
        if self.engine is None:
            raise RuntimeError("no simulation engine configured")
        run = self.engine.trigger(name)
        return run, self.engine.play(run, self.ingest)

    def decide(self, incident_id: str, approval_id: str, principal: Principal, approve: bool, comment: str = "",
               resume: bool = True) -> RunOutcome | None:
        appr = self.repo.get_approval(approval_id)
        if appr.incident_id != incident_id:
            raise NotFoundError("approval does not belong to this incident", approval_id=approval_id)
        self.approvals.decide(approval_id, principal, approve, comment)
        return self.processor.process_incident(incident_id) if resume else None

    def resolve(self, incident_id: str, principal: Principal, note: str = "") -> Incident:
        require_role(principal, Role.OPERATOR)
        inc = self.repo.get_incident(incident_id)
        inc.resolution_summary = f"Manually resolved by {principal.id}: {note}"[:500]
        return self.sm.transition(inc, IncidentState.RECOVERED, reason=inc.resolution_summary, actor=principal.id, human=True)

    def report(self, incident_id: str) -> dict[str, Any]:
        return build_report(self.repo, self.audit, incident_id)

    def report_markdown(self, incident_id: str) -> str:
        return report_markdown(self.report(incident_id))

    def report_json(self, incident_id: str) -> str:
        return report_json(self.report(incident_id))
