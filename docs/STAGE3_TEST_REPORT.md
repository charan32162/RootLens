# Stage 3 test report

All results below were produced on the machine of record (Windows 11, Docker Desktop
29.9.2, Compose 5.6.1) and are reproducible with the commands shown. No result is
inferred or estimated.

## 1. Summary

| Suite | Command | Result |
|---|---|---|
| Unit / agent / simulation / contract / adapters | `.venv\Scripts\python.exe -m pytest -q` | **280 passed, 4 skipped, 18 subtests passed** in 15.30 s |
| Static checks | `.venv\Scripts\python.exe scripts\lint.py` | **OK** — 101 files, 64 modules, no cycles or layering violations |
| Integration (real PostgreSQL + Redis + API + worker) | `scripts\run_integration_tests.cmd` | **49 passed, 0 failed** in 109.32 s, wrapper exit code 0 |
| Development data | same wrapper | **unchanged** — digest `8c8692b8f2aa39355c08bf1819a638a86dd54672c641996d081359f134dc642e` |
| Failure injection | `artifacts\stage3\failure_injection.py` | **PASS** — recovered after SIGKILL, no duplicate action, duplicate event collapsed |

The 4 skips are the optional-adapter tests (no `lancedb`, no OpenTelemetry exporter,
no LangGraph install); they are reported as skips, never as passes.

## 2. Integration profile (49 tests)

| File | Tests | What it covers |
|---|---|---|
| `test_00_preflight.py` | 5 | host/port isolation guard, service identity, credentials |
| `test_10_postgres.py` | 3 | real schema, JSONB, FKs, optimistic concurrency, backend termination recovery |
| `test_20_redis.py` | 3 | KV/lock contracts, FIFO queue, legacy LPOP loss window (documented) |
| `test_30_worker.py` | 3 | real worker tick, retry/dead-letter, transient outage survival |
| `test_40_full_stack.py` | 1 | API → stream → worker → PostgreSQL → audit, delivery acknowledged |
| `test_50_streams.py` | 8 | pending-until-ack, duplicate delivery, dead-consumer recovery, retry delay/attempts, single scheduled retry, **group self-heal after key loss**, at-least-once redelivery |
| `test_60_duplicates.py` | 3 | duplicate event after Redis key loss, live API duplicate, approval consumed exactly once on PostgreSQL |
| `test_70_api_startup.py` | 1 | PostgreSQL down at boot: no crash loop, `/healthz` 200, `/readyz` 503, retry logged, automatic recovery |
| `test_80_redis_restart.py` | 1 | stream + pending entries survive `docker restart redis` (AOF + named volume) |
| `test_90_interruptions.py` | 2 | PostgreSQL and Redis outage/recovery under a running stack |
| `test_optional_integrations.py` | 19 | optional adapter contracts (skipped when the dependency is absent) |

## 3. Run history (why the final run is the one that counts)

| Log | Result | Notes |
|---|---|---|
| `artifacts/integration/run-stage3-2.log` | 44 passed, 4 failed | exposed the four issues in §4/§5 |
| `artifacts/integration/run-stage3-3.log` | 48 passed, 1 failed | test_70 log assertion failed because the helper read stdout only |
| `artifacts/integration/run-stage3-4.log` | 49 passed | after the log-capture fix |
| `artifacts/integration/run-stage3-5.log` | truncated at 22 % | machine disconnected mid-run; discarded, not counted |
| `artifacts/integration/run-stage3-6.log` | **49 passed** | final run, after the acknowledgement fix in §4 |

## 4. Defects found by this stage (and fixed)

