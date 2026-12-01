# Stage 4 test report

Executed 2026-11-29 on Windows 11, Git Bash, Python 3.13.7 venv, Docker 28 (PostgreSQL 16,
Redis 7.4). Every number below is from a command actually run in this session; nothing is
estimated.

## 1. Baseline preserved before any change

| Check | Command | Result |
|---|---|---|
| Development data backup | `pg_dump` → `artifacts/backups/stage4-pre/dev-db.sql` | 121 366 bytes |
| Source/staged backup | copy of `src`, `alembic`, `scripts`, `infra`, `tests`, `docs`, `pyproject.toml`, `alembic.ini`, `README.md`, `PROJECT_STATUS.md` | `artifacts/backups/stage4-pre/` |
| Development rows before | `select count(*)` on 6 tables | incidents 2, incident_events 6, incident_timeline 27, audit_logs 85, approvals 1, remediation_actions 2 |

## 2. Docker-free suite

```console
$ .venv/Scripts/python.exe -m pytest tests -q --ignore=tests/integration
295 passed, 4 skipped, 18 subtests passed in 18.43s

$ .venv/Scripts/python.exe scripts/lint.py
checked 106 files, 66 modules: OK
```

Baseline before Stage 4 was 280 passed / 4 skipped / 18 subtests. The 15 new tests are
`tests/unit/test_outbox.py` and `tests/unit/test_fencing.py` (plus the rewritten takeover and
stale-write cases in `tests/unit/test_reliable_queue.py`). The 4 skips are the optional
SQLAlchemy/Redis adapter contracts, which run in the integration profile below.

## 3. Integration profile (real PostgreSQL + password-protected Redis + live API + worker)

```console
$ cmd.exe //c "scripts\run_integration_tests.cmd" > artifacts/integration/run-stage4-3.log 2>&1
collected 58 items
58 passed in 122.43s (0:02:02)
Integration pytest passed.
development PostgreSQL/Redis state unchanged: combined=8c8692b8f2aa...642e
Integration run exit code: 0
```

Stage 3 baseline was 49 passed. The 9 new tests are in `tests/integration/test_95_stage4.py`:

| Test | Property |
|---|---|
| `test_failed_link_rolls_back_the_incident_and_its_outbox_intent` | T1 atomicity: a mid-transaction failure leaves no incident, no outbox row, nothing queued |
| `test_outbox_row_is_committed_with_the_incident_or_not_at_all` | the intent is inside T1, not after it |
| `test_successful_ingest_commits_exactly_one_outbox_intent_and_publishes_it` | one `DISPATCHED` row, one queued delivery; a correlated second event adds no second intent |
| `test_concurrent_claims_never_return_the_same_row` | two dispatchers under `FOR UPDATE SKIP LOCKED` split 6 rows with no overlap; a live lease is not reclaimable, an expired one is |
| `test_trim_never_removes_a_pending_entry_and_refuses_when_unprovable` | a pending entry survives `trim`; a group that never delivered trims 0 |
| `test_redis_rejects_unauthenticated_clients` | `NOAUTH` on an unauthenticated connection, `PONG` with the password |
| `test_live_lease_blocks_takeover_and_the_old_owner_cannot_renew` | live lease not stealable; epochs increase; stale token cannot renew or pass `guard()` |
| `test_expired_lease_of_a_crashed_worker_is_taken_over` | failure injection: no heartbeat, no release → takeover only after the TTL |
| `test_publish_outage_keeps_the_intent_and_recovers_without_losing_the_incident` | failure injection: Redis down at publish time → `PENDING=1`, later dispatch → `DISPATCHED=1` and one delivery |

## 4. Alembic verification (disposable PostgreSQL 16 container, port 55433)

The development database was never used for these checks. A throwaway container
(`rootlens-mig-pg`) held every scratch database.

| Check | Result |
|---|---|
| `upgrade 0001_baseline` on an empty database | 17 tables; columns, indexes and the 14 CHECK constraints identical to `Base.metadata.create_all` |
| `revision --autogenerate` after 0001 | produced only `outbox_events` (no spurious diffs) |
| `upgrade head` | 18 application tables + `alembic_version`; identical to `create_all` apart from `alembic_version` |
| `downgrade base` | leaves exactly `alembic_version` (1 table) |
| `upgrade head` again | recreates 19 tables (18 + `alembic_version`), revision `0002_transactional_outbox` |
| `scripts/migrate.py --check` on a 17-table legacy database | `plan: stamp 0001_baseline (adopt existing schema), then upgrade head`; nothing written |
| `scripts/migrate.py` on the same database, seeded with 1 `users` row | stamped 0001, upgraded to 0002, `users` row still present (1), `outbox_events` created |
| `scripts/migrate.py` on an 18-table database created by the current models (`create_all`) | `stamp 0002_transactional_outbox` — no DDL, correct adoption for the dev stack |
| `scripts/migrate.py` on an empty database | `upgrade head` → 19 tables |
| `scripts/migrate.py` on a partial schema (only `users`) | refused, exit 1, reason printed, nothing written |
| `scripts/migrate.py` re-run at head | `plan: nothing to do`, exit 0 |
| URL handling | only `driver://host/database` is printed; the password never appears in output |

