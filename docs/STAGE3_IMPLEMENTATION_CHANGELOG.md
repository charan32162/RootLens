# Stage 3 implementation changelog

Scope: reliable at-least-once delivery, idempotent processing, API startup resilience and
Redis durability. No database schema change, no migration, no new runtime dependency.

Baseline backup before any edit: `artifacts/backups/stage3-pre/` (copies of every file
that was going to be modified) plus `dev-db.sql`, `dev-counts.txt` (`2|6|85`) and
`redis-dbsize.txt` (`0`).

## Source

### `src/rootlens/ports.py`
- Added `Delivery` (queue, id, item, attempts) and the `ReliableQueue` protocol:
  `enqueue`, `claim`, `ack`, `schedule_retry`, `promote_due`, `recover`, `size`.
- Added `Repository.event_by_key` (PostgreSQL is the authority for duplicates) and
  `Repository.consume_approval` (atomic `APPROVED -> CONSUMED`).
- Added `KeyValueStore.break_lock` — force-release a lock whose owner is presumed dead.
- Documented the guarantee: implementations must never drop a claimed message; duplicate
  delivery is expected and callers must be idempotent.

### `src/rootlens/config.py`
- `QueueConfig` (`mode`, `group`, `prefix`, `visibility_timeout_s`, `retry_base_s`,
  `retry_max_s`, `reconcile_stale_s`) and `StartupConfig` (`base_delay_s`,
  `max_delay_s`, `jitter`), read from `ROOTLENS_QUEUE_*` / `ROOTLENS_STARTUP_*`.

### `src/rootlens/core.py`
- The work queue is built from configuration instead of always being the raw list.

### `src/rootlens/adapters/memory.py`
- `InMemoryQueue` now implements the full reliable contract (claim/ack/recover/
  schedule_retry/promote_due/size), so unit tests exercise the same semantics as Redis.
- `consume_approval` mirrors the single conditional UPDATE; `add_event` rejects a
  duplicate `event_key`; `break_lock` added.

### `src/rootlens/integrations/redis_adapters.py`
- `RedisStreamQueue` (default): `XADD`, `XREADGROUP`, `XACK`, `XAUTOCLAIM`, retry ZSET,
  group creation with `MKSTREAM`, attempts derived from the stream field / `XPENDING`.
- `ReliableListQueue` (rollback, `ROOTLENS_QUEUE_MODE=list`): the old RPUSH/LPOP
  behaviour, explicitly at-most-once.
- `_call` self-heals a lost group: on `NOGROUP` / `no such key` it recreates the group and
  retries once instead of poisoning the process.
- `break_lock` for the Redis KV adapter.

### `src/rootlens/agent/processor.py`
- Claim → process → acknowledge; `recover_pending` promotes due retries and re-claims
  abandoned entries with `XAUTOCLAIM` (visibility timeout).
- Transient infrastructure errors leave the message pending (`delivery_deferred`) and are
  never treated as incident failures.
- A non-permanent failure schedules exactly one delayed retry with exponential backoff
  and ±20 % jitter; exhaustion dead-letters the incident, writes an audit record and
  transitions to `FAILED`.
- `_run_incident` returns `(outcome, lock_busy)` so "retry scheduled" (ack) and "lock
  held elsewhere" (do **not** ack) are no longer conflated.
- Recovered deliveries take over the previous owner's stale lock (`break_lock`), bounded
  by the visibility timeout having already declared that owner dead.
- `_dead_letter` tolerates a missing incident row.

### `src/rootlens/agent/workflow.py`
- Before executing a remediation action, look for durable evidence that the same action
  already ran (`_prior_execution` over `tool_calls`, matched by action fingerprint):
  skip and record "not repeated", or escalate when the tool is not idempotent.

### `src/rootlens/tools/schemas.py`
- `ToolSpec.idempotent` (default `True`) so an unknown outcome for a non-idempotent tool
  escalates instead of repeating.

### `src/rootlens/ingestion.py`
- `DuplicateEventError` from the unique `event_key` constraint is translated into the same
  idempotent `duplicate` answer, and the Redis dedupe key is repaired from PostgreSQL.

### `src/rootlens/approvals.py`
- Decisions go through the atomic `consume_approval` path; a second decision cannot
  execute the same approval.

### `src/rootlens/integrations/sqlalchemy_repository.py`
- `event_by_key`, `add_event` flushing the FK parent before the event, duplicate
  classification, `consume_approval` as one conditional UPDATE, `connect_timeout=5`.

### `src/rootlens/integrations/bootstrap.py`
- `build_work_queue(settings, redis)` and `build_clock(env)` so the API, worker and JWT
  codec share one clock definition.

