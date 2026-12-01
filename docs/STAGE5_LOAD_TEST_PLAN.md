# Stage 5 — Load, Failure-Injection and Deployment-Validation Plan

**Status: APPROVED AND EXECUTED (2026-11-30).**
All five load scenarios (A–E), the multi-worker crash/takeover injections and the infrastructure
failure injections ran against the disposable `rootlens-stage5-load` stack. Raw numbers live in
`artifacts/stage5/*.json`; the analysis is in [STAGE5_PERFORMANCE_REPORT](STAGE5_PERFORMANCE_REPORT.md)
and [STAGE5_FAILURE_INJECTION](STAGE5_FAILURE_INJECTION.md). The plan below is kept as approved so the
executed work can be compared with what was promised.

Deviations from the approved plan, recorded here rather than hidden:
- Scenario E was executed twice: `960 incidents at 2/s for 480 s` before the ingest fix and
  `480 incidents at 2/s for 240 s` after it (the full-length re-run did not fit the remaining
  session; the shorter window is labelled in the report).
- `redis-restart` failure injection was dropped after `redis-pause` and `pg-restart` already covered
  connection reset; the remaining injections are listed in the failure report.
- The load runner gained bounded retry (600 s) around Docker CLI calls after the host suspended twice
  mid-run, and re-authenticates when the simulated clock expires its token (documented in §4 of the
  performance report).

---

## 1. Baseline re-verified before designing anything (2026-11-30)

| Check | Result |
|---|---|
| `docker compose ... ps` | `rootlens-api-1` healthy, `rootlens-worker-1` up, `rootlens-postgres-1` healthy, `rootlens-redis-1` healthy |
| `GET /healthz` | `200` |
| `GET /readyz` | `{"status":"ready"}` |
| `alembic current` (api container) | `0002_transactional_outbox (head)` |
| Unit suite (`pytest`, testpaths exclude integration) | `295 passed, 4 skipped, 18 subtests` in 19.07 s |
| `scripts/lint.py` | `107 files, 66 modules: OK` |
| `ruff check src tests scripts` | **127 findings (pre-existing)** — CI masks them with `\|\| true` |
| `mypy src/rootlens --ignore-missing-imports` | **47 errors in 10 files (pre-existing)** — CI masks them with `\|\| true` |
| Docker engine | 29.9.2, 12 CPUs, 7.9 GB RAM, 53 GB free on `E:` |
| Kubernetes | `kubectl` present, **no context/cluster** (Docker Desktop k8s disabled, no kind/minikube) |
| Development data | not read for values, not modified; only `docker compose ps`, `/healthz`, `/readyz`, `alembic current` were called |
| Development state digest (baseline) | `postgres=25e8a0022be0 redis=6e9075297106 combined=9a72812fb22e` → `artifacts/stage5/dev-state-baseline.json` |
| Version control | **no Git repository** in `E:\Downloads\rootlens`; all changes are files on disk, backed up to `artifacts/backups/stage5-pre/` before edits |

No destructive command was issued. The development stack remains exactly as the user left it.

---

## 2. Architecture as tested (verified by reading the code)

```
producer ──POST /api/v1/events|incidents──▶ FastAPI (1 uvicorn process)
                                             │ dedupe key (Redis SET NX)
                                             │ correlation lock (Redis, in-process mutex too)
                                             ▼
                                   T1 transaction (PostgreSQL)
                                   incident + incident_events + timeline + outbox_events
                                             │
                                             ▼
                          OutboxDispatcher (in API after commit, and in worker each tick)
                          claim FOR UPDATE SKIP LOCKED + lease → XADD incidents stream
                                             │
                                             ▼
                    worker process: contract retention → recover_pending (XAUTOCLAIM)
                    → process_all (XREADGROUP) → fenced per-incident lease in Redis
                    → workflow (investigate → plan → approval → execute → verify)
                    → XACK ; failures reschedule in a ZSET or dead-letter
```

