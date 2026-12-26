# Stage 5 — Final Report

**Scope:** production-reliability validation of RootLens under bounded load, multi-worker contention,
outbox stress, infrastructure failure injection, plus CI, coverage, Kubernetes and security audits.
**Date:** 2026-11-30 → 2026-12-01.
**Rule followed throughout:** every claim below is labelled `executed`, `verified`, `static`,
`simulated` or `not tested`; no number appears without an artifact or a command that produced it.

> **P0 addendum (2026-12-24, branch `feature/rootlens-v2-foundation`):** C1 is fixed in the
> CI workflow (the integration job now runs the complete suite on the isolated Compose stack);
> C5 is partly fixed with `requirements.lock` and pyproject upper bounds. Masked lint/security
> gates, action SHA pinning, hash-locked dependencies and the build-only Docker job remain
> open for P1. The previous `main` branch workflow ran successfully on GitHub (run 46589602773);
> the updated P0 workflow passed on GitHub as run 51734300286 (all five jobs). The Stage 5 measurements below remain
> historical records and are not superseded except where this note says so.

---

## A. Purpose

Stage 4 proved the workflow is functionally correct. Stage 5 asked a different question: **does it
degrade safely?** Concretely, five questions that prose cannot answer:

1. Where does ingest latency and incident throughput actually break as load rises?
2. Does multi-worker processing duplicate a remediation action or strand an incident?
3. Does the transactional outbox survive a dependency outage without losing or double-dispatching?
4. What does the system do when PostgreSQL, Redis, the API or a worker is frozen, killed or restarted?
5. Are the CI pipeline, the Kubernetes manifest and the security posture what the project claims?

---

## B. What was executed, and where the evidence is

| Item | Value | Evidence class |
|---|---|---|
| Host | 12 CPUs, 7.9 GB RAM, Windows, Docker 29.9.2, Git Bash | executed |
| Load stack | project `rootlens-stage5-load`, loopback ports 55433 / 56380 / 18001, PostgreSQL **on tmpfs**, load-only credentials, mock LLM, `ROOTLENS_SIM_SPEED=20` | executed |
| Development stack | untouched; digest compared before/after every run | executed |
| Load scenarios | A, B, C (before/after), D, E (before/after-short) | executed |
| Failure scenarios | `pg-pause`, `redis-pause`, `worker-kill`, `pg-restart`, `combined`, `api-restart`, `pg-connections` | executed |
| A/B benchmark of the changed read path | `scripts/stage5_scan_bench.py`, 25 iterations | executed |
| Unit tests / coverage / lint | pytest, `scripts/coverage_report.py`, `scripts/lint.py`, ruff, mypy | executed |
| CI workflow | read + locally reproduced its commands; **no GitHub Actions run existed at the Stage 5 audit** (the previous `main` workflow later passed on GitHub as run 46589602773; the updated P0 workflow passed as run 51734300286) | static + executed locally |
| Kubernetes manifest | read line by line; **never applied to a cluster** | static |
| Security review | code reading + runtime observations from the load runs; no pen-test, no CVE scan | static + executed |

Raw artifacts: `artifacts/stage5/*.json` (one per run), `artifacts/stage5/logs/` (runner output),
`artifacts/backups/stage5-pre/` (pre-change copy of every touched tree).

---

## C. Baseline re-verified before any change

| Check | Result |
|---|---|
| `PYTHONPATH=src python -m pytest -q` | 295 passed, 4 skipped, 18 subtests — `executed` |
| `python scripts/lint.py` | `111 files, 66 modules: OK` — `executed` |
| `ruff check src tests scripts` | 127 findings — `executed` (pre-existing debt; the four Stage 5 scripts are clean) |
| `mypy src/rootlens --ignore-missing-imports` | 47 errors in 10 files — `executed` (debt, unchanged) |
| Development PostgreSQL digest | `25e8a0022be0` — `executed` |

These are the same numbers before and after Stage 5's one source change, except the added contract
assertions (which are inside the existing parametrised contract suite, so the count did not move).

---

## D. Isolation and safety

`scripts/stage5_guard.py` is fail-closed: it refuses to run unless the target is exactly the load
project/label/ports tuple, resolves containers by Compose service label (never by name pattern) and
re-checks the project label before every fault. Docker CLI calls retry transient failures for up to
600 s (`ROOTLENS_STAGE5_DOCKER_RETRY_SECONDS`) because the host suspended several times mid-stage.

Every scenario wrote the development PostgreSQL digest before and after and compared full row-level
digests. **Result: identical in all runs** (`dev_state_unchanged: true` in every artifact). No
development volume was created, reset or deleted; `docker compose down -v` was never executed against
the development project.

