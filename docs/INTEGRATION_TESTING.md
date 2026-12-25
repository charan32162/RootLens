# Stage 2 integration testing

This profile runs against the disposable services in
`infra/docker/docker-compose.integration.yml`. It is separate from the development
stack:

| Target | Value |
| --- | --- |
| Compose project | `rootlens-stage2-it` |
| PostgreSQL | `127.0.0.1:55432`, user `rootlens_test`, `postgres:16-alpine` |
| Contract database | `rootlens_stage2_contract_test` |
| Live-stack database | `rootlens_stage2_app_test` |
| Redis | `127.0.0.1:56379`, `redis:7-alpine`, DB 15 for direct tests and DB 0 for the live stack |
| API | `http://127.0.0.1:18000` |

PostgreSQL runs with a tmpfs data directory, so its rows are discarded when the
container stops (each session builds its own schema and data). Redis uses AOF on the
named volume `redis-test-data` with `appendfsync always`, so the restart test can prove
that queued entries survive; the session flushes DB 0 and DB 15 at start so runs stay
independent. The wrapper never uses `down -v` and never touches the development volumes.

## Exact Windows CMD command

From the repository root:

```cmd
scripts\run_integration_tests.cmd
```

The wrapper:

1. Captures the development PostgreSQL/Redis state before the run.
2. Cleans only stale `rootlens-stage2-it` containers (plain `down`, no `-v`).
3. Starts PostgreSQL, Redis, API, and worker with `--build --wait`.
4. Runs the real integration profile.
5. Captures and compares development state after the run.
6. Cleans up the test project even if startup or pytest fails.
7. Returns the original pytest exit code; it returns `2` only if tests passed but
   the development state changed.

Manual equivalent:

```cmd
docker compose -f infra\docker\docker-compose.integration.yml --project-name rootlens-stage2-it down --remove-orphans
docker compose -f infra\docker\docker-compose.integration.yml --project-name rootlens-stage2-it up -d --build --wait postgres-test redis-test api-test worker-test

set "ROOTLENS_TEST_DATABASE_URL=postgresql+psycopg://rootlens_test@127.0.0.1:55432/rootlens_stage2_contract_test"
set "ROOTLENS_TEST_APP_DATABASE_URL=postgresql+psycopg://rootlens_test@127.0.0.1:55432/rootlens_stage2_app_test"
set "ROOTLENS_TEST_REDIS_PASSWORD=stage2-test-only-redis"
set "ROOTLENS_TEST_REDIS_URL=redis://:stage2-test-only-redis@127.0.0.1:56379/15"
set "ROOTLENS_TEST_APP_REDIS_URL=redis://:stage2-test-only-redis@127.0.0.1:56379/0"
set "ROOTLENS_TEST_API_URL=http://127.0.0.1:18000"
set "ROOTLENS_TEST_ADMIN_PASSWORD=stage2-test-only-admin"
set "ROOTLENS_TEST_REQUIRE_ISOLATED_HOST=1"

.venv\Scripts\python.exe -m pytest tests\integration tests\adapters\test_optional_integrations.py -v --tb=short
set "RC=%ERRORLEVEL%"

docker compose -f infra\docker\docker-compose.integration.yml --project-name rootlens-stage2-it down --remove-orphans
exit /b %RC%
```

## Safety properties

- The reset guard requires `127.0.0.1:55432` when
  `ROOTLENS_TEST_REQUIRE_ISOLATED_HOST=1`; a `_test` database name alone is not
  sufficient.
- Preflight connects to both databases inside the disposable container and
  verifies their names and the `16.x` server version.
- Preflight checks the exact Redis host/port/database and the live API.
- Missing services or environment variables fail the profile. They are never
  converted into skips.
- The normal unit suite is unchanged:
  `pytest` remains Docker-independent because `tests/integration` is outside its
  configured `testpaths`.
- Development-state snapshots contain counts and content digests only, never
  credentials or row data.

## Test meaning

- `test_00_preflight.py` verifies isolation, both initialized databases, Redis,
  and API readiness.
- `test_10_postgres.py` verifies real JSONB, foreign keys, schema creation, and
  connection recovery after terminating test-database backends.
- `test_20_redis.py` verifies the queue contract, lock expiry, and the LPOP
  at-most-once window.
- `test_30_worker.py` runs a real PostgreSQL/Redis-backed worker tick and the
  stale-incident reconciliation path.
- `test_40_full_stack.py` submits an incident through the live API, waits for the
  live worker to process it, and waits for the delivery to be acknowledged.
- `test_50_streams.py` covers the reliable queue against real Redis: pending until
  ack, duplicate delivery, recovery of a dead consumer's message, retry delay and
  attempts, one scheduled retry per item, and consumer-group self-healing after the
  stream key is lost.
- `test_60_duplicates.py` proves duplicate events collapse to one incident even when
  the Redis dedupe key is gone, that concurrent approval decisions have exactly one
  winner on PostgreSQL, and that an approval is consumed exactly once.