Key mechanics that Stage 5 exercises:

- **Delivery** is at-least-once; processing is idempotent; a message is acknowledged only after the run
  finished or a permanent failure was recorded.
- **Fencing**: incident lease token = `<owner>:<epoch>` from an atomic Lua `INCR`; heartbeat renews it;
  `guard()` runs before state transitions and tool execution; a lost lease raises `LockLostError` and the
  delivery stays pending.
- **Outbox**: one queue intent per incident (`event_key = incident:<id>:queued`), claimed with
  `SKIP LOCKED` + lease, at-least-once publish, `DISPATCHED` rows pruned after 7 days.
- **Retention**: no `MAXLEN` on writes; exact `XTRIM MINID` at a provable boundary, otherwise nothing.
- **Simulator**: telemetry and executor are the deterministic simulator in the worker; no adapter touches
  real infrastructure, so "remediation" in every scenario is a simulated state change.

### 2.1 Observability inventory (current state)

| Surface | Exists | Notes |
|---|---|---|
| `GET /healthz` | yes | liveness only, no dependency check |
| `GET /readyz` | yes | probes PG (`list_incidents(set())`) and Redis |
| `GET /metrics` | yes | Prometheus text, **unauthenticated**, **per-process registry** |
| Ingest counters | yes | `events_ingested_total`, `events_duplicate_total`, `events_rejected_total`, `events_correlated_total`, `incidents_created_total` |
| Workflow metrics | yes | `agent_runs_total`, `agent_run_duration_seconds`, `tool_calls_total`, `tool_call_duration_seconds`, `remediation_actions_total`, `verification_total`, `incident_state_transitions_total`, `incidents_resolved_total`, `incident_processing_duration_seconds`, `incident_recovery_rate` |
| Queue/fencing counters | yes (worker process) | `incident_deliveries_acked_total`, `..._recovered_total`, `incident_retries_scheduled_total`, `incidents_dead_lettered_total`, `incident_duplicate_processing_prevented_total`, `incident_lease_lost_total` |
| Outbox metrics | yes (worker process) | `outbox_dispatched_total`, `outbox_dispatch_failed_total`, `outbox_dead_lettered_total`, `outbox_events{status}` gauge |
| LLM metrics | yes | `llm_request_duration_seconds`, `llm_token_usage_total`, `llm_fallbacks_total` |
| Queue depth gauge | **no** | only `ReliableQueue.size()` exists; never exported |
| Redis/PostgreSQL resource metrics | **no** | no exporter, no `INFO`/`pg_stat` scrape |
| Process CPU/memory | **no** | not exported by either process |
| Worker health/metrics endpoint | **no** | worker has no HTTP surface; compose healthcheck disabled |
| Dispatch/queue delay histograms | **no** | only end-to-end `incident_processing_duration_seconds` at resolution |
| Dead-letter depth | **no** | `DeadLetterQueue.size()` exists; never exported |

**Consequence:** the API's `/metrics` cannot show worker-side counters, so Stage 5 must read
worker-side evidence from PostgreSQL (`outbox_events`, `incidents`), Redis (`XINFO GROUPS`, `XLEN`,
`XPENDING`) and the worker's structured JSON logs. Any new metric is proposed only if a required
number cannot be obtained this way (see §8).

---

## 3. Isolation design (Phase 2)

New file: `infra/docker/docker-compose.loadtest.yml`, Compose project **`rootlens-stage5-load`**.