One incident worth recording: a host suspension killed the background runner and then the Docker
engine restarted the development containers (`exit 255`). Recovery was `docker compose start postgres
redis`; the digest was `25e8a0022be0` afterwards, i.e. the data was intact.

---

## E. Load results — ingest latency

See `docs/STAGE5_PERFORMANCE_REPORT.md` §2.1 for the full table. Summary (`executed`):

| Regime | Observation |
|---|---|
| Burst, concurrency 1 → 20 | p50 grows 78.6 → 343.8 → 671.2 → 1362.5 ms; **dominated by queueing on the global correlation lock** |
| Sustained 2/s, hundreds open | p50 91.7 ms before the fix, 66.0 ms after; p99 150.2 → 93.7 ms |
| Errors, throttling | 0 HTTP errors, 0 × 429 across all runs |

Throughput is unaffected by burst concurrency: 50 incidents take the same wall-clock time at
concurrency 5 and 20. The burst numbers measure queue depth, not capacity.

---

## F. Load results — end-to-end completion and scaling

| Scenario | Completed | e2e p50 | Per worker |
|---|---|---|---|
| A 10 / 1 worker | 10 | 33.3 s | ~3.3 s |
| B 50 / 2 | 50 | 84.3 s | ~3.4 s |
| C 100 / 3 | 100 | 109.8 s (before) / 117.0 s (after) | ~3.3–3.5 s |
| D 50 / 2 (concurrency 20) | 50 | 84.3 s | ~3.4 s |
| E 960 at 2/s / 3 | 384 terminal, 605 pending at the polling budget | — | clearance 2.9/s measured after ingestion stopped |

**Worker scaling is linear** in the tested range (`executed`): end-to-end time tracks
`incidents / workers` almost exactly, plus a ~3.3 s simulated-clock lifecycle (60 simulated seconds at
speed 20).

**Sustained overload degrades by queueing, not failure** (`executed`): scenario E ended with 605
incidents still `DETECTED`/`VERIFYING`, zero errors, zero dead letters, and every outbox intent
dispatched. Measured backlog clearance was 765 → 587 in 61.4 s = 2.9 incidents/s with 3 workers.

---

## G. Outbox, queue and integrity

| Property | Result | Evidence |
|---|---|---|
| Every incident produced exactly one outbox intent | true in every drained run | `checks.one_outbox_intent_per_incident` |
| No duplicate outbox event keys | true | `checks.no_duplicate_outbox_keys` |
| Outbox dispatch lag p50 | 239 ms (A) → 894 ms (B) → 928 ms (D) | artifacts |
| Queue drained at end of each completed run | true | `checks.queue_drained` |
| Dead letters | 0 | artifacts |
| Duplicate executed remediation actions | 0 | `checks.no_duplicate_actions` |
| Audit hash chain | verified end-to-end in every run | `audit_verified: true` |

Under sustained overload the outbox still dispatched **all 960** intents (no stuck `PENDING`) —
exactly the property the outbox exists for.

---

## H. The one source change, and its honest effect

**Defect:** every ingest, inside the global correlation lock, ran `list_incidents()` (all incidents,
filtered in Python) and then one `events_for_incident()` query per incident — `1 + N` round trips in
the serial section of the write path.

**Fix:** push the state filter into SQL (`list_incidents(states=non_terminal)`) and add
`event_types_by_incident(ids)` (`SELECT DISTINCT … WHERE incident_id IN (…)`), so ingest issues 2
queries. Implemented in both adapters, declared on the `Repository` port, and asserted in the
repository contract (result equality, unknown ids omitted, empty input short-circuits).

**Measured effect** (`scripts/stage5_scan_bench.py`, 315 open incidents, 25 iterations, identical
results, `shapes_agree: true`):

| Path | p50 | p95 | max |
|---|---|---|---|
| Old `1 + 315` queries | 2441 ms | 3115 ms | 3140 ms |
| New 2 queries | 50.6 ms | 68.6 ms | 70.0 ms |

48× on the changed path (`executed`). **End-to-end effect at 10–100 incidents per burst: none
measurable** (scenario C p50 671.2 → 682.3 ms, e2e 109.8 → 117.0 s, inside single-run noise). The fix
is kept because it removes a genuine O(N)-queries defect where it was found — sustained ingest with
hundreds of open incidents — not because a percentile moved at small scale. It is not claimed as a
speed-up it did not deliver.

---

## I. Failure injection results

