# Stage 5 changelog

Stage 5 added production-reliability validation (bounded load, multi-worker contention, infrastructure
failure injection, CI/Kubernetes/security/coverage audits) and one measured source fix. The
development stack, its data and its volumes were not modified, reset or rebuilt.

## Added

| File | Purpose |
|---|---|
| `infra/docker/docker-compose.loadtest.yml` | disposable load stack: project `rootlens-stage5-load`, loopback ports 55433/56380/18001, PostgreSQL on tmpfs, load-only credentials, shortened queue timings, worker gated on API readiness |
| `scripts/stage5_guard.py` | fail-closed isolation gate: fixed target tuple, compose project label checks, container lookup by service label, `fault()` lifecycle actions, bounded retry for transient Docker failures |
| `scripts/stage5_load.py` | bounded load runner (scenarios A–E): ingest latency, queue/outbox sampling, container stats, terminal polling, safety invariants, development-state comparison, JSON artifacts |
| `scripts/stage5_failure.py` | failure-injection harness: pause/restart/kill PostgreSQL, Redis, API and workers; bounded probe window; recovery timing; invariants |
| `scripts/stage5_scan_bench.py` | read-only A/B of the correlation read path (old `1 + N` queries vs the new 2) |
| `docs/STAGE5_LOAD_TEST_PLAN.md` | approved plan, executed status, recorded deviations |
| `docs/STAGE5_PERFORMANCE_REPORT.md` | measured throughput/latency, the one fix and its before/after evidence, measurement-integrity notes |
| `docs/STAGE5_FAILURE_INJECTION.md` | infrastructure failure scenarios and observed recovery |
| `docs/STAGE5_CI_VALIDATION.md` | CI audit, two reproduced defects, fixes, remaining gaps |
| `docs/STAGE5_KUBERNETES_VALIDATION.md` | static review of the manifest (12 findings), explicitly not applied |
| `docs/STAGE5_SECURITY_REVIEW.md` | control inventory and eight findings |
| `docs/STAGE5_FINAL_REPORT.md` | the stage's answer: what was executed, verified, static, simulated, untested |
| `docs/STAGE5_CHANGELOG.md` | this file |
| `artifacts/stage5/*.json`, `artifacts/stage5/logs/` | raw evidence for every run |
| `artifacts/backups/stage5-pre/` | pre-change copy of `src`, `tests`, `scripts`, `infra`, `docs`, `.github`, `alembic`, `pyproject.toml`, `alembic.ini`, `README.md`, `PROJECT_STATUS.md` |

## Changed

| File | Change | Why |
|---|---|---|
| `src/rootlens/ingestion.py` | correlation reads only non-terminal incidents (SQL-side filter) and fetches all their event types in one query | remove an O(N) query fan-out from the serial section of ingest |
| `src/rootlens/ports.py` | new `Repository.event_types_by_incident(ids)` | declare the batched read |
| `src/rootlens/adapters/memory.py` | implementation of the batched read | contract parity |
| `src/rootlens/integrations/sqlalchemy_repository.py` | `SELECT DISTINCT incident_id, event_type … WHERE incident_id IN (…)` | one round trip instead of N |
| `tests/contract/contracts.py` | asserts the batched read equals the per-incident read, omits unknown ids, short-circuits empty input | prove both adapters agree |
| `scripts/coverage_report.py` | discovers the five service-free suites instead of all of `tests/` | the integration suite raised during discovery, so the CI coverage gate could never pass |
| `.github/workflows/ci.yml` (unit job) | installs `.[api,db,queue,otel,dev]` and runs `pytest -q` | `unittest discover -s tests` imported `tests/integration` and failed |
| `README.md` | Stage 5 documentation links, updated limitations | discoverability and accuracy |
| `docs/ARCHITECTURE.md` | correlation step documents the two-query read | keep the diagram of the write path accurate |
| `PROJECT_STATUS.md` | Stage 5 section, current test/lint numbers, updated remaining work | status of record |
| `docs/STAGE5_LOAD_TEST_PLAN.md` | status moved from DRAFT to approved-and-executed, deviations recorded | the plan is now history, not a proposal |

## Deliberately not changed

- `infra/docker/docker-compose.yml`, `.env`, the development database, its volumes, approvals and audit
  rows. Every run compared the development PostgreSQL digest before and after; it was identical
  throughout.
- `alembic/` — the ingest fix is a query change, not a schema change; no migration was needed.
- `ruff`/`mypy` debt. It remains 127 findings / 47 errors and CI still masks both; fixing them is a
  separate, larger change (documented in `STAGE5_CI_VALIDATION.md` C2).
- The global correlation lock. Removing the read fan-out does not remove the serial section; the next
  steps are listed in `STAGE5_PERFORMANCE_REPORT.md` §3.4.