| Item | Value |
|---|---|
| Compose project | `rootlens-stage5-load` (labels never match `rootlens`) |
| PostgreSQL | `postgres-load`, tmpfs data, `127.0.0.1:55433→5432`, DB `rootlens_stage5_load` (verified free) |
| Redis | `redis-load`, disposable named volume `loadtest-redis-data`, `127.0.0.1:56380→6379`, `--requirepass`, AOF `always` (verified free) |
| API | `api-load`, `127.0.0.1:18001→8000` (verified free) |
| Worker | `worker-load`, scalable with `docker compose --scale worker-load=1..3`, no host port |
| Credentials | load-test-only literals inside the load-test compose file, never the dev `.env`, never printed |
| Metrics/clock | `ROOTLENS_SIM_SPEED=20`, mock LLM, `ROOTLENS_ENVIRONMENT=test` |
| Telemetry/executor | simulator only (same code path as dev); no external system is contacted |

Fail-closed guard (`scripts/stage5_guard.py`): every runner refuses to start unless
(a) the API URL is `http://127.0.0.1:18001`, (b) PG is `127.0.0.1:55433` with database
`rootlens_stage5_load`, (c) Redis is `127.0.0.1:56380`, and (d) the containers it is about to
manipulate carry the `com.docker.compose.project=rootlens-stage5-load` label. Any dev/unknown target
aborts with exit code 2 before a single request is sent.

Development-state protection: `scripts/dev_state.py snapshot` before and after every Stage 5 run;
the run fails if the combined development digest changes (same mechanism Stage 2 already uses).

Teardown is `docker compose -p rootlens-stage5-load down --remove-orphans` (no `-v`) plus removal of
the disposable `rootlens-stage5-load_loadtest-redis-data` volume by name. The development project,
its containers and its volumes are never referenced.

---

## 4. Load scenarios (Phase 3) — bounded and configurable

All incidents are created with `POST /api/v1/incidents` (`force_new=True`) so they do not correlate
into one incident; each gets its own outbox intent and its own worker run.

| Case | Incidents | Workers | Offered concurrency | Hard cap |
|---|---|---|---|---|
| A — baseline, sequential | 10 | 1 | 1 | 60 s |
| B — moderate | 50 | 2 | 5 | 180 s |
| C — higher bounded | 100 | 3 | 10 | 300 s |
| D — burst | 50 | 2 | 20 (as fast as accepted) | 120 s |
| E — sustained | ≤ 960 (2/s) | 3 | 5 | 8 min wall clock |

Per-run measurements (already-available sources in brackets):

- **API ingest latency** p50/p95/p99 (client-side httpx timings; HTTP status + error class).
- **End-to-end incident latency** POST → terminal state (`RECOVERED`/`FAILED`), polled from
  `GET /api/v1/incidents/{id}` (`incidents.resolved_at` is on the simulated clock, so wall-clock
  duration is measured by the runner).
- **Outbox dispatch lag** `dispatched_at - created_at` and **pending backlog** (SQL on
  `outbox_events`).
- **Queue backlog** `XINFO GROUPS` (`lag`, `pending`) and `XLEN` on `rootlens:q:incidents`.
- **CPU/memory** per container via `docker stats --no-stream` at a fixed cadence.
- **Errors/retries/dead letters** from structured worker/API logs and `dead-letter` list length.
- **Safety invariants** every run: audit chain verifies, every incident reaches a valid terminal or
  `WAITING_FOR_APPROVAL` state, no incident has two executed actions with the same fingerprint,
  `incident_duplicate_processing_prevented_total` accounted for, no 5xx other than injected outages.

Stop conditions (implemented in the runner, not left to judgement): PG error rate, worker restart
loop, development digest change, queue recovery failing to progress for 60 s, memory growth above a
configured cap, or any unexpected state transition.

---

## 5. Multi-worker and concurrency tests (Phase 4)

1. **1 / 2 / 3 workers** on the same backlog: compare throughput and p95, assert every incident is
   processed exactly once at the state-machine level (one transition chain, one set of actions).
2. **Same-incident contention**: publish the same incident id N times into the stream (duplicate
   messages), 3 workers; assert one run wins, others are deferred (`delivery_deferred_locked`) and
   the message is either re-delivered and acked or left pending, never lost.