Method and scenario definitions: `docs/STAGE5_FAILURE_INJECTION.md`. All runs on the disposable stack,
faults applied for a bounded window while incidents were in flight (`executed`).

| Scenario | Fault | Recovery | `/readyz` 503s | Ingest rejected | Completed / pending | Verdict |
|---|---|---|---|---|---|---|
| `pg-pause` | pause PostgreSQL 20 s | 0.01 s | 1 | 1 | 30 / 0, all `RECOVERED` | **passed** |
| `redis-pause` | pause Redis 20 s | 0.02 s | 1 | 1 | 30 / 0, all `RECOVERED` | **passed** |
| `worker-kill` | kill 1 of 2 workers | 0.01 s | 0 | 0 | 36 / 0, all `RECOVERED` | **passed** |
| `pg-restart` | restart PostgreSQL (tmpfs) | — | 3 | 3 | 0 / 24 | **failed, as designed** — data directory lost; see below |
| `combined` | pause PostgreSQL + Redis (window 38.3 s) | 0.02 s | 3 | 3 | 26 completed post-fault, 27 terminal / 0 | **passed** |
| `api-restart` | restart the API container | 2.08 s | 3 | 3 | 30 / 0, all `RECOVERED` | **passed** |
| `pg-connections` | `pg_terminate_backend` all app backends | 0.01 s | 0 | 0 | 33 / 0, all `RECOVERED` | **passed** |

Every passing scenario asserted, at the end: all incidents terminal, none `FAILED`, no duplicate
executed action, exactly one outbox intent per incident, no duplicate outbox key, audit chain intact,
queue drained, development digest unchanged.

`pg-restart` is **not** a pass and is not reported as one. The load stack's PostgreSQL is on tmpfs, so
a container restart destroys the schema. The running API then returns `503`
`relation "incidents" does not exist` indefinitely, because nothing recreates a schema for a live
process. That is correct operator-incident behaviour, not self-healing, and it is now documented;
`pg-connections` measures the connection-reset case that `pg-restart` was originally meant to cover.

---

## J. What the failure injections proved

- **Readiness is honest** (`executed`): a frozen dependency drives `/readyz` to 503; it never reports
  200 while PostgreSQL or Redis is paused. Ingest during the freeze fails with a bounded timeout
  (3 s probe timeout observed) instead of being accepted and lost.
- **Durability survives dependency outages** (`executed`): every completed scenario ended all
  `RECOVERED`, one outbox intent per incident, intact audit chain, empty queue.
- **Crash takeover is safe** (`executed`): killing a worker mid-processing left no duplicate executed
  action, no duplicate outbox key and no stranded incident — the fenced lease plus visibility timeout
  did its job.
- **Connection reset is transparent** (`executed`): terminating every application backend left the pool
  to reconnect on its own; no readiness failure or rejected ingest was sampled, and all 33 incidents
  completed with an intact audit chain. Killing the API instead cost a 2.08 s readiness gap and three
  rejected ingests, then 30/30 incidents completed.
- **Schema loss is not self-healed** (`executed`): see `pg-restart` above.

---

## K. CI validation

Full detail: `docs/STAGE5_CI_VALIDATION.md`. Two defects were reproduced locally and fixed
(`executed`):

1. The `unit` job ran `unittest discover -s tests`, which imports `tests/integration` and raises
   without `ROOTLENS_TEST_*` variables — the job could never pass. Now installs
   `.[api,db,queue,otel,dev]` and runs `pytest -q`: **295 passed, 4 skipped, rc 0.**
2. `scripts/coverage_report.py` inherited the same failure (`300 run, 1 failure, rc 1`). Discovery
   narrowed to the five service-free suites: **299 tests, 0 failures, 91.9%, rc 0.**

Not fixed, documented as C1–C5: the `integration` job never invokes the integration suite (its
environment cannot satisfy `tests/integration/conftest.py`); `ruff`/`mypy` are masked by `|| true`
(127 findings / 47 errors); `bandit`/`pip-audit` are masked and not installed; the `docker` job builds
but never runs the image; actions and dependencies are unpinned. **At the Stage 5 audit no GitHub
Actions run existed for this revision; the previous `main` workflow later passed on GitHub (run
46589602773); the updated P0 workflow later passed on GitHub as run 51734300286.**

---

## L. Coverage

| Metric | Value | Evidence |
|---|---|---|
| Line coverage excluding `integrations/` | 91.9% (4967/5405) | `executed` |
| Tests in the gate | 299 run, 0 failures | `executed` |
| Excluded | `tests/integration` (needs the disposable stack) and `src/rootlens/integrations` | by design |

