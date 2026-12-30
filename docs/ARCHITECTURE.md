# RootLens — Architecture

## Layering (enforced by `scripts/lint.py`)

```
cli / core / evaluation ─┐   composition roots: may import anything
integrations ────────────┤   infrastructure adapters (SQLAlchemy, Redis, FastAPI, OpenAI, OTel, LangGraph)
adapters · simulation ───┘   in-memory + simulated implementations of the ports
────────────────────────────────────────────────────────────────────────────────────────────
agent · tools · llm · security · ingestion · correlation · state_machine · approvals · audit …   DOMAIN
models · enums · errors · ports · telemetry · config · runtime                                   KERNEL (no rootlens imports of upper layers)
```
Rules checked mechanically: no domain module imports `adapters`, `simulation` or `integrations`; no import cycles
(66 modules checked). Swapping PostgreSQL/Redis/an LLM/real telemetry only touches the composition root.

## Ports (the seams)

| Port | In-memory implementation | Infrastructure implementation |
|---|---|---|
| `Repository` | `InMemoryRepository` (copy-on-read/write, optimistic concurrency) | `SqlAlchemyRepository` |
| `KeyValueStore` (idempotency keys, locks, counters, LLM cache) | `InMemoryKeyValueStore` (TTL via clock) | `RedisKeyValueStore` |
| `WorkQueue` | `InMemoryQueue` | `RedisWorkQueue` |
| `AuditSink` | `InMemoryAuditSink` | `SqlAuditSink` (UNIQUE prev_hash) |
| `LLMProvider` | `MockLLMProvider`, `FaultyLLMProvider` | `OpenAICompatibleProvider` |
| `TelemetrySource` / `ActionExecutor` | `SimulationEnvironment` | *none exist; real ones are future work* |
| `Tracer` | `NoopTracer`, `RecordingTracer` | `OtelTracer` |
| `Clock` | `SimClock`, `ScaledClock`, `SystemClock` | — |

`Runtime` carries two clocks: the simulation clock for the workflow and simulator, and `wall_clock` (`SystemClock`
in production) for JWT expiry, approval expiry and rate limiting. Simulation acceleration can therefore never
shorten a security deadline, and `production` refuses `ROOTLENS_SIM_SPEED != 1`.

`tests/contract/contracts.py` defines executable contracts for Repository, KeyValueStore, WorkQueue and AuditSink. They pass
for the in-memory adapters; the same classes are wired to the SQL/Redis adapters and run against real PostgreSQL 16 and
Redis 7 in `tests/integration/` (60 passed, 0 skipped on the P0 branch, 2026-12-24; 58 passed in the historical Stages 2–4 runs).

## Life of an event

1. `IngestionService.ingest` — strict validation (type/enum/regex/size/timezone/future-skew) → idempotency (`set_nx` on a
   content hash or caller `event_id`; released again if later steps crash so retries are never swallowed).
2. Context-only events (deployments, severity INFO) are stored, not turned into incidents; they are attached to a later
   incident whose services are ≤ 2 hops away within a 15-minute look-back.
3. Under a correlation lock, `CorrelationEngine` scores the event against each open incident
   (0.35 time + 0.35 graph affinity + 0.20 event-type affinity + 0.10 severity compatibility; hard gates: inside the time
   window and graph-related). The open set and every incident's event types are read in two queries, not one per
   incident (Stage 5 removed a `1 + N` fan-out from this serial section; see
   [STAGE5_PERFORMANCE_REPORT.md](STAGE5_PERFORMANCE_REPORT.md)). Match → merge (adds services, raises severity); else new incident + an outbox intent written
   in the **same transaction** as the incident and its timeline (see [TRANSACTIONAL_OUTBOX.md](TRANSACTIONAL_OUTBOX.md)).
   The outbox dispatcher publishes that intent after the commit, at least once.
4. `IncidentProcessor` takes a fenced, renewable per-incident lease (`<owner>:<epoch>`), runs `IncidentWorkflow`, retries
   unexpected crashes, dead-letters after `max_retries` and marks the incident `FAILED`. Terminal incidents and
   already-leased incidents are skipped; a lease lost mid-run makes the guard refuse further writes (see
   [MULTI_WORKER_SAFETY.md](MULTI_WORKER_SAFETY.md)).
5. The workflow advances one state handler at a time (below). At `WAITING_FOR_APPROVAL` it **pauses** (no thread blocks);
   `decide()` + the processor/sweeper resumes it. Approval decisions, expiry and consumption use atomic conditional
   repository updates (`transition_approval` / `consume_approval`), so only one concurrent decision wins. The
   transition and its `approval_decision` / `approval_expired` audit row are written inside one
   `Repository.transaction()`: in PostgreSQL `SqlAuditSink` joins the ambient session and uses a savepoint for a
   chain-head retry, while the in-memory adapter snapshots state and buffers audit rows. An audit failure rolls back
   both changes. `reconcile()` rescues incidents lost to a worker crash.

## State machine

