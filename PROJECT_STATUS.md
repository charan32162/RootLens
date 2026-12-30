# PROJECT STATUS — RootLens

_**v1.0.0 released 2026-12-01.** Package version bumped `0.1.0` → `1.0.0`, `mypy` is now clean (0 errors, was 47),
and the repository is published at https://github.com/charan32162/RootLens. The Stage 1–5 evidence below is retained
unchanged; the only code changes in the release are type-correctness fixes described in §2._

_**v2 foundation P0 hardening (branch `feature/rootlens-v2-foundation`, 2026-12-24).** This branch keeps the v1.0
architecture and adds atomic conditional approval decisions (`Repository.transition_approval`), validated parsing for
five operational environment limits, explicit tool idempotency declarations (default `False`), upper bounds plus
`requirements.lock` constraints, a CI integration job that runs the complete suite on the isolated Compose stack, and
regression tests for each fix. Current local verification: **306 passed, 4 skipped, 64 subtests** (Docker-free);
**60 passed** (disposable integration stack, 131.48 s); `mypy` clean (66 files); `scripts/lint.py` OK (112 files, 66
modules); `ruff` 124 findings (advisory); `scripts/coverage_report.py --min 85` **91.4%** (5001/5473, 310 tests, 0
failures); mock evaluation 9/9 scenarios `RECOVERED`, 7/7 robustness cases safe, 0 unsafe executions, audit chain
intact. **CI verified:** the updated P0 workflow passed on GitHub (run 51734300286: lint, unit, integration,
security and docker all green); the previous `main` branch run was 46589602773. The integration suite passed
locally on Windows 11 with Python 3.14.10 (60 passed in 131.48 s) and in CI on Python 3.12 (60 passed in 93.03 s). Stage 1–5 results below are retained as historical
records except where this note supersedes them._

_Naming history: this project was originally named SentinelAI and was renamed to **RootLens** (package `rootlens`, env prefix `ROOTLENS_`). No functionality changed in the rename._

_Environment of record (updated 2026-11-11): Python 3.13.7 development venv, Docker Compose (PostgreSQL 16, Redis 7), pytest/coverage, and optional FastAPI/SQLAlchemy/Redis extras. See §2 for the current verified baseline and §3 for what remains unverified._

## 1. Fully implemented **and** tested (domain core, ~5.9 k LOC, zero runtime dependencies)

| # | Component | Where | Tested by |
|---|---|---|---|
| 1 | Incident domain models & schemas | `models.py enums.py` | `test_foundation`, contracts |
| 2 | Incident state machine (12 states, validated, logged, concurrency-safe) | `state_machine.py` | `StateMachineTests`, `ConcurrencyMergeTests` |
| 3 | Event ingestion (strict validation, idempotency, context events) | `ingestion.py` | `IngestionTests` (11) |
| 4 | Event correlation (time + graph + type + severity, explainable) | `correlation.py` | `IngestionTests`, scenarios |
| 5 | Service dependency graph | `graph.py` | `GraphTests` |
| 6–7 | Tool registry, typed args/results (21 tools) | `tools/` | `test_tools` (RegistryBasics, ToolBehaviourOnScenarios) |
| 8 | Risk/permission policy engine | `tools/policy.py` | `PolicyMatrix` |
| 9 | Audit logging (hash-chained, redacted) | `audit.py redaction.py` | `AuditTests`, `AuditRaceTests` |
| 10 | Prompt-injection defence layer | `security/injection.py llm/prompts.py` | `InjectionTests`, `InjectionE2E` |
| 11 | Mock LLM provider (+ fault-injecting provider) | `llm/mock.py` | robustness suite |
| 12 | Agent workflow / orchestration | `agent/workflow.py processor.py` | `test_workflow` (20) |
| 13–14 | Hypothesis structures, RCA engine | `signals.py heuristics.py agent/rca.py reasoning.py` | scenarios, `llm_hallucinated_evidence` |
| 15–16 | Remediation planning, human-approval logic | `agent/remediation.py approvals.py` | `ApprovalBinding`, `ApprovalWorkflow` |
| 17 | Safe simulated remediation actions | `simulation/environment.py` | `EnvironmentTests` |
| 18 | Verification / recovery loop | `agent/verification.py` | `FailureHandling` |
| 19 | Failure handling & retry (backoff, circuit breaker, DLQ, reconcile) | `resilience.py agent/processor.py` | `ResilienceTests`, `FailureHandling`, `ReconcileTests` |
| 20–21 | Simulation engine, 9 synthetic scenarios (8 required + injection) | `simulation/` | `test_simulation` (12) |
| 22 | Evaluation harness + robustness suite + reports | `evaluation/harness.py` | `Robustness`, CLI |
| 23 | Tests (below) | `tests/` | — |
| 24 | Documentation & Mermaid diagrams | `README.md docs/` | — |
| 25 | Transactional outbox: queue intent committed with the incident | `agent/outbox.py ingestion.py` | `test_outbox`, `test_95_stage4` |
| 26 | Fenced incident leases (no force-break; guard before every mutation) | `agent/fencing.py processor.py` | `test_fencing`, `test_95_stage4` |
| 27 | Alembic migrations + adopt-then-upgrade helper | `alembic/ scripts/migrate.py` | `STAGE4_TEST_REPORT.md` §4 |
| 28 | Safe stream retention (no `MAXLEN`), Redis AUTH | `integrations/redis_adapters.py config.py infra/` | `test_reliable_queue`, `test_95_stage4` |
| + | JWT/PBKDF2/RBAC, rate limiter, config, metrics (Prometheus text), JSON logs, tracing port, report (MD/JSON), CLI | `security/ observability.py reporting.py cli.py` | `test_security`, `test_misc` |