No new coverage-padding tests were added. `scripts/coverage_report.py` was corrected only so its gate
can pass for the right reason.

---

## M. Kubernetes validation

**Nothing was applied to a cluster** (`static` only; no context, no `kind`/`minikube`/`k3d`). Twelve
findings are recorded in `docs/STAGE5_KUBERNETES_VALIDATION.md`; the highest-impact ones:

| ID | Finding | Severity |
|---|---|---|
| F1 | worker has no probes — a wedged consumer is never restarted | high |
| F2 | no schema gate — worker crash-loops on a fresh database until the API creates the schema | high |
| F3 | `ROOTLENS_SIM_SPEED=20` in the "production" ConfigMap compresses every TTL (JWT observed expiring in ~180 real seconds) | high |
| F4 | PostgreSQL/Redis unhardened, unbounded, Redis has no PVC | high for production |
| F5 | committed Secret with `CHANGE_ME` placeholders | medium |
| F6/F7 | no NetworkPolicy; Ingress has no TLS/timeouts | medium |
| F8–F12 | no worker PDB/HPA, mutable image tag, no rollout tuning, no PSA labels, unverified read-only root | low–medium |

The only defensible statement is: *the manifest is a reviewed starting point that has never been
applied.*

---

## N. Security review

Full detail: `docs/STAGE5_SECURITY_REVIEW.md` (`static` + runtime observations). Controls confirmed
present: PBKDF2-HMAC-SHA256 (310 000 iterations), HS256 JWT verified with `compare_digest`, login
throttling (10/min/host), per-principal throttling (120/min), `OPERATOR` role on mutating routes,
bound SQL parameters, hash-chained audit log, non-root/read-only containers.

| ID | Finding | Severity |
|---|---|---|
| S2 | `SIM_SPEED=20` silently shortens token/approval windows — **observed**: a token expired mid-run and the client re-authenticated | high where applied |
| S1 | `/metrics` unauthenticated and per-process | medium |
| S3 | JWT has no `iss`/`aud`, no revocation or rotation story | medium |
| S4 | `GET /api/v1/incidents` unbounded — measured ~50% API CPU at 960 incidents | medium |
| S6 | dependency/secret scanning not executed locally and masked in CI | medium |
| S5 | no request-body size limit | low |
| S7 | test-only credentials as literals in disposable compose files | low, by design |
| S8 | generic edge errors, detailed validation errors | informational |

Not assessed: prompt-injection/data-egress risk of a real LLM provider (every run used the mock),
TLS termination, dependency CVEs, any penetration test.

---

## O. Observability and operational readiness

- `/readyz` and `/metrics` behaved correctly under load and during faults (`executed`); readiness p50
  14.6 ms at 50 incidents, and 503 while a dependency was frozen.
- `readyz` still issues `list_incidents(set())` — a full scan whose cost grows with table size. A
  `SELECT 1` would be more appropriate (`static` finding, not changed).
- `docker stats` showed 0–2% worker CPU because workers sleep on the simulated clock; CPU is not a
  usable saturation signal in this configuration. Queue depth and latency are.
- Metrics are per-process, so with multiple replicas a scrape is a sample of one replica (S1).

---

## P. Development-stack preservation

| Check | Result |
|---|---|
| Dev PostgreSQL row-level digest before/after every run | `25e8a0022be0`, identical (`executed`) |
| Dev volumes created/reset/deleted | none |
| `docker compose down -v` against the dev project | never executed |
| Dev approvals, audit rows, incidents, state machine | unchanged (`executed`) |
| Files changed outside `src`/`tests`/`scripts`/`docs`/`infra`/`.github` | none |

During the stage the host suspended several times; the development stack was restarted with
`docker compose start postgres redis` and the digest was confirmed intact. A separately started
`uvicorn app.main:app` on host port 8000 (not started by this work) shadows the development API
container on that port; it was left running.

---

## Q. Findings register (all severities, one place)

| ID | Area | Finding | Severity | Status |
|---|---|---|---|---|
| H1 | ingest | `1 + N` queries per ingest in the correlation lock | high | **fixed and measured** |
| H2 | ingest | single global correlation lock serialises ingest | high | documented, next lever |
| F1–F4 | K8s | worker probes, schema gate, SIM_SPEED, datastore hardening | high | documented |
| F5–F8 | K8s | secret placeholders, NetworkPolicy, TLS, worker PDB/HPA | medium | documented |
| F9–F12 | K8s | image tag, rollout tuning, PSA, read-only root unverified | low | documented |
| C1–C2 | CI | integration job never runs the suite; lint/types masked | high | documented |
| C3–C5 | CI | masked security scans, image never run, no pinning | medium–low | documented |
| S2 | security | accelerated clock shortens TTLs | high where used | documented |
| S1/S3/S4/S6 | security | metrics auth, JWT lifecycle, unbounded list, masked scanning | medium | documented |
| S5 | security | no body-size limit | low | documented |
| P1 | performance | `GET /api/v1/incidents` unpaginated (harness polling = ~50% CPU at 960) | medium | documented |
| P2 | performance | `readyz` full-scan cost grows with table size | low | documented |