| # | Defect | Evidence | Fix |
|---|---|---|---|
| 1 | A delivery whose incident lock was held by a **killed** worker was acknowledged without doing any work — the recovered incident stayed in `VERIFYING` forever | failure injection: `pending=0`, state `VERIFYING`, version unchanged, no log line | `process_delivery` acks only when work happened (`delivery_deferred_locked`); recovered deliveries take over the stale lock (`break_lock`, 600 s TTL no longer stalls recovery); 3 unit/integration tests added |
| 2 | After Redis lost the stream key, the cached consumer group made every call raise `NOGROUP` and the worker died | reasoning + new test | `RedisStreamQueue._call` recreates the group once on `NOGROUP`/`no such key` |
| 3 | Dead-lettering crashed the worker cycle when the incident row did not exist (rolled-back creation) | worker traceback `NotFoundError: incident not found` in `_dead_letter` | tolerate `NotFoundError`: keep the dead letter, skip the state transition |
| 4 | Integration Redis kept its AOF on `tmpfs`, so a container restart discarded it | `test_80` saw 0 of 2 items | named volume `redis-test-data` + session flush of DB 0/15 |
| 5 | The integration `docker()` helper returned stdout only, hiding structured logs (stderr) | `test_70` assertion output | helper returns both streams |
| 6 | Two tests raced the system rather than a real defect: `pending == 1` while the run was still executing, and the API restarted before PostgreSQL had finished stopping | run 2/3 failures | bounded wait for the ack; explicit "port refuses connections" wait; restore-then-readiness in `finally` |

## 5. Failure-injection evidence (real, disposable stack)

Source: `artifacts/stage3/failure_injection_evidence.txt` (final PASS run).

```
[1] incident created: beba4d12-… (HTTP 201)
[1] worker processing; state=VERIFYING version=6 steps=6 pending=1
[2] worker SIGKILLed
[2] after kill: worker=exited state=VERIFYING pending=1 consumers=['080b5e4bb4cc:1:e8e12ed8']
[3] worker running restart=0; waiting for XAUTOCLAIM recovery past the 60s visibility timeout
[3] recovered after ~63.2s: pending=0 retry_zset=0 state=RECOVERED version=7 steps=7
[3] tool_calls: 9 analysis tools ×1, verify_service_health ×3
[3] audit: agent_run_finished=1, agent_run_started=2, incident_created=1, llm_call=3,
           state_transition=7, tool_call=12
[4] same event_id delivered 3x -> HTTP [202, 202, 202]; incidents created=1
[5] verdict: PASS (acked=True, terminal=True, single_incident=True)
```

Interpretation:

- the crash happened mid-run; the message stayed in the pending list (not lost);
- after the 60 s visibility timeout the message was re-claimed and the incident completed;
- every analysis tool ran exactly once across both runs (no duplicate side effect);
- `agent_run_started=2` with `agent_run_finished=1` is the honest record of a run that died;
- three identical events produced one incident.

## 6. Other failure scenarios and where they are proven

| Scenario | Proven by | Result |
|---|---|---|
| Worker terminates after claiming | `test_50_streams.py::test_incident_survives_a_worker_that_dies_after_claiming`, failure injection | recovered, completed |
| Worker restart with pending work | `test_50::test_message_claimed_by_a_dead_worker_is_recovered` | recovered |
| Duplicate delivery | `test_50::test_duplicate_delivery_does_not_run_the_incident_twice` | one run, one action |
| Retry exhaustion → dead letter | `test_30_worker.py`, `test_reliable_queue.py` | DLQ entry + `FAILED` + audit |
| Redis restart with queued messages | `test_80_redis_restart.py` | entries survive |
| Redis key loss mid-run | `test_50::test_queue_recreates_its_group_when_redis_loses_the_stream` | worker heals |
| PostgreSQL down at API boot | `test_70_api_startup.py` | no crash loop, ready after recovery |
| PostgreSQL / Redis outage under load | `test_90_interruptions.py` | stack recovers, no data loss |
| Approval replay | `test_60::test_approval_is_consumed_exactly_once_on_postgresql` | second consume refused |

## 7. Not covered / limitations of this evidence

- No multi-worker (two live worker processes) load test; the consumer group and lock
  support it, but contention was only exercised through the crash path.
- No test of a *lost* PostgreSQL volume (data directory wiped) beyond what `test_70`
  does implicitly: schema recreation needs an API restart, documented in
  `docs/API_STARTUP_RESILIENCE.md` §5.
- The simulated clock (`ROOTLENS_SIM_SPEED`) is used in the integration stack; timings
  are scaled, and absolute timestamps in the test database are simulated dates. Relative
  behaviour (visibility timeout, backoff, TTL) is what the tests assert.
- Everything ran on Windows with Docker Desktop; no Linux host, no CI runner.
- `ruff` and `mypy` were not run as gates in Stage 3 (unchanged from Stage 2).