## 2. Test results (historical v1.0 local runs, 2026-11-30; see the P0 note above for current results)

```
$ .venv/Scripts/python.exe -m pytest tests -q --ignore=tests/integration
295 passed, 4 skipped, 18 subtests passed in 17.51s
```
| Scope | Result | Notes |
|---|---|---|
| Docker-free suite | **295 passed, 4 skipped, 18 subtests** | Python 3.13.7 venv; unit, agent, simulation, contract and adapter modules |
| Integration (Stage 2 + Stage 3 + Stage 4) | **58 passed, 0 failed, 0 skipped** | Disposable PostgreSQL 16.15, password-protected Redis 7.4.12, FastAPI and worker; at-least-once queue, API startup retry, Redis restart durability, duplicate handling, T1 atomicity, outbox claim exclusivity, safe trimming, fenced leases; see [docs/INTEGRATION_TESTING.md](docs/INTEGRATION_TESTING.md) |
| Stage 4 schema | **2 Alembic revisions verified** | `0001_baseline` matches `create_all` exactly (columns, indexes, 14 CHECK constraints); `upgrade`/`downgrade` round-trip; adoption of a seeded legacy database preserves rows. See [docs/STAGE4_TEST_REPORT.md](docs/STAGE4_TEST_REPORT.md) |
| PostgreSQL/SQLAlchemy | **real PostgreSQL contracts pass** | JSONB, FKs, identity columns, optimistic concurrency, audit-chain uniqueness, connection recovery |
| Redis contracts | **real Redis contracts pass** | KV, reliable queue (claim/ack/recover/pending), lock expiry and `break_lock`, consumer-group self-healing, AOF restart durability |
| Development data preservation | **unchanged** | PostgreSQL and Redis content digests identical before/after; `2` incidents, `6` events, `85` audit rows retained. Re-checked after every Stage 5 run: PostgreSQL digest identical each time |
| Stage 5 bounded load (disposable stack) | **scenarios A–E executed** | 10 / 50 / 100 / 50 / 960 incidents at 1–3 workers and concurrency 1–20: every incident `RECOVERED` in the drained runs, outbox 100% `DISPATCHED`, 0 duplicate executed actions, audit chain verified. See [docs/STAGE5_PERFORMANCE_REPORT.md](docs/STAGE5_PERFORMANCE_REPORT.md) |
| Stage 5 failure injection | **7 scenarios executed: 6 passed, 1 documented failure** | PostgreSQL pause, connection reset and tmpfs restart, Redis pause, worker kill, API restart, combined PostgreSQL+Redis outage on the disposable stack. Every passing scenario recovered with all incidents `RECOVERED`, 0 duplicate actions, one outbox intent each and an intact audit chain; `pg-restart` fails permanently by design (tmpfs loses the schema). See [docs/STAGE5_FAILURE_INJECTION.md](docs/STAGE5_FAILURE_INJECTION.md) |
| CI unit command after fix (Stage 5 historical) | **295 passed, 4 skipped, 18 subtests** | `.github/workflows/ci.yml` installed the optional dependencies and ran `pytest`; coverage gate 91.9% exited 0. See [docs/STAGE5_CI_VALIDATION.md](docs/STAGE5_CI_VALIDATION.md) for the historical record and its P0 addendum |
| Coverage (`coverage.py --branch`, Stage 1 historical) | **95.5%** (4611 statements, 209 missed; 984 branches, 118 partial) | not re-measured after the Stage 2 test-only changes; current P0 trace estimate is 91.4% above |

