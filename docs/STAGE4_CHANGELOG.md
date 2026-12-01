# Stage 4 changelog

Scope: transactional outbox, real Alembic migrations, safe Redis Stream retention, multi-worker
fencing, Redis authentication, tests and documentation. No feature was removed and no existing
public API, approval rule, audit record or incident state changed.

## Added

| File | Purpose |
|---|---|
| `src/rootlens/agent/outbox.py` | `OutboxDispatcher`: claim (SKIP LOCKED + lease), publish, mark, backoff, dead-letter, prune, stats |
| `src/rootlens/agent/fencing.py` | `IncidentLease`, `fenced()`, `guard()` — renewable fenced lease whose guard is checked before mutations |
| `src/rootlens/errors.py` (`LockLostError`) | distinct error for "another worker owns this incident now" |
| `alembic/versions/0001_baseline_baseline_schema.py` | the pre-Stage-4 schema (17 tables); adoption point for existing databases |
| `alembic/versions/0002_transactional_outbox_transactional_outbox.py` | `outbox_events` |
| `scripts/migrate.py` | adopt-then-upgrade helper (`--check`, `--stamp-only`), refuses unsafe/partial schemas, never prints the URL |
| `tests/unit/test_outbox.py` | dispatch, backoff, dead-letter, idempotent intent, duplicate repair, publish outage |
| `tests/unit/test_fencing.py` | epoch monotonicity, no takeover of a live lease, stale token refused, guard after loss, heartbeat |
| `tests/integration/test_95_stage4.py` | T1 rollback, claim exclusivity, trim safety, Redis AUTH, live-lease takeover, lease expiry, publish outage |
| `docs/TRANSACTIONAL_OUTBOX.md` | design, transaction boundary, dispatch protocol, operations, limitations |
| `docs/ALEMBIC_MIGRATIONS.md` | revisions, adoption matrix, dev-stack command, adding a revision |
| `docs/QUEUE_RETENTION.md` | why `MAXLEN` was removed, the settled boundary, refusal cases |
| `docs/MULTI_WORKER_SAFETY.md` | fence design, guard points, contention behaviour, timing rules |
| `docs/STAGE4_TEST_REPORT.md` | executed commands and results |
| `docs/STAGE4_CHANGELOG.md` | this file |

## Changed

| File | Change |
|---|---|
| `src/rootlens/ingestion.py` | T1: incident + links + timeline + outbox intent in one `UnitOfWork` transaction (create and merge); post-commit `dispatch_event`; `_requeue` repairs a duplicate's lost publish; `_NoUnitOfWork` rollback path |
| `src/rootlens/ports.py` | `renew_lock`, `lock_token`, `owner` on `acquire_lock`; `trim`; `UnitOfWork`; `OutboxRecord`/`OutboxStore` |
| `src/rootlens/agent/processor.py` | renewable `IncidentLease` per incident, `fenced(lease.guard)`, `LockLostError` handling, no `break_lock`, defers instead of acknowledging when the lease is held |
| `src/rootlens/agent/workflow.py`, `state_machine.py`, `tools/registry.py` | `guard()` before mutations (no signature changes; `ContextVar`) |
| `src/rootlens/worker.py` | dispatch outbox before claiming; retention pass; outbox pruning; three independent schedulers |
| `src/rootlens/core.py`, `integrations/bootstrap.py` | outbox store/dispatcher wiring, one repository serving as repo + unit of work + outbox, lease settings |
| `src/rootlens/config.py` | `QueueConfig` lease/trim/outbox fields; `redis_url`, `redis_require_tls`; `validate_redis_url()` fails fast in production without a password (and without `rediss://` unless explicitly allowed); `_as_bool` no longer treats `"0"` as true |
| `src/rootlens/integrations/sqlalchemy_models.py` | `OutboxRow` (`outbox_events`) with status/attempts CHECK constraints and claim/created indexes |
| `src/rootlens/integrations/sqlalchemy_repository.py` | `transaction()` with an ambient session (`_AMBIENT` ContextVar), outbox store methods (dialect `ON CONFLICT`, `FOR UPDATE SKIP LOCKED` claim, fenced mark/reschedule/fail, prune, stats) |
| `src/rootlens/integrations/redis_adapters.py` | fenced Lua acquire/renew, `lock_token`, no `MAXLEN` on `XADD`, `trim()` with numeric id comparison, `ReliableListQueue.trim()` returns 0 |
| `src/rootlens/adapters/memory.py` | in-memory outbox store, `transaction()`, fenced locks on a wall-clock dict, `trim()` |
| `alembic/env.py` | `ROOTLENS_DATABASE_URL` only, `NullPool`, `compare_type`, `render_item` for `UTCDateTime` |
| `alembic/script.py.mako` | typed revision template |
| `alembic.ini` | `prepend_sys_path = src`, no URL |
| `infra/docker/docker-compose.yml` | Redis `--requirepass`, `REDIS_PASSWORD`, authenticated healthcheck, app `ROOTLENS_REDIS_URL` with credentials |
| `infra/docker/docker-compose.integration.yml` | disposable Redis password + authenticated healthcheck and URLs |
| `infra/docker/Dockerfile` | ships `alembic/`, `alembic.ini`, `scripts/migrate.py` so migrations can run in-container |
| `infra/kubernetes/rootlens.yaml` | Redis `requirepass` from a Secret; app URL carries the password |
| `.github/workflows/ci.yml` | Redis service starts with a password; test URLs authenticate |
| `scripts/run_integration_tests.cmd` | authenticated Redis URLs and `ROOTLENS_TEST_REDIS_PASSWORD` |
| `scripts/dev_state.py` | authenticates `redis-cli` with the container's `REDIS_PASSWORD` without putting it in argv |
| `.env.example` | `REDIS_PASSWORD`, production password note, Stage 4 rollback levers |
| `tests/integration/conftest.py` | requires a password in the test Redis URLs |
| `tests/unit/test_reliable_queue.py` | takeover test rewritten to the safe semantics; stale-write and no-`maxlen` assertions |
| `docs/ARCHITECTURE.md`, `PROJECT_STATUS.md`, `README.md`, `docs/INTEGRATION_TESTING.md` | Stage 4 sections, commands and results |

## Not changed

- Incident state machine states/transitions, approval semantics, audit chain format, API routes and
  payloads, tool policies, remediation safety rules, simulation scenarios.
- Development data: PostgreSQL and Redis content digests identical before and after every run.
- `tests/` assertions were not weakened; the one rewritten test encodes the new, stricter lock
  semantics (no force-break) instead of the old one.