3. **Worker SIGKILL mid-run**: kill the worker holding a lease; assert the message stays pending,
   the lease expires, another worker takes over after TTL, and no partial state is visible.
4. **Slow worker / lost renewal**: `docker pause` the lease holder past its TTL, let another worker
   take over under a new epoch, `docker unpause`, and assert the old worker is fenced out
   (`LockLostError`, no writes).
5. **Approval atomicity**: two concurrent `consume_approval` calls on one approval; exactly one wins.
6. **Action idempotency**: repeated processing of the same incident must not re-execute an action
   whose fingerprint was already executed.

Lease timings are shortened **in the load environment only** (`ROOTLENS_QUEUE_LOCK_TTL_S=15`,
`ROOTLENS_QUEUE_LOCK_RENEW_S=5`, `ROOTLENS_QUEUE_VISIBILITY_TIMEOUT_S=10`) so a crash test takes
seconds, not a minute. Production defaults are unchanged.

---

## 6. Outbox stress (Phase 5)

- **Backlog + Redis outage**: stop `redis-load`, ingest 25 incidents (commit succeeds, publish fails),
  assert 25 PENDING and 0 lost incidents, restore Redis, measure clearance time and confirm exactly
  one `XADD` per incident.
- **Dispatcher restart**: SIGKILL the worker during a dispatch loop; assert no row is stuck claimed
  past its lease and that the next worker drains it.
- **Concurrent claims**: 500 outbox rows, 3 dispatchers in parallel; assert claims are disjoint and
  every row ends `DISPATCHED` exactly once.
- **Retry exhaustion → dead letter**: point a *load-test* worker at a closed Redis port with
  `ROOTLENS_QUEUE_OUTBOX_MAX_ATTEMPTS=2`; assert FAILED + `outbox_event_failed` audit entry, then
  `reopen_outbox_event` recovery after Redis returns.
- **Duplicate dispatch is harmless**: force one row back to PENDING after it was published; assert
  the incident is not re-remediated (fingerprint check) and the stream duplicate is acked safely.

---

## 7. Failure injection (Phase 6) — isolated environment only

| Target | Action | Expected evidence |
|---|---|---|
| PostgreSQL | `docker restart postgres-load` during 3-worker processing | API `/readyz` 503 then 200; in-flight transactions roll back; deliveries stay pending; backlog drains with no duplicate processing |
| PostgreSQL | stop 15 s during ingest | API returns 503/500 per existing mapping (never a false success), incidents absent/complete (no half rows) |
| Redis | `docker restart redis-load` mid-flight | worker logs `worker_dependencies_unavailable`, retries bounded; queue state restored from AOF; recovery ≤ configured budget |
| Worker | SIGTERM (graceful) and SIGKILL | graceful: message pending, lease released; SIGKILL: lease expires, takeover, no split brain |
| API | restart, and start with PG down | `/healthz` 200, `/readyz` 503, then ready without manual intervention |
| Combined | 20 s PG + Redis outage, then restore | full recovery; no incident lost, no duplicate remediation |

Every command targets a container resolved by the `rootlens-stage5-load` label; `down -v` is never
used; each experiment has a wall-clock cap and an automatic restore step.

---

## 8. Performance analysis policy (Phase 7)

Hypotheses to confirm or reject with data — **not** to be "fixed" on sight:

1. `IngestionService._attach_or_create` calls `list_incidents()` and `events_for_incident()` per open
   incident while holding the correlation lock → ingestion cost grows linearly with open incidents.
2. `reconcile()` loads every incident (`list_incidents()` with no filter, then filters in Python) every
   `reconcile_interval_s` (15 s) per worker → O(table) scans and N workers duplicating the scan.
3. `/readyz` loads all incidents on every probe → probe cost grows with data.
4. Audit chain `UNIQUE(prev_hash)` serialises concurrent appends → retries/`ConcurrencyError` under
   2–3 workers.