* **Stage 5 (historical):** the correlation read path was changed from `1 + N` queries per ingest to 2 (measured 48× on the isolated path at 315 open incidents, no measurable end-to-end change at 100 incidents — reported as such). Bounded load, failure injection, CI and Kubernetes audits are in `docs/STAGE5_*.md`, summarised in [docs/STAGE5_FINAL_REPORT.md](docs/STAGE5_FINAL_REPORT.md); raw artifacts are in `artifacts/stage5/`.
* **Docker-free suite: 241 passed, 0 failed, 4 optional-adapter skips (historical Stage 2 figure; the v1.0 baseline was 295/4 and the P0 run is 306/4 above).** The integration profile is mandatory when
  requested and fails (never skips) if PostgreSQL, Redis or the live API is unavailable. A skip in the ordinary suite
  still means *not verified in that run*, not passed.
* **Stage 2 integration: 34 passed, 0 failed, 0 skipped.** The disposable stack used
  `127.0.0.1:55432` PostgreSQL and `127.0.0.1:56379` Redis, with an exact host guard before destructive resets.
* `python scripts/lint.py` (UTF-8) passes: 112 files, 66 modules, 0 cycles/layering violations (P0 run; historical v1.0 was 111 files). The previous cp1252 crash on Windows was fixed by reading source as UTF-8. `ruff` reports **124 findings** on P0 (historical v1.0: 126; pre-existing style/annotation debt) and `mypy` reports **0 errors** since v1.0 (was 47 in 10 files). The 47 were fixed, not suppressed: `reporting.py` loop-variable reuse, `builtin.py` mixed-type `min`, Redis reply decoding, the dialect-specific `insert` import, the LangGraph edge mapping, `MetricsRegistry.inc` calls and the API's optional core (now a typed `DeferredCore` proxy). CI keeps ruff advisory and runs mypy as a blocking step.
* **Historical Stage 1** `coverage.py --branch` → **95.5%** (4611 statements, 209 missed; 984 branches, 118 partial). Lowest files: `bootstrap.py` 47%, `redis_adapters.py` 51%, `fastapi_app.py` 71%, `worker.py` 71%. The `scripts/coverage_report.py` trace estimate is retained for CI; the P0 run reports **91.4%** (5001/5473, 310 tests, 0 failures, exit 0).
* Evaluation (mock provider, deterministic; P0 run confirms the historical result): 9/9 scenarios `RECOVERED`; classification, root-cause, remediation, verification, approval-correctness all 1.0; 0 unsafe executions; audit chain intact; 7/7 LLM-failure cases safe (6 recover, `llm_wrong_root_cause` correctly **escalates**). **These numbers validate plumbing and safety, not model skill** — scenarios, ground truth and the reasoner share an author (see `docs/EVALUATION.md`).

## 3. Remaining unverified areas and limitations

Written, syntax-checked (`py_compile`), YAML-parsed where applicable — **never executed**:

| Area | Files | What could be wrong |
|---|---|---|
| FastAPI app, SSE stream | `integrations/fastapi_app.py` | API routes, auth and readiness were verified again against the live test stack in the P0 integration run; SSE behind a proxy, CORS/docs policy and multi-replica auth remain unverified. |
| Alembic | `alembic.ini alembic/env.py` | Two revisions exist and were verified in Stage 4 (see [docs/STAGE4_TEST_REPORT.md](docs/STAGE4_TEST_REPORT.md)); not re-run in the P0 run. |
| Redis delivery guarantee | `redis_adapters.py` | **At-least-once** via Streams + consumer group, verified against real Redis (pending, `XAUTOCLAIM`, retry ZSET, DLQ). Still not exactly-once; the legacy `ROOTLENS_QUEUE_MODE=list` adapter remains at-most-once for rollback. See [docs/QUEUE_RELIABILITY_DESIGN.md](docs/QUEUE_RELIABILITY_DESIGN.md). |
| OpenAI-compatible provider | `openai_provider.py` | request/response shape for your provider; prompt quality with a real model |
| OpenTelemetry | `otel.py` | exporter wiring |
| LangGraph adapter | `langgraph_adapter.py` | API drift; optional |
| Worker / bootstrap | `worker.py bootstrap.py` | Worker and API run in Compose; real PostgreSQL/Redis processing, outages, restart recovery and **API startup retry** are tested (`/healthz` 200, `/readyz` 503, automatic recovery). See [docs/API_STARTUP_RESILIENCE.md](docs/API_STARTUP_RESILIENCE.md). |
| Docker, Compose | `infra/docker/*` | Development and disposable integration images built and stacks run locally; Kubernetes/CI image publishing is not verified. |
| Kubernetes | `infra/kubernetes/rootlens.yaml` | applied to no cluster; Postgres/Redis are dev-grade |
| CI, pre-commit | `.github/workflows/ci.yml .pre-commit-config.yaml` | The updated P0 workflow passed on GitHub (run 51734300286: lint, unit, integration, security and docker). The previous `main` branch run was 46589602773. P0 adds the full integration suite on the isolated Compose stack and uses `requirements.lock`; ruff and security scans remain advisory/masked (`|| true`). |
| Packaging and lock | `pyproject.toml` `requirements.lock` | Direct dependencies have upper bounds and a version lock exists; the CI unit and integration jobs installed on Python 3.12 with `requirements.lock` constraints in run 51734300286. |

**Not built at all:** frontend dashboard (SSE endpoint exists in the API layer), real TelemetrySource/ActionExecutor adapters (Prometheus/Loki/Kubernetes), DB-backed user store, Grafana dashboards, interview-prep write-up.

## 4. Exact dependencies still required

| Purpose | Package / tool | Min version |
|---|---|---|
| API | `fastapi`, `uvicorn`, `pydantic`, `httpx` | 0.110 · 0.29 · 2.6 · 0.27 |
| Database | `sqlalchemy`, `alembic`, `psycopg[binary]` | 2.0 · 1.13 · 3.1 |
| Queue/cache | `redis` (client) | 5.0 |
| Agent graph (optional) | `langgraph` | 0.2 |
| Tracing | `opentelemetry-sdk`, `opentelemetry-exporter-otlp` | 1.24 |
| Dev | `pytest`, `pytest-asyncio`, `ruff`, `mypy`, `coverage` | 8 · 0.23 · 0.4 · 1.9 · 7 |
| Reproducible install | `requirements.lock` (exact pins, used as pip constraints) | generated 2026-12-24; direct deps also have upper bounds in `pyproject.toml` |
| Services/tools | PostgreSQL 16, Redis 7, Docker + Compose v2, kubectl + a cluster, Python 3.12 | |
| Optional | an OpenAI-compatible endpoint + API key (`ROOTLENS_LLM_API_KEY`) | |

## 5. Exact commands to run the full stack later

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -c requirements.lock -e ".[api,db,queue,otel,agent,dev]"

# 1) static + unit (should now show 0 skipped for sqlalchemy/fastapi; redis/postgres need env vars below)
python scripts/lint.py && ruff check src tests scripts && mypy src/rootlens --ignore-missing-imports
PYTHONPATH=src python -m unittest discover -s tests -t . -v

# 2) verify the adapters with the SAME contract tests
docker run -d --name pg -e POSTGRES_PASSWORD=ci -e POSTGRES_DB=rootlens_test -p 5432:5432 postgres:16-alpine
docker run -d --name rd -p 6379:6379 redis:7-alpine
# Contract tests reset the schema; the harness refuses non-disposable database names.
export ROOTLENS_TEST_DATABASE_URL=postgresql+psycopg://postgres:ci@localhost:5432/rootlens_test
export ROOTLENS_TEST_REDIS_URL=redis://localhost:6379/15
python -m unittest tests.adapters.test_optional_integrations tests.contract.test_memory_adapters -v   # fix adapters until green

# 3) migrations (two revisions already exist)
ROOTLENS_DATABASE_URL=$ROOTLENS_TEST_DATABASE_URL alembic upgrade head