---

## R. Ordered next steps

1. Add pagination to `GET /api/v1/incidents` (S4/P1) — it is both an availability and a load-generator
   problem, and the harness tripped over it.
2. Set `ROOTLENS_SIM_SPEED=1` in any real manifest and remove it from the production ConfigMap (F3/S2).
3. Add a worker liveness probe and a migration `Job`/gate (F1, F2).
4. Narrow or shard the correlation lock, then bound the correlation window in SQL with an index on
   `(state, created_at)` (H2).
5. Make CI honest: run the integration suite, unmask ruff/mypy after triage, run the image, pin
   actions (C1–C5).
6. Add NetworkPolicy, TLS and a real Secret flow (F5–F7).

---

## S. Limitations and threats to validity

- **One machine, one host.** No network partitions, DNS failure, clock skew or multi-node effects;
  Kubernetes was not exercised at all.
- **Mock LLM only.** No real provider latency, rate limit, malformed output or prompt-injection path.
- **Simulated clock at 20×.** Lifecycle timings are compressed 20×; a real deployment's windows differ
  (and this is itself finding S2/F3).
- **Single-run percentiles.** 10–960 samples; C before/after differ by 1–6%, inside noise. No
  confidence intervals are claimed.
- **Polling is part of the load.** Completion polling reads the full incident list once per second and
  measurably loads the API at high counts, inflating E's end-to-end figures.
- **`pg-restart` measures tmpfs data loss**, not a connection reset; `pg-connections` covers the
  latter.
- **No soak test:** the longest run was 8 minutes of offered load.
- **No GitHub Actions run at the Stage 5 audit (a later `main` run, 46589602773, succeeded, and the updated P0 workflow passed as run 51734300286), no cluster, no CVE scan, no penetration test.**

---

## T. Reproduce

```bash
.venv/Scripts/python.exe scripts/stage5_guard.py check
.venv/Scripts/python.exe scripts/stage5_load.py --scenario c
.venv/Scripts/python.exe scripts/stage5_load.py --scenario e --duration 480 --rate 2
.venv/Scripts/python.exe scripts/stage5_failure.py --scenario pg-pause --hold 20
.venv/Scripts/python.exe scripts/stage5_failure.py --scenario pg-connections
PYTHONPATH=src .venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe scripts/coverage_report.py --min 85
```

---

## U. Files added and changed

See `docs/STAGE5_CHANGELOG.md` for the complete table. Summary: seven new Stage 5 scripts/compose
files, eight Stage 5 documents, one source fix (`ingestion.py`, `ports.py`, both adapters, contract
test), two CI correctness fixes, and status updates to `README.md`, `docs/ARCHITECTURE.md` and
`PROJECT_STATUS.md`. No development configuration, volume, migration or state-machine semantics were
touched.

---

## V. What this stage did not prove

Explicitly **not tested** at the Stage 5 audit (GitHub Actions execution of the Stage 5/P0 workflow; the previous `main`
branch run 46589602773 succeeded and the updated P0 workflow later passed as run 51734300286), any Kubernetes
behaviour, real-provider failure handling, network partitions, disk-full, clock skew, TLS,
dependency CVEs, a soak run, and recovery from schema loss without an operator. Those are named here so that nothing above is read as broader
than it is.

---

## W. Verdict

RootLens behaves predictably within a bounded envelope: **0 failed incidents, 0 duplicate remediation
actions, 0 lost outbox intents, an intact audit chain and a responsive readiness probe across every
load and failure scenario executed.** It degrades by queueing, not by failing, and it recovers from
frozen/killed dependencies and workers without operator action.

The honest limits: throughput is a few incidents per second per worker on this host with the mock
provider; ingest serialises on one global correlation lock; the incident list endpoint is unpaginated
and was itself a load generator; Kubernetes support is a reviewed manifest that has never been
applied; CI does not currently exercise the full stack and masks its linters; and a real deployment
must not run with the accelerated clock.

One measured source fix was made (48× on the changed read path, no measurable end-to-end change at
10–100 incidents), and it is reported exactly that way.