### `src/rootlens/integrations/fastapi_app.py`
- `DeferredCore`: every endpoint answers 503 until the core is installed.
- `startup_with_retry`: first attempt inline with `attempts_limit=1`; transient failures
  raise `StartupPending` and continue in a background task; non-transient errors abort
  startup immediately (`api_startup_failed`).
- `startup_backoff` (exponential, capped, jittered), `stop.wait()` so SIGTERM interrupts
  the wait, stop handlers installed and restored around startup.
- `configure_logging()` runs in `app_factory` so structured logs reach the container.
- `/healthz` no longer depends on PostgreSQL/Redis; `/readyz` probes both.

### `src/rootlens/integrations/worker.py`
- Each cycle: `recover_pending` → `process_all` → `resume_waiting` → `reconcile`
  (periodic via `ReconcileScheduler`), so the database sweep acts as the dispatcher of
  last resort.

## Infrastructure

### `infra/docker/docker-compose.yml` (development)
- Redis: `--appendonly yes --appendfsync everysec --aof-use-rdb-preamble yes`, data on
  the named volume `redisdata` (the existing volume was not replaced).
- PostgreSQL untouched: same image, same `pgdata` volume, same credentials.

### `infra/docker/docker-compose.integration.yml` (disposable)
- Redis: AOF `always` on the named volume `redis-test-data`; the `tmpfs` mount was
  removed because it discarded the AOF on a container stop.
- No `down -v` anywhere; the wrapper still only removes containers.

## Tests added or extended

New:

- `tests/unit/test_reliable_queue.py` — claim/ack, pending recovery, retry delay and
  attempts, single scheduled retry, exhaustion/dead-letter, terminal redelivery no-op,
  lock prevents duplicate processing **and the delivery stays pending**, recovered
  delivery takes over a dead worker's lock.
- `tests/unit/test_idempotency.py` — duplicate event classification, evidence-based
  action recovery, non-idempotent unknown outcome escalates, approval single use.
- `tests/unit/test_api_startup.py` — retry/backoff, non-transient errors abort, SIGTERM
  during backoff, readiness gate.
- `tests/integration/test_50_streams.py` (8), `test_60_duplicates.py` (3),
  `test_70_api_startup.py` (1), `test_80_redis_restart.py` (1).

Extended:

- `tests/contract/contracts.py` — reliable-queue contract, `break_lock`, `event_by_key`,
  `consume_approval`.
- `tests/integration/conftest.py` — `targets`, `build_test_core`, `api_client`, docker
  helpers (combined stdout+stderr), restart counts, session Redis flush.
- `tests/integration/test_40_full_stack.py`, `test_30_worker.py`,
  `tests/agent/test_workflow.py`, `tests/unit/test_worker_resilience.py`,
  `tests/unit/test_foundation.py` — adapted to the reliable queue semantics without
  weakening any assertion (the lock test became stricter: it now also proves the message
  is not acknowledged).

## Documentation

- `docs/QUEUE_RELIABILITY_DESIGN.md`
- `docs/API_STARTUP_RESILIENCE.md`
- `docs/REDIS_DURABILITY.md`
- `docs/MESSAGE_IDEMPOTENCY.md`
- `docs/STAGE3_TEST_REPORT.md`
- `docs/STAGE3_IMPLEMENTATION_CHANGELOG.md` (this file)
- `docs/INTEGRATION_TESTING.md`, `PROJECT_STATUS.md`, `docs/ARCHITECTURE.md` updated
  where they still described the at-most-once queue and the startup crash loop.

## Artefacts kept for audit

| Path | Content |
|---|---|
| `artifacts/backups/stage3-pre/` | pre-Stage-3 copies of every modified file |
| `artifacts/backups/stage3-pre/dev-db.sql`, `dev-counts.txt`, `redis-dbsize.txt` | development data snapshot before changes |
| `artifacts/integration/run-stage3-{2,3,4,6}.log` | every integration attempt, including failures |
| `artifacts/integration/api-test-70-full.log` | full container log of the startup-retry reproduction |
| `artifacts/stage3/failure_injection.py` | crash/duplicate injection script |
| `artifacts/stage3/failure_injection_evidence.txt` | its final PASS output |

## Rollback

1. Queue: set `ROOTLENS_QUEUE_MODE=list` and restart the worker (old RPUSH/LPOP
   behaviour, at-most-once). No data migration.
2. API startup: revert `create_app(..., bootstrap=...)` to the eager build; no schema or
   configuration change is involved.
3. Redis: the durability flags can be removed and the volumes kept; nothing else depends
   on them.
4. Code: restore the files listed above from `artifacts/backups/stage3-pre/`. No database
   change has to be undone, because Stage 3 changed no schema.