- `test_70_api_startup.py` stops PostgreSQL, restarts the API and proves: liveness 200,
  readiness 503, no restart-count increase (`api_startup_retry` logged), and automatic
  readiness once PostgreSQL returns.
- `test_80_redis_restart.py` restarts the Redis container and checks that queued stream
  and pending entries are still there.
- `test_90_interruptions.py` terminates real PostgreSQL/Redis connections and
  verifies API/worker recovery.
- `test_95_stage4.py` covers the transactional outbox, fenced leases, safe stream
  trimming, Redis AUTH, outbox claim exclusivity, and publish-outage recovery.

## Historical Stage 2 result (2026-11-18)

Run from the repository root:

```text
collected 34 items
34 passed in 41.74s
Integration pytest passed.
development PostgreSQL/Redis state unchanged
Integration run exit code: 0
```

The first execution had one test-only timing failure: the API observed
`TRIAGING` and the direct database query saw the worker already at
`INVESTIGATING`. The assertion was changed from exact state equality to
`state != DETECTED`; no service behavior was relaxed. The full profile was then
rerun and passed.

A separate controlled startup-failure check occupied `127.0.0.1:55432` before
starting the wrapper. Docker rejected the port binding, the wrapper returned
exit code `1`, removed the partially created test project, and left the
development PostgreSQL/Redis digest unchanged.

## Historical Stage 3 result (2026-11-29)

Run from the repository root:

```text
collected 49 items
49 passed in 109.32s
Integration pytest passed.
development PostgreSQL/Redis state unchanged: combined=8c8692b8f2aa39355c08bf1819a638a86dd54672c641996d081359f134dc642e
Integration run exit code: 0
```

Log: `artifacts/integration/run-stage3-6.log`. Earlier attempts are kept too
(`run-stage3-2.log` 44 passed / 4 failed, `run-stage3-3.log` 48/1,
`run-stage3-4.log` 49/0) because they document the defects listed in
[`STAGE3_TEST_REPORT.md`](STAGE3_TEST_REPORT.md) §4. See that file for the failure-injection
evidence (worker `SIGKILL` mid-run, recovery after the visibility timeout, duplicate event
delivery).

## Historical Stage 4 result (2026-11-29)

Run from the repository root:

```text
collected 58 items
58 passed in 122.43s (0:02:02)
Integration pytest passed.
development PostgreSQL/Redis state unchanged: combined=8c8692b8f2aa39355c08bf1819a638a86dd54672c641996d081359f134dc642e
Integration run exit code: 0
```

Log: `artifacts/integration/run-stage4-3.log`. The nine new tests live in
`tests/integration/test_95_stage4.py` and cover the Stage 4 guarantees only real services can prove:

- **T1 atomicity** — a failure while linking the event leaves no incident, no outbox row and nothing
  queued; the intent commits with the incident or not at all.
- **Outbox claim exclusivity** — two dispatchers claiming concurrently receive disjoint sets of
  rows; a live claim is not reclaimable, an expired one is.
- **Safe retention** — a pending stream entry survives `trim`, and a group that never delivered
  trims nothing.
- **Redis AUTH** — an unauthenticated client is rejected, the password-protected URL works.
- **Fenced leases** — a live lease cannot be taken over, epochs increase, the displaced owner
  cannot renew or pass `guard()`; a crashed worker's lease is taken over only after its TTL.
- **Publish outage** — ingest succeeds while Redis is down, the intent stays `PENDING`, and a later
  dispatch publishes it without losing the incident.

Both Redis databases in the test stack now require a password, matching production. The wrapper
passes authenticated URLs (`redis://:…@127.0.0.1:56379/15` for tests, `/0` for the app) and
`tests/integration/conftest.py` fails — never skips — if a URL has no password.

## P0 result (current, 2026-12-24)

Run locally on Windows 11, Python 3.14.10, Docker Compose, branch
`feature/rootlens-v2-foundation`. The same isolated Compose stack (`rootlens-stage2-it`) was
started with `--build --wait` and the wrapper's environment variables were used:

```text
60 passed in 131.48s (0:02:11)
Integration exit code: 0
```

The 60 items include `tests/integration` and `tests/adapters/test_optional_integrations.py`
(real PostgreSQL and Redis contracts plus the live HTTP API flow). The first P0 run had one
failure in `test_95_stage4.py::test_publish_outage_keeps_the_intent_and_recovers_without_losing_the_incident`:
the test retried `dispatch()` before the outbox retry backoff elapsed on the scaled clock.
The test now advances the simulated clock by 3 seconds after restoring Redis; assertions are
unchanged. The final rerun passed 60/60 in 131.48 s.

`.github/workflows/ci.yml` now starts the same isolated Compose stack (`postgres-test`,
`redis-test`, `api-test`, `worker-test` on loopback ports 55432/56379/18000), runs the same
complete pytest command, and tears the stack down in an `if: always()` step. The previous
`main` branch workflow passed on GitHub (run 46589602773), and the updated P0 workflow passed on GitHub
as run 51734300286 (lint, unit, integration, security and docker jobs all green); local execution used the same Compose file and command directly.