5. Default SQLAlchemy pool (`5 + 10 overflow`) × 3 workers vs. ingest concurrency → connection wait.
6. Outbox dispatch is sequential per tick (`outbox_batch=50` XADDs) → dispatch lag under backlog.

If a hypothesis is confirmed, the fix is proposed with the smallest diff, its regression risk, a
focused test, the full unit + integration suites, and the same load case re-run before/after.
If nothing measurable is found, nothing in `src/` is changed.

One optional, isolated instrumentation change may be proposed **only if** a required number is not
obtainable from PG/Redis/logs: exporting worker-side metrics (queue depth, outbox backlog, dead-letter
depth, dispatch lag) on a loopback-only endpoint. It is not included in this plan's baseline scope.

---

## 9. CI validation (Phase 8) — findings so far

| Finding | Evidence | Proposed |
|---|---|---|
| Unit job would fail as written | `unittest discover -s tests -t .` also collects `tests/integration`, whose fixtures `require_env` and fail hard | Scope discovery to `tests/unit tests/agent tests/simulation tests/contract tests/adapters` |
| Integration job is not the integration suite | runs only `tests.adapters...` and `tests.contract...` | Add a job that starts the disposable stack (service containers or Compose) and runs `tests/integration` with the required env vars; no dev DB, no production credentials |
| Lint/security are advisory only | `ruff ... \|\| true`, `mypy ... \|\| true`, `bandit ... \|\| true`, `pip-audit ... \|\| true` | Keep advisory until the 127 ruff / 47 mypy findings are fixed (separate change); do not silently claim green |
| No migration check in CI | `alembic` never invoked | Add `alembic upgrade head` + `alembic current` against the job's PG service container |
| Docker build exists | `docker` job | keep |

CI changes are proposed, not assumed: GitHub Actions cannot be executed from this machine, so the
workflow will be validated locally (same commands, same env) and reported as **not executed on GitHub**.

---

## 10. Kubernetes validation (Phase 9)

**Environment:** `kubectl` present, **no cluster or context**, no kind/minikube, Docker Desktop
Kubernetes disabled. Therefore: **static validation only**, clearly labelled unexecuted.

Planned static checks: `kubectl apply --dry-run=client --validate=false -f infra/kubernetes/rootlens.yaml`
(YAML/schema shape), plus a manual review of probes, resources, securityContext, termination,
rollout strategy and secret handling. Findings already visible:

- worker deployment has **no probes**, no `terminationGracePeriodSeconds`, and `replicas: 1` (the
  in-process simulator constrains it) — no worker HA path is validated;
- no `automountServiceAccountToken: false`, no `NetworkPolicy`, no `strategy`/`maxUnavailable`;
- PostgreSQL/Redis in-cluster have no `securityContext`, no resource requests/limits, no backup story;
- the Secret manifest uses placeholder `stringData` and must never be applied as-is;
- `/metrics` has no authentication and the Service exposes it.

No cluster will be installed or modified without explicit approval.

---

## 11. Security & operational readiness (Phase 10)

Pre-identified items to verify (not speculative fixes):

1. `/metrics` is unauthenticated (incident counts, tool usage, recovery rate are operationally
   sensitive). Options: network policy / ingress allow-list, or bearer auth — decision needed.
2. Redis password appears in the Compose healthcheck argv (`redis-cli -a ...`), visible via
   `docker inspect`. `REDISCLI_AUTH` in the environment avoids argv exposure.
3. In-cluster Redis/PostgreSQL are plaintext on the pod network; production `rediss://` requirement is
   explicitly waived for this dev manifest (`ROOTLENS_REDIS_REQUIRE_TLS=0`).
4. JWT / approval / rate-limit TTLs use the scaled simulation clock; at `SIM_SPEED=20` an approval can
   expire in ~90 real seconds. Load runs will auto-decide approvals inside that window; the
   production-clock issue stays documented.
