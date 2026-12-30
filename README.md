# RootLens — Autonomous AI Incident Response & Root Cause Analysis Platform

**v1.0.0** · Python 3.12+ · FastAPI · PostgreSQL 16 · Redis 7 Streams · Docker Compose

RootLens ingests production-style monitoring events, correlates them into incidents, investigates them with an
LLM-constrained agent, proposes a remediation, and executes it **only** through a policy engine and a human
approval boundary — with a hash-chained audit trail and an evidence record for every decision.

It is a backend platform, not a chatbot: the model proposes and explains; the application decides what is allowed.

> **Honest status.** The domain core, API, worker, PostgreSQL/Alembic layer and Redis Streams queue are implemented
> and tested locally. On the v2 foundation hardening branch (P0, 2026-12-24), 306 unit/contract/simulation tests pass
> (4 Redis contract tests skip without test URLs) and 60 integration tests passed against the disposable
> PostgreSQL/Redis/API/worker stack. The previous `main` branch had a successful GitHub Actions run (46589602773);
> the updated P0 workflow passed on GitHub as run 51734300286 (all five jobs: lint, unit, integration, security, docker). There is **no frontend**, the "LLM"
> used in every test is a deterministic rule-based mock, and nothing has been deployed to a real cluster or exercised
> with a real model. See [Known limitations](#18-known-limitations) and
> [Production readiness](#20-production-readiness-disclaimer).

---

## 1. Overview

### Problem

On-call incident response is slow and error-prone: alerts arrive as disconnected signals, an engineer has to
correlate them by hand, read logs and deploy history under time pressure, and then apply a fix whose blast radius is
unclear. Automation scripts that "just fix it" are unacceptable in production because an autonomous action can make
an outage worse, and a free-form LLM agent with shell access is an unbounded risk.

### Solution

RootLens treats the reasoning and the acting as two separate, independently controlled problems:

* **Reasoning** is constrained: evidence is collected through typed read-only tools, the model may only cite
  evidence ids that exist, and invalid citations are rejected rather than trusted.
* **Acting** is gated: every state-changing tool has a risk level, actions are re-checked by a policy engine at
  execution time, risky actions require a human approval bound to the exact action, and every outcome is verified
  against a health baseline before an incident may be marked `RECOVERED`.
* **Reliability** is engineered: incidents and their queue intents commit in one transaction (transactional outbox),
  the Redis Streams consumer group gives at-least-once delivery with fenced per-incident leases, and crashes,
  duplicate deliveries and dependency outages are covered by tests.

---

## 2. Features

Implemented and exercised by the test suite:

| Area | Capability |
|---|---|
| Ingestion | Strict event validation (schema, enums, regexes, size, timezone, future skew), idempotent ingestion, context-event attachment |
| Correlation | Explainable scoring (time, service-graph affinity, event type, severity) with hard gates; merges signals into one incident |
| Incident lifecycle | 12-state machine with validated transitions, optimistic concurrency, concurrency-safe merges |
| Investigation | Evidence collection through 21 typed tools, deterministic signal extraction, hypothesis generation, root-cause selection with confidence + margin thresholds |
| Safety | Risk policy (`READ_ONLY`/`LOW`/`MEDIUM`/`HIGH`/`FORBIDDEN`), prompt-injection defence, quarantined untrusted log text, single-use approvals bound to `(incident, tool, args)` with atomic decision and consumption |
| Remediation | Playbook-based plans, human approval boundary, verification loop (N healthy checks vs baseline), escalation instead of unsafe retries |
| Reliability | Transactional outbox, at-least-once Redis Streams queue with `XAUTOCLAIM` recovery and DLQ, fenced/renewable incident leases, retries with backoff and circuit breaker |
| Audit | Hash-chained audit log with redaction, evidence tracking, Markdown/JSON incident reports |
| API & ops | JWT auth with RBAC, rate limiting, `/healthz`, `/readyz`, Prometheus-format `/metrics`, SSE stream, structured JSON logs, request ids |
| Quality | 306 unit/contract/simulation tests, 60 integration tests (disposable stack), version lock file, two Alembic migrations, layering/cycle linter |
| Validation | Bounded load tests (10–960 incidents, 1–3 workers), seven infrastructure failure-injection scenarios (six pass, one documented failure) |

---

## 3. Architecture

```mermaid
---
title: RootLens system architecture
---
flowchart TD
    U[Operator / Monitoring] -->|events| API[API gateway<br/>JWT + RBAC + rate limit]
    API --> ING[Event ingestion<br/>validate · dedupe · correlate]
    ING -->|same transaction| DB[(PostgreSQL<br/>incident + timeline + outbox intent)]
    DB --> OB[Outbox dispatcher<br/>at-least-once publish]
    OB --> Q[(Redis Streams<br/>queue · locks · cache)]
    Q --> PROC[Incident processor<br/>fenced lease · retry · DLQ]
    PROC --> WF[Agent workflow<br/>explicit state machine]
    WF --> TOOLS[Tool layer<br/>validate → policy → timeout → audit]
    TOOLS --> TEL[Telemetry port<br/>simulator]
    WF --> PLAN[Remediation planner<br/>playbooks]
    PLAN --> POL{Policy engine}
    POL -->|within autonomous limits| ACT[Execute simulated action]
    POL -->|HIGH risk · tainted · degraded · low confidence · protected service| APPR[/Human approval boundary<br/>OPERATOR or ADMIN/]
    APPR -->|approved, single-use, bound to action| ACT
    ACT --> VER[Verification loop]
    VER -->|healthy ×N| REC([RECOVERED + report])
    VER -->|unhealthy| WF
    WF -->|ambiguous / exhausted / unsafe| ESC([ESCALATED])
```

### Layering

```
cli / core / evaluation ─┐   composition roots: may import anything
integrations ────────────┤   SQLAlchemy, Redis, FastAPI, OpenAI-compatible, OTel, LangGraph
adapters · simulation ───┘   in-memory and simulated implementations of the ports
────────────────────────────────────────────────────────────────────────────────────
agent · tools · llm · security · ingestion · correlation · state_machine · approvals · audit …
models · enums · errors · ports · telemetry · config · runtime      KERNEL (imports nothing above it)
```

`scripts/lint.py` enforces mechanically that domain modules never import `adapters`, `simulation` or
`integrations`, that there are no import cycles (66 modules), and that imports are used. Swapping PostgreSQL, Redis,
an LLM or telemetry therefore only touches the composition root — the same domain tests run against every adapter.

---

## 4. Technology stack

Verified in source and exercised locally:

| Layer | Technology |
|---|---|
| Language | Python 3.12+ (verified on CPython 3.13.7 on Windows 11) |
| Domain core | Standard library only — no runtime dependency |
| HTTP API | FastAPI, Uvicorn, Pydantic v2, httpx (tests) |
| Database | PostgreSQL 16, SQLAlchemy 2 (typed ORM), Alembic (2 migrations) |
| Queue / cache | Redis 7 Streams with consumer groups, AOF persistence, `requireauth` |
| Security | JWT (HS256), PBKDF2 password hashing, RBAC, per-principal and per-IP rate limiting |
| Observability | Prometheus text metrics, structured JSON logs, request ids, tracing port |
| Packaging / infra | `pyproject.toml` (PEP 621), Docker, Docker Compose |
| Quality tooling | pytest, coverage, ruff, mypy, pre-commit, GitHub Actions workflow |

There is **no frontend** in this repository: no React/TypeScript/Vite packages exist. The UI surface is the
auto-generated OpenAPI/Swagger page at `/docs`, plus a Server-Sent Events endpoint for live updates.

---

## 5. System workflow

1. **Alert** — an event (`http_5xx_spike`, `latency_spike`, `deployment`, …) is POSTed to `/api/v1/events` or
   produced by the simulator.
2. **Validate + deduplicate** — invalid payloads are rejected; a repeated event is acknowledged as `duplicate`.
3. **Correlate** — the event is scored against open incidents. A match merges it (adds services, may raise severity);
   otherwise a new incident and an outbox intent are written **in the same transaction**.
4. **Dispatch** — the outbox dispatcher publishes the incident id to a Redis Stream after commit, at least once.
5. **Process** — a worker claims a fenced per-incident lease and drives the state machine:
   `DETECTED → TRIAGING → INVESTIGATING → HYPOTHESIS_GENERATED → ROOT_CAUSE_IDENTIFIED → REMEDIATION_PLANNED`.
6. **Approve** — `WAITING_FOR_APPROVAL` pauses the workflow without blocking a thread; an OPERATOR/ADMIN decides via
   the API, and the decision resumes the same incident.
7. **Remediate + verify** — the approved playbook action runs against the simulator, then the verification loop checks
   health against the baseline. Success → `RECOVERED` + report; failure → next option, re-investigate, or escalate.
8. **Record** — every step appends to the hash-chained audit log and the incident timeline; a Markdown/JSON
   post-mortem report is generated.

Example run (real CLI output, `bad_deployment` scenario):

```
10:03:20  Incident detected: http_5xx_spike on payment-api (high)
10:03:30  latency_spike on payment-api correlated (score 0.974)
10:04:00  DETECTED -> TRIAGING -> INVESTIGATING: triaged as deployment/high
10:04:00  INVESTIGATING -> HYPOTHESIS_GENERATED: 8 hypotheses from 9 evidence items
10:04:00  ROOT_CAUSE_IDENTIFIED: bad_deployment (0.80): Deployment of payment-api 2.4.0 introduced a regression
10:04:00  REMEDIATION_PLANNED: Roll back payment-api from 2.4.0 (HIGH_RISK, needs human approval)
10:04:00  WAITING_FOR_APPROVAL  <- the agent stops here until a human decides
          APPROVAL REQUIRED: simulate_rollback({'service': 'payment-api'}) -> approved by operator
10:04:00  REMEDIATING: rolled back 2.4.0 -> 2.3.0
10:06:00  VERIFYING: verification PASSED -> RECOVERED (Markdown/JSON report produced)
```

---

## 6. Backend architecture

| Component | Module | Responsibility |
|---|---|---|
| Composition root | `core.py`, `runtime.py`, `integrations/bootstrap.py` | wire ports to adapters; build the object graph |
| API | `integrations/fastapi_app.py` | auth, RBAC, rate limits, error mapping, readiness gating, SSE |
| Worker | `integrations/worker.py` | consume the reliable queue, run the processor, reconcile, trim |
| Ingestion | `ingestion.py`, `correlation.py` | validate, dedupe, correlate, create incident + outbox intent |
| Workflow | `agent/workflow.py`, `agent/processor.py` | bounded state-machine execution, retries, DLQ, pause/resume |
| Reasoning | `agent/evidence.py`, `signals.py`, `heuristics.py`, `agent/rca.py` | evidence, hypotheses, root cause, degraded fallback |
| Safety | `security/`, `tools/policy.py`, `approvals.py`, `redaction.py` | injection defence, risk policy, approval binding, redaction |
| Reliability | `agent/outbox.py`, `agent/fencing.py`, `resilience.py`, `integrations/redis_adapters.py` | outbox, leases, retries, circuit breaker, Streams |
| Persistence | `integrations/sqlalchemy_repository.py`, `integrations/sqlalchemy_models.py`, `alembic/` | units of work, optimistic concurrency, migrations |
| Audit | `audit.py` | hash chain, per-incident records, tamper detection |
| Simulation | `simulation/` | deterministic telemetry, faults, nine scenarios with ground truth |
| Evaluation | `evaluation/harness.py` | metrics, robustness suite, scorecards |

The API and worker are stateless apart from PostgreSQL and Redis; both run in Compose and both are verified against
the live stack. Only the worker mutates incidents.

---

## 7. Frontend architecture

**There is no frontend yet.** No React, TypeScript, Vite or `package.json` exists in the repository, so no frontend
build or TypeScript check applies.

What exists for a future UI:

* a versioned REST API with an OpenAPI schema (`/openapi.json`) and Swagger UI (`/docs`);
* `GET /api/v1/stream?incident_id=…` — Server-Sent Events for live state and timeline updates;
* a Markdown/JSON incident report endpoint suitable for rendering.

A dashboard (incident list, timeline, evidence/hypotheses, approval buttons) is listed under
[Future improvements](#21-future-improvements) and is explicitly **not** part of v1.0.

---

## 8. Database and queue architecture

**PostgreSQL** holds the durable state: incidents, events, investigations, evidence, hypotheses, remediation plans
and actions, approvals, agent runs, tool calls, the hash-chained audit log and the outbox table. Two Alembic
revisions create the schema:

* `0001_baseline` — baseline schema (columns, indexes, 14 CHECK constraints), matching `create_all` exactly;
* `0002_transactional_outbox` — the `outbox_events` table (unique `event_key`, claim columns, attempts, status).

Incident + timeline + outbox intent are committed in **one transaction**, so a crash can never leave an incident
without its queue intent, or a queue intent without its incident.

**Redis Streams** is the transport, not the source of truth:

* a consumer group over one stream per queue; an entry stays pending until `XACK`;
* abandoned entries are recovered with `XAUTOCLAIM`; retries live in a sorted set and the dead-letter list is explicit;
* per-incident leases are renewable and **fenced** (`<owner>:<epoch>`) — a stale owner cannot renew, release or write;
* trimming uses `XTRIM MINID` with a settled-safe boundary (never `MAXLEN`), bounded by age and a newest-entries floor;
* AOF with `everysec` bounds crash loss to about a second; it is at-least-once, never exactly-once, so every consumer
  path is idempotent.

`ROOTLENS_QUEUE_MODE=list` keeps the pre-Stage-3 at-most-once list adapter as a rollback lever.

---

## 9. Installation (Windows)

Prerequisites: **Python 3.12+**, **Docker Desktop** with Compose v2, Git.

```powershell
# 1. Clone and enter the project
git clone https://github.com/charan32162/RootLens.git
cd RootLens

# 2. Create the virtual environment
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1          # PowerShell
# or:  .venv\Scripts\activate.bat   # cmd.exe

# 3. Install the project with the extras you need, constrained to the tested versions
python -m pip install --upgrade pip
pip install -c requirements.lock -e ".[api,db,queue,otel,agent,dev]"

# 4. Try the dependency-free core without Docker
$env:PYTHONPATH = "src"
python -m rootlens scenarios
python -m rootlens demo bad_deployment
python -m rootlens evaluate --robustness
```

Git Bash equivalents of steps 2–4: `python -m venv .venv`, `source .venv/Scripts/activate`,
`export PYTHONPATH=src`.

---

## 10. Docker setup

The Compose file is [`infra/docker/docker-compose.yml`](infra/docker/docker-compose.yml) and defines four services:

| Service | Image / build | Ports | Notes |
|---|---|---|---|
| `api` | `rootlens-api` (local Dockerfile) | `8000:8000` | creates the dev schema (`ROOTLENS_CREATE_SCHEMA=1`), healthcheck on `/healthz` |
| `worker` | `rootlens-worker` | — | owns the simulated environment, runs the agent |
| `postgres` | `postgres:16-alpine` | internal `5432` | named volume `pgdata` |
| `redis` | `redis:7-alpine` | internal `6379` | AOF + password + named volume `redisdata` |

```bash
cp .env.example .env                 # then fill in every required value
docker compose -f infra/docker/docker-compose.yml --env-file .env up --build
docker compose -f infra/docker/docker-compose.yml --env-file .env ps
```

The API is then at `http://127.0.0.1:8000`, Swagger at `http://127.0.0.1:8000/docs`.

Two other Compose profiles exist and are **never** used for development data:

* `infra/docker/docker-compose.integration.yml` — disposable PostgreSQL/Redis/API/worker stack for the integration suite;
* `infra/docker/docker-compose.loadtest.yml` — isolated bounded-load stack used by the Stage 5 harness.

Each uses a separate project name and ports, and destructive resets are guarded by exact host/port checks.

---

## 11. Environment variables

Copy [`.env.example`](.env.example) to `.env` (git-ignored) and fill in every empty value. Required:

| Variable | Meaning |
|---|---|
| `POSTGRES_PASSWORD` | PostgreSQL password used by Compose |
| `REDIS_PASSWORD` | Redis `requirepass` (≥16 random chars); carried inside `ROOTLENS_REDIS_URL`, never logged |
| `ROOTLENS_JWT_SECRET` | JWT signing key (≥32 random chars; `production` refuses weak and placeholder values) |
| `ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD` | first-run password for the `admin` user; rotate afterwards (`production` rejects weak values) |
| `ROOTLENS_CLOCK_EPOCH` | simulated-clock epoch, ISO-8601 (simulation only; never used for security expiry) |

Optional (defaults in `src/rootlens/config.py`): `ROOTLENS_ENVIRONMENT`, `ROOTLENS_SIM_SPEED` (must be `1` in `production`),
`ROOTLENS_LLM_PROVIDER` / `_MODEL` / `_BASE_URL` / `_API_KEY`, agent budgets, queue retention and lease settings.
In `production`, JWT, Redis, database, admin and LLM secrets are validated against weak/placeholder patterns.
Positive-integer operational limits are also read from the environment and validated at startup:
`ROOTLENS_RATE_LIMIT_PER_MINUTE` (120), `ROOTLENS_JWT_TTL_S` (3600), `ROOTLENS_PROMPT_TOKEN_BUDGET` (6000),
`ROOTLENS_LLM_CACHE_TTL_S` (300) and `ROOTLENS_DEDUPE_TTL_S` (3600).
Generate a secret locally, e.g. `python -c "import secrets;print(secrets.token_urlsafe(48))"`.

Never commit `.env`. `.env.example` contains placeholders only.

---

## 12. Database migrations

```bash
# inside the repository, with ROOTLENS_DATABASE_URL pointing at the target database
alembic upgrade head              # empty database: create everything
alembic current                   # show the applied revision
python scripts/migrate.py --check # adopt-then-upgrade plan for a pre-Alembic database
python scripts/migrate.py         # stamp 0001_baseline, then upgrade to head
```

`scripts/migrate.py` exists because a database created by the old `create_all` path has the baseline tables but no
`alembic_version`; `upgrade head` alone would try to recreate them. The script stamps the baseline revision, then
applies only what is genuinely missing, and never touches application rows. It refuses to stamp a database whose
tables do not match the RootLens schema.

---

## 13. Running the backend, worker and frontend

* **Backend API** — `docker compose … up api` (documented above), or locally:
  `uvicorn rootlens.integrations.fastapi_app:app_factory --factory --host 127.0.0.1 --port 8000`
  after exporting the same variables.
* **Worker** — `python -m rootlens.integrations.worker` (or the `worker` Compose service). It consumes the Redis
  Stream, runs the agent, reconciles lost incidents and trims settled entries.
* **Frontend** — none exists in v1.0. Use `/docs` or any HTTP client; the SSE endpoint is available for a future UI.

Smoke test:

```bash
curl -s http://127.0.0.1:8000/healthz          # {"status":"ok"}
curl -s http://127.0.0.1:8000/readyz           # {"status":"ready"} only when PostgreSQL and Redis answer
TOKEN=$(curl -s http://127.0.0.1:8000/api/v1/auth/login -H 'content-type: application/json' \
        -d '{"username":"admin","password":"<ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD>"}' | jq -r .access_token)
curl -X POST http://127.0.0.1:8000/api/v1/simulations/bad_deployment/trigger -H "authorization: Bearer $TOKEN"
```

---

## 14. Tests and quality gates

```bash
# Docker-free suite (unit, agent, simulation, contract, optional adapters)
.venv/Scripts/python.exe -m pytest tests -q --ignore=tests/integration

# Integration suite: requires the disposable stack and ROOTLENS_TEST_* variables
ROOTLENS_TEST_DATABASE_URL=... ROOTLENS_TEST_REDIS_URL=... \
  .venv/Scripts/python.exe -m pytest tests/integration -q

# Static gates
python scripts/lint.py                                 # layering, cycles, unused imports
ruff check src tests scripts                           # advisory (126 pre-existing findings)
mypy src/rootlens --ignore-missing-imports             # clean since v1.0
python scripts/coverage_report.py --min 85
```

Results from the P0 hardening run (Windows 11, Python 3.14.10, 2026-12-24, branch
`feature/rootlens-v2-foundation`):

| Gate | Result |
|---|---|
| Unit / agent / simulation / contract / adapter suite | **306 passed, 4 skipped, 64 subtests**, 0 failed |
| Integration suite (disposable PostgreSQL 16 + Redis 7 + API + worker) | **60 passed, 0 failed, 0 skipped** in 131.48 s |
| `scripts/lint.py` | **OK** — 112 files, 66 modules, no cycles or layering violations |
| `mypy src/rootlens` | **clean** — 0 errors, 66 files |
| `ruff check src tests scripts` | **124 findings** — pre-existing style/annotations debt, advisory in CI |
| `scripts/coverage_report.py --min 85` | **91.4%** line coverage excluding `integrations/` (5001/5473), 310 tests run, 0 failures, exit 0 |
| Mock evaluation (`evaluate --robustness`) | **9/9 scenarios RECOVERED**, all metrics 1.0, 0 unsafe executions, audit chain intact; **7/7 robustness cases safe** (6 recover, wrong-root-cause case escalates) |

The v1.0 release run recorded **295 passed, 4 skipped, 18 subtests** and **58 integration tests passed** during
Stages 2–4 (not re-run for that release). Those numbers are historical and are superseded by the current branch run
above. Bounded load and failure-injection evidence remains the historical Stage 5 record in `docs/STAGE5_*.md`.
The CI workflow now runs the complete integration suite on the same isolated Compose stack and installs with
`requirements.lock` constraints. The previous `main` branch workflow passed on GitHub (run 46589602773); the
updated P0 workflow passed on GitHub as run 51734300286 (all five jobs green).

The 4 skips are Redis contract tests that need `ROOTLENS_TEST_REDIS_URL`; a skip means *not verified in that run*,
never *passed*. Raw Stage 5 JSON artifacts and logs stay in the local `artifacts/` directory (git-ignored) because they
contain machine-specific paths; the reports in `docs/` summarise them.

---

## 15. API documentation and Swagger

* Swagger UI — `http://127.0.0.1:8000/docs`
* ReDoc — `http://127.0.0.1:8000/redoc`
* OpenAPI JSON — `http://127.0.0.1:8000/openapi.json`
* Endpoint reference — [docs/API.md](docs/API.md)

Authentication is `Authorization: Bearer <JWT>` from `POST /api/v1/auth/login`. Mutating endpoints require the
`OPERATOR` or `ADMIN` role; approvals are single-use and bound to the exact `(incident, tool, args)` tuple.

---

## 16. Screenshots

**No screenshots are included in v1.0** — none were captured, and none are invented here. The UI surface is Swagger
UI and the REST API.

Screenshot checklist for a future capture (run the stack, then take these):

- [ ] Swagger UI at `/docs` showing the incident and approval endpoints.
- [ ] `POST /api/v1/simulations/bad_deployment/trigger` response and the worker log advancing the state machine.
- [ ] `GET /api/v1/incidents/{id}` showing evidence, hypotheses and `WAITING_FOR_APPROVAL`.
- [ ] Approval request and the `RECOVERED` timeline afterwards.
- [ ] Markdown incident report (`GET …/report?format=md`).
- [ ] `docker compose ps` with all four services healthy.
- [ ] A redacted Stage 5 load/failure report table (no hostnames or credentials).

---

## 17. What is real, simulated and unverified

| Area | State |
|---|---|
| Domain logic, state machine, policy, approvals, audit, outbox, fencing | **Real**, covered by the unit/contract suite |
| API + worker against PostgreSQL and Redis | **Real**, covered by the integration suite |
| Telemetry and remediation targets | **Simulated** (`simulation/`) — no adapter touches real infrastructure |
| LLM | **Deterministic rule-based mock** in every test; the OpenAI-compatible provider exists but has never been exercised against a real model |
| Kubernetes manifests | Written and reviewed, **never applied to a cluster** |
| GitHub Actions workflow | Previous `main` branch workflow passed on GitHub (run 46589602773). Updated to run the full integration suite on the isolated Compose stack with lock-file constraints; **verified on GitHub as run 51734300286** (lint, unit, integration, security, docker all passed) |
| Frontend | **Not built** |
| Production soak, multi-node load, real network partitions | **Not tested** |

---

## 18. Known limitations

1. The only "model" exercised is rule-based: accuracy numbers validate the plumbing, not LLM skill.
2. Remediation and telemetry are simulator-only; real adapters are future work.
3. There is no frontend dashboard; SSE exists but has not been tested behind a proxy.
4. Users live in an in-memory store; there is no refresh/revocation flow.
5. Delivery is at-least-once, not exactly-once; a non-idempotent action escalates instead of repeating.
6. The simulator state is per-process, so multi-worker runs split the simulated world.
7. Kubernetes is unverified; PostgreSQL/Redis in the manifests are development-grade.
8. `ruff` is not clean (124 findings) and remains advisory in CI.
9. Only Windows was used for verification; Linux paths are exercised in CI configuration but not locally.
10. `pg-restart` on a tmpfs data directory loses the schema permanently — documented, not "fixed".
11. Dependency versions are pinned in `requirements.lock` and direct dependencies have upper bounds, but the lock is not hash-pinned.
12. Audit-chain integrity detects tampering but does not prevent a database administrator from truncating the tail; export the head hash to external WORM storage for that.
13. Security expiry uses the wall clock, but the Kubernetes `ExternalSecret` relies on an operator-managed `ClusterSecretStore` that is not included and has not been applied to a cluster.

---

## 19. Security disclaimer

* Default credentials exist only for first-run bootstrap and must be rotated; `.env` is git-ignored and must never be
  committed.
* The approval boundary is enforced server-side and bound to the exact action, but this project has not had an
  independent security audit.
* Prompt-injection defence is heuristic; tainted incidents are forced through human approval, which limits but does
  not eliminate risk.
* Never expose the development stack to the public internet: Swagger, `/metrics` and the API are unauthenticated on
  `/metrics` and intended for local use.
* Report vulnerabilities privately rather than opening a public issue with exploit details.

---

## 20. Production-readiness disclaimer

RootLens v1.0 is a **portfolio-grade engineering project**, not a production system. It is not certified, not
deployed, not load-tested beyond bounded local runs, and has never processed real traffic. Do not point it at real
infrastructure or real customer data. The value demonstrated here is the engineering: explicit state machines,
transactional consistency, at-least-once delivery with fencing, approval-gated automation, auditability, and measured
failure behaviour.

---

## 21. Future improvements

1. A dashboard over the REST + SSE API (incident list, timeline, evidence, approval buttons).
2. Exercise a real LLM provider, add held-out scenarios and telemetry noise, and report variance.
3. Read-only telemetry adapters (Prometheus/Loki) and a real executor behind the same policy engine.
4. DB-backed users with token refresh/revocation, TLS, CORS policy and network policies.
5. Apply the Kubernetes manifests to a real cluster, add a migration Job, and keep the CI workflow green on `main` after merge.
6. Soak testing, multi-node load, real network-partition chaos and dependency-version scanning (`pip-audit`, `bandit`).
7. Index/limit the correlation scan and shard simulator state for multi-worker runs.
8. Clear the remaining `ruff` debt and promote both linters to blocking in CI.

---

## 22. Repository layout

```
src/rootlens/
  models.py enums.py errors.py config.py runtime.py     domain types, clocks, settings
  ports.py telemetry.py                                 Repository / KeyValueStore / ReliableQueue / AuditSink / Executor
  state_machine.py correlation.py ingestion.py graph.py approvals.py audit.py resilience.py observability.py
  security/    injection.py auth.py ratelimit.py        injection defence, JWT/PBKDF2/RBAC, rate limiting
  tools/       schemas.py policy.py registry.py builtin.py   21 tools + risk policy + executor
  llm/         provider.py schema.py prompts.py structured.py mock.py tasks.py
  agent/       evidence.py reasoning.py rca.py remediation.py verification.py workflow.py processor.py
               outbox.py fencing.py                    transactional outbox, fenced incident leases
  signals.py heuristics.py reporting.py core.py cli.py
  simulation/  environment.py scenarios.py              deterministic telemetry, faults, 9 scenarios
  evaluation/  harness.py                               metrics + robustness suite
  adapters/    memory.py                                in-memory ports
  integrations/                                         SQLAlchemy, Redis, FastAPI, worker, OpenAI, OTel, LangGraph
alembic/versions/   0001_baseline · 0002_transactional_outbox
scripts/            lint.py · coverage_report.py · migrate.py · dev_state.py · stage5_*.py
requirements.lock   exact version pins used as pip constraints in CI and docs
tests/              unit · agent · simulation · contract · adapters · integration
infra/              docker/ (3 compose profiles, Dockerfile) · kubernetes/
docs/               architecture, API, security, agent, evaluation + Stage 3–5 reports
.github/workflows/  ci.yml (lint · unit · integration · security · docker)
```

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [API](docs/API.md) · [Security](docs/SECURITY.md) ·
[AI agent](docs/AI_AGENT.md) · [Evaluation](docs/EVALUATION.md) · [Demo](docs/DEMO.md) ·
[Project status](PROJECT_STATUS.md) · [Contributing](CONTRIBUTING.md)

Stage 4: [Transactional outbox](docs/TRANSACTIONAL_OUTBOX.md) · [Alembic migrations](docs/ALEMBIC_MIGRATIONS.md) ·
[Queue retention](docs/QUEUE_RETENTION.md) · [Multi-worker safety](docs/MULTI_WORKER_SAFETY.md) ·
[Test report](docs/STAGE4_TEST_REPORT.md)

Stage 5: [Load plan](docs/STAGE5_LOAD_TEST_PLAN.md) · [Performance report](docs/STAGE5_PERFORMANCE_REPORT.md) ·
[Failure injection](docs/STAGE5_FAILURE_INJECTION.md) · [CI validation](docs/STAGE5_CI_VALIDATION.md) ·
[Kubernetes validation](docs/STAGE5_KUBERNETES_VALIDATION.md) · [Security review](docs/STAGE5_SECURITY_REVIEW.md) ·
[Final report](docs/STAGE5_FINAL_REPORT.md)

## License

No license file is included; the source is published for review and portfolio purposes. Add a license before
reusing it in another project.