```mermaid
---
title: RootLens incident state machine
---
stateDiagram-v2
    [*] --> DETECTED
    DETECTED --> TRIAGING
    TRIAGING --> INVESTIGATING
    INVESTIGATING --> HYPOTHESIS_GENERATED
    HYPOTHESIS_GENERATED --> ROOT_CAUSE_IDENTIFIED
    HYPOTHESIS_GENERATED --> INVESTIGATING: ambiguous (bounded rounds)
    ROOT_CAUSE_IDENTIFIED --> REMEDIATION_PLANNED
    REMEDIATION_PLANNED --> WAITING_FOR_APPROVAL: policy says human
    REMEDIATION_PLANNED --> REMEDIATING: within autonomous limits
    REMEDIATION_PLANNED --> VERIFYING: no action needed (false alarm)
    WAITING_FOR_APPROVAL --> REMEDIATING: approved
    WAITING_FOR_APPROVAL --> REMEDIATION_PLANNED: rejected → next playbook option
    REMEDIATING --> VERIFYING
    REMEDIATING --> REMEDIATION_PLANNED: action failed → next option
    VERIFYING --> RECOVERED: N healthy checks
    VERIFYING --> REMEDIATION_PLANNED: unhealthy → next option
    VERIFYING --> INVESTIGATING: options exhausted → exclude failed cause
    RECOVERED --> [*]
    ESCALATED --> [*]
    FAILED --> [*]
```
Any non-terminal state may go to `ESCALATED` or `FAILED`. Terminal states have no exits for the agent; only a human
(`human=True`) can mark an incident `RECOVERED` (manual resolve). Every transition is validated, written to the timeline and
the audit chain, and persisted with optimistic concurrency. An ingestion merge racing a workflow write is reconciled
(only if the state is unchanged); a competing *workflow* writer is never overwritten.

## Bounded loops (infinite loops are impossible by construction)

`max_agent_steps=60` · `max_investigation_rounds=2` · `max_remediation_attempts=3` · `max_tool_calls_per_investigation=30` ·
`max_retries=3` · per-call LLM and tool timeouts · circuit breaker (3 failures → open 30 s) · approval TTL 30 min.
Counters are persisted on the incident, so they hold across resumed runs and worker restarts.

## Failure behaviour (tested unless marked)

| Failure | Behaviour |
|---|---|
| LLM timeout / 5xx / malformed JSON / schema violation | retry with backoff → circuit breaker → rule-based fallback, incident marked **degraded** (all state changes then need approval) |
| LLM cites non-existent evidence | whole output distrusted → rule-based reasoner, degraded |
| LLM disagrees with the independent rule engine | flagged; close call ⇒ ambiguous ⇒ widen investigation ⇒ escalate (no action) |
| LLM proposes unknown / mutating tool during investigation | dropped, audited, incident tainted |
| Tool timeout | retried with backoff (read-only); mutating timeouts are not blindly retried |
| Remediation action fails | next playbook option, else escalate |
| Verification fails | next option → re-investigate excluding the failed cause → escalate |
| Duplicate event / duplicate processing | idempotency key / per-incident lock |
| Worker crash after claim | the message stays in the consumer-group pending list and is re-claimed by `XAUTOCLAIM`; `reconcile()` covers anything the sweeper sees stale (tested) |
| Worker crash between commit and publish | the outbox intent is committed with the incident, so the dispatcher publishes it later; nothing is lost (tested) |
| Worker loses its lease mid-run | the fenced guard refuses every further mutation (`LockLostError`), no failure is recorded, and the delivery stays pending for the new owner (tested) |
| Redis unreachable while publishing | the outbox row stays `PENDING` with exponential backoff, then `FAILED` + audit + counter after `ROOTLENS_QUEUE_OUTBOX_MAX_ATTEMPTS` (tested) |
| Two workers claim the same incident | one fenced lease wins; the other defers and leaves the delivery unacknowledged — no lock is force-broken (tested) |
| Unexpected exception in a handler | processor retries, then DLQ + `FAILED` (tested) |
| Audit write fails during an approval decision/expiry | the transition and audit row are in one transaction, so the approval stays `PENDING` and no audit row is committed; a retry then succeeds with an intact chain (tested in memory and on PostgreSQL) |
| Redis / PostgreSQL unavailable | Worker retries connection-level failures with bounded backoff + jitter and stays alive; non-transient errors still terminate. API startup retries transient failures with bounded backoff while `/healthz` stays 200 and `/readyz` stays 503, and becomes ready when the dependency returns. Queue delivery is **at-least-once** (Redis Streams + consumer group); duplicates are handled by idempotent processing, never by claiming exactly-once. |

## Key design decisions

* **The queue intent is part of the state change.** An incident and its `outbox_events` row commit together, so
  "persisted but never queued" is not a reachable state; publishing afterwards is at-least-once and idempotent.
* **Fenced leases, never force-break.** A stale worker cannot write after another worker takes over, because every
  mutation checks a lease token that only the current owner can renew.
* **Trim only what is provably settled.** Stream retention has no `MAXLEN`; an explicit `XTRIM MINID` boundary keeps
  every pending entry.

* **LLM never chooses actions.** Root cause → fixed playbook → policy. Removes the largest class of agent risk.
* **Signals before prose.** Deterministic extraction turns tool output into named, citable facts; the LLM sees app-authored
  summaries, never raw logs in trusted context.
* **Explicit state machine over a framework.** LangGraph would add checkpointing/graph tooling, not safety; an adapter over
  the same `advance()` is provided (unverified) rather than making the core depend on it.
* **Simulation as a first-class port implementation**, deterministic (CRC-based noise, virtual clock): scenarios are exact
  regression tests *and* evaluation fixtures.
* **Hash-chained audit** so tampering/deletion is detectable; shared sinks use a UNIQUE `prev_hash` + retry so the chain can't fork.
* **Wall time for security, simulation time for the world.** JWT, approval and rate-limit deadlines use the wall clock;
  simulation speed cannot shorten them, and production rejects acceleration.
* **An approval decision and its audit record are one transaction.** The conditional status update and the audit
  append commit or roll back together in PostgreSQL and in the in-memory adapter.