5. Runtime container runs as UID 10001 (verified in the Dockerfile); `readOnlyRootFilesystem` only in
   Kubernetes; no CPU/memory limits in Compose.
6. Audit chain, approval binding and policy gates must remain intact under every load/failure test —
   asserted, not assumed. No secret value is printed at any point.

---

## 12. Test coverage (Phase 11)

- `coverage.py` (installed, 7.17) with branch coverage, separate figures for the dependency-free core
  and the SQLAlchemy/Redis adapters (the current stdlib report excludes `integrations/`).
- Priority list for new evidence: outbox retry exhaustion/dead letter, lease expiry and fencing,
  approval consume race, API readiness during a dependency outage, combined-outage recovery.
- New tests only where they assert a data-loss, duplicate-remediation, approval, fencing or recovery
  property. No coverage padding.

---

## 13. Files expected to change

**New**
- `infra/docker/docker-compose.loadtest.yml`
- `scripts/stage5_guard.py` (isolation gate)
- `scripts/stage5_load.py` (bounded scenario runner + measurement)
- `scripts/stage5_failure.py` (failure-injection driver, label-scoped)
- `tests/integration/test_96_stage5.py` (only the properties that need the real stack)
- `docs/STAGE5_LOAD_TEST_PLAN.md` (this file), `STAGE5_FAILURE_INJECTION.md`,
  `STAGE5_PERFORMANCE_REPORT.md`, `STAGE5_CI_VALIDATION.md`, `STAGE5_KUBERNETES_VALIDATION.md`,
  `STAGE5_SECURITY_REVIEW.md`, `STAGE5_FINAL_REPORT.md`, `STAGE5_CHANGELOG.md`

**Modified only if the evidence requires it, each as a separate small change**
- `.github/workflows/ci.yml` (CI correctness)
- `infra/kubernetes/rootlens.yaml` (static-review fixes)
- `README.md`, `ARCHITECTURE.md`, `PROJECT_STATUS.md` (Stage 5 status)
- `src/` only if a measured bottleneck or a missing required metric justifies it

**Untouched:** development `docker-compose.yml`, `.env`, development volumes, Alembic revisions,
migration helper, incident state machine, approval and audit semantics.

---

## 14. Risks and rollback

| Risk | Mitigation |
|---|---|
| Load stack accidentally targets development | `stage5_guard.py` fail-closed tuple check; label-scoped Docker operations; dev-state digest before/after every run |
| Resource exhaustion on the workstation | 12 CPU / 7.9 GB; container memory caps, ≤3 workers, ≤100 concurrent incidents, hard wall-clock caps, stop conditions |
| Port collision | 55433 / 56380 / 18001 verified free |
| Test-only credentials leak | literals exist only in the disposable load compose file; never printed; never read from `.env` |
| A test alters development data | no command ever references the `rootlens` project; digest comparison fails the run otherwise |
| Simulated remediation has side effects | only the deterministic simulator is used; no external endpoint is configured anywhere |

Rollback: `docker compose -p rootlens-stage5-load down --remove-orphans`, remove the disposable
`...loadtest-redis-data` volume by name, restore any modified file from
`artifacts/backups/stage5-pre/`. No development data is involved in rollback.

---

## 15. Expected measurements (hypotheses to falsify)

These are expectations, not results:

- Ingest p95 < 300 ms at concurrency 10 for fresh incidents, degrading once open incidents exceed ~50
  (hypothesis 1 in §8).
- Worker throughput of a few incidents per second with the mock LLM, i.e. 100 incidents clear in
  roughly a minute with 3 workers (hypothesis).
- Audit-chain contention produces measurable retries at 3 workers (hypothesis).
- Outbox backlog clears within ~2 × `outbox_retry_base_s` after Redis returns (hypothesis).

Every number in the final report will carry the run log path and the command that produced it.