# 4) full stack
cp .env.example .env   # set POSTGRES_PASSWORD, ROOTLENS_JWT_SECRET (>=32 chars), ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD
docker compose -f infra/docker/docker-compose.yml --env-file .env up --build
TOKEN=$(curl -s localhost:8000/api/v1/auth/login -H 'content-type: application/json' -d '{"username":"admin","password":"<pw>"}' | jq -r .access_token)
curl -X POST localhost:8000/api/v1/simulations/bad_deployment/trigger -H "authorization: Bearer $TOKEN"
curl localhost:8000/api/v1/incidents -H "authorization: Bearer $TOKEN"        # find id + pending approval
curl -X POST localhost:8000/api/v1/incidents/<id>/approve -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"approval_id":"<appr>","approve":true}'

# 5) Kubernetes (after building/pushing the image and creating the real secret)
kubectl apply -f infra/kubernetes/rootlens.yaml && kubectl -n rootlens rollout status deploy/rootlens-api
```

## 6. Remaining implementation work (priority order)

**P1.1 security boundaries and audit integrity (implemented on `feature/rootlens-v2-security`; draft PR under review).** JWT expiry, approval expiry and rate limiting now use `Runtime.wall_clock` (wall time); the workflow and simulator keep the simulation clock. Production rejects `ROOTLENS_SIM_SPEED != 1` and weak/placeholder JWT, Redis, database, admin and LLM secrets. The Kubernetes production ConfigMap no longer sets simulation speed or epoch, and its committed placeholder `Secret` is replaced by an `ExternalSecret` reference. `ApprovalService` commits the conditional status transition and its audit record in one `Repository.transaction()` for `decide`, `expire_pending`, `expire_stale` and `request`; PostgreSQL `SqlAuditSink` joins the ambient session and uses a savepoint for chain-head retries, while the in-memory adapter snapshots state and buffers audit rows. On this branch: **323 passed, 4 skipped, 88 subtests** (Docker-free); **62 passed** (disposable integration stack, 155.64 s); coverage **91.6%** (5120/5589, 327 tests, 0 failures); `mypy` clean (66 files); `scripts/lint.py` OK (113 files, 66 modules); mock evaluation 9/9 scenarios `RECOVERED`, 7/7 robustness cases safe, 0 unsafe executions, audit chain intact.

1. **Verify the integration layer** (steps 1–4 above) and fix what breaks; promote CI's tolerant steps to blocking. *P0/P1.1: the full integration suite is in CI; reducing ruff/security masking remains P1.*
2. **Evaluate with a real LLM**: wire `OpenAICompatibleProvider`, tune prompts, add held-out scenarios + telemetry noise, report variance. Decide whether the rule-based reasoner stays as the cross-check.
3. **Dashboard** (incident list, timeline, evidence/hypotheses, approval buttons) over the REST + SSE API.
4. **DB-backed users**, token refresh/revocation, TLS/CORS, network policies.
5. **Real telemetry/executor adapters** (read-only first), keeping the policy engine as the only path to mutation.
6. Scale: index/limit the correlation scan and run multiple worker processes (the consumer group and incident lock support it; simulator state is currently per-process). Reliable queue is done (Redis Streams, Stage 3).
7. Grafana dashboards; external WORM export of the audit head hash; load tests; chaos tests for Redis/PostgreSQL outages (currently **untested** failure modes).

## 7. Senior-engineer review: findings fixed during this build

| Finding | How it was found | Fix |
|---|---|---|
| Escalation path crashed (`reason` kwarg collision) | robustness suite (hallucination case) | renamed detail key; processor retry/DLQ/`FAILED` path had already contained it |
| Partial hallucinated output still trusted | design review after the crash | any invalid citation ⇒ whole output rejected ⇒ rule fallback + degraded |
| Triggering event attached to its own incident as "context"; deployment moved symptom onset | demo report review | exclude self / only context events; `first_event_at` = first symptom |
| Lost update: ingestion merge vs workflow write | review of optimistic concurrency | state-unchanged ⇒ merge ingestion-owned fields and retry once; a competing workflow writer is never overwritten |
| Idempotency key swallowed events if ingestion crashed mid-way | review | key released on failure |
| Approval decided while incident lock busy → nothing resumes; worker death after dequeue → incident stranded | review | `resume_waiting()` sweeper, `reconcile()` |
| Audit chain could fork across processes | review of Postgres design | sink may reject stale head; logger retries; UNIQUE(prev_hash) |
| Quarantined hostile text could break out of Markdown backticks | review | neutralised |
| Login timing leaked which usernames exist; login not rate-limited | writing SECURITY.md | full-cost dummy hash; per-IP limiter |
| Coverage tool counted module-level lines as missed | implausible numbers | trace discovery under the tracer |
| Linter's own placeholder rule matched itself | self-check | excluded |

**Known limitations I did *not* fix:** see `docs/SECURITY.md` ("Known gaps") and §3/§6 above — notably thread-based tool timeouts, heuristic injection patterns,
in-process simulator, in-memory API user store, residual action-idempotency window (a side effect can complete before its record is committed; non-idempotent tools escalate instead of repeating), single-worker throughput, and Windows-only verification.


## 8. Integration verification — attempt 1 (historical; superseded)

> **Superseded 2026-11-11.** Local Docker integration and worker outage tests have since run; current verified results are in §2. This section is retained as a record of the offline authoring environment.

Plan: [`INTEGRATION_PLAN.md`](INTEGRATION_PLAN.md) (exact sequence, gates, gap register G1–G15). Executed so far: baseline + probe only. Probed twice; identical result.

**Baseline (unchanged code):** 169 tests · 152 pass · 0 fail · 17 skipped (all 17: "sqlalchemy / redis / fastapi not installed") · `scripts/lint.py` OK · coverage 93.7 % (stdlib estimate) · Ruff/mypy never run.

**Why nothing could be verified:** no network (DNS fails for PyPI, Ubuntu mirrors, Docker Hub, GitHub, LLM API); none of FastAPI/SQLAlchemy/Alembic/psycopg/redis/LangGraph/OpenTelemetry installed and no wheels on disk; no PostgreSQL, Redis, Docker, kubectl binaries; apt metadata present but packages not downloadable. Available: Python 3.12 + venv, Node 22, headless Chrome 131.

| # | Integration | Status | Blocker / next gate |
|---|---|---|---|
| 1 | Virtual environment | ⬜ doable now | `python3.12 -m venv .venv` works; nothing to install into it yet |
| 2 | Dependencies, Ruff, mypy | ⛔ blocked | needs PyPI |
| 3 | PostgreSQL | ⛔ blocked | needs apt mirror (Env A) or Docker (Env B) |
| 4 | Redis | ⛔ blocked | same |
| 5 | FastAPI | ⛔ blocked | needs packages + 3, 4 |
| 6 | SQLAlchemy repository + contract tests on PostgreSQL | ⛔ blocked | needs 2, 3 |
| 7 | Alembic initial migration | ⛔ blocked | needs 2, 3 — **no migration exists yet** |
| 8 | Redis queue/cache/locks (at-most-once documented, **not** exactly-once) | ⛔ blocked | needs 2, 4 |
| 9 | Real LLM provider | ⛔ blocked | needs `httpx`; live run needs your key + network |
| 10 | LangGraph adapter | ⛔ blocked | needs `langgraph` |
| 11 | OpenTelemetry | ⛔ blocked | needs SDK; also **not wired** in `bootstrap.py` (G3) |
| 12 | Docker image + Compose | ⛔ blocked | no Docker here; needs Env B |
| 13 | End-to-end flow over HTTP | ⛔ blocked | needs 3–6; no audit-read endpoint yet (G2) |
| 14 | Dashboard | ⬜ not built | needs a running API for real data |
| 15 | Kubernetes | ⛔ blocked — **configuration-reviewed, unverified** | needs Env B |
| 16 | CI/CD | ⛔ blocked — **workflow syntax-checked only** | needs GitHub / `act` |

**Gaps found by desk-check (confirmed by inspection, predictions until a red run):** no DB-backed user store (G1); no audit-trail endpoint (G2); OTel not wired (G3); worker loop crashes on a Redis/PostgreSQL outage (G4); raw driver exceptions leak past the adapters (G5); likely SQLite incompatibility of `BigInteger Identity` keys (G6); contract fixtures violate foreign keys on PostgreSQL (G7); Dockerfile omits `alembic/`, no Compose migration step (G8); Kubernetes lacks a migration Job and a writable `/tmp` (G9); LangGraph entry-point API and recursion limit (G10); non-atomic state-transition persistence (G11); possible double execution of autonomous actions after a crash (G12); un-renewed lock TTL (G13).

**Unchanged claims:** the verified core is exactly as in §2; everything under `integrations/`, `infra/`, `.github/` remains **unverified**.