## 5. Failure injection

| Injected failure | Expected | Observed |
|---|---|---|
| `link_event` raises inside T1 | full rollback | no incident, `PENDING=0`, queue empty |
| outbox insert raises inside T1 | full rollback | no incident, `PENDING=0`, queue empty |
| Redis unreachable during post-commit publish (`ConnectionError`) | ingest still succeeds; intent retained | `status="created"`, `PENDING=1`, `DISPATCHED=0`, queue empty; after recovery `dispatch()` → `DISPATCHED=1`, one delivery |
| worker killed while holding a lease (no heartbeat, no release) | no takeover until expiry, then takeover | acquire by worker-b refused while live; after TTL, `worker-b:<epoch>` granted |
| takeover while the lease is live | refused, never force-broken | `acquire()` returned `False`; lock still owned by the first worker |
| displaced worker writes | refused by the fence | `renew()=False`, `guard()` raised `LockLostError` |
| unauthenticated Redis client | rejected | `redis.exceptions.AuthenticationError` |
| trim with a pending entry / unprovable boundary | never delete pending / trim nothing | pending entry recovered after trim; fresh group trimmed 0 |
| migration on a partial schema | refuse | exit 1 with the missing-table reason |

Existing Stage 3 injections still pass in the same run: worker `SIGKILL` mid-run with recovery via
`XAUTOCLAIM` (`test_50_streams.py`), duplicate delivery (`test_60_duplicates.py`), Redis restart with
queued messages (`test_80_redis_restart.py`), connection termination (`test_90_interruptions.py`).

## 6. Development database preservation

`scripts/run_integration_tests.cmd` snapshots the development PostgreSQL/Redis digests before and
after every run and fails the run if they differ.

```text
development state: postgres=25e8a0022be0 redis=ba5a36b1108b combined=8c8692b8f2aa
development PostgreSQL/Redis state unchanged: combined=8c8692b8f2aa39355c08bf1819a638a86dd54672c641996d081359f134dc642e
```

Row counts after all Stage 4 work: incidents 2, incident_events 6, incident_timeline 27,
audit_logs 85, approvals 1, remediation_actions 2 — unchanged. No volume was deleted, no
`down -v` was run, no migration was applied to the development database.

## 7. Honestly reported failures

1. **First integration run:** `1 failed, 55 passed`. The failure was in the new test's own
   assertion: the merge path returns `status="correlated"`, and the test expected
   `{"duplicate", "merged"}`. The test was corrected to accept the real contract and to assert the
   incident id and the exact outbox counts; no production behaviour was changed. The suite then
   passed 56/56 (`run-stage4-2.log`).
2. **First `migrate.py` version** refused a *fresh* database (it treated "0 tables" as an incomplete
   schema). Fixed by only applying the completeness checks when tables exist; re-verified on a fresh
   database.
3. **First `migrate.py` version** would have failed on the development stack, because the dev API has
   already created `outbox_events` with `create_all`; stamping `0001_baseline` would then try to
   create it again. Fixed by stamping the head revision when the database already matches it; the
   scenario is now a verified test case.
4. **The autogenerated baseline** initially referenced `UTCDateTime` by qualified Python name without
   importing it (`NameError` on upgrade). Fixed with `render_item` in `alembic/env.py` so revisions
   render `sa.DateTime(timezone=True)` and never import application code.
5. **`scripts/dev_state.py`** broke when Redis gained a password (`NOAUTH`). Fixed to authenticate
   with the container's own `REDIS_PASSWORD` expanded inside the container shell, so the secret never
   appears in this process's argv or output.

## 8. Not verified

- Kubernetes manifests were edited but not applied (no cluster in this environment).
- The CI workflow was edited but not executed on GitHub.
- `everysec` AOF still allows ~1 s of acknowledged writes to be lost on an OS/host crash; that is a
  documented trade-off, not a test result.
- No load/soak test was run: multi-worker behaviour is verified with two concurrent claimants and
  two concurrent dispatchers, not with sustained contention.
