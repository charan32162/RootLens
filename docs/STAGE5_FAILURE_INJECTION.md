# Stage 5 — Failure Injection

**Status:** executed against the disposable `rootlens-stage5-load` stack.
**Evidence class:** runtime. Every row below corresponds to `artifacts/stage5/failure-*.json`.
**Not tested:** zone/network partitions, disk-full, clock skew, certificate expiry, Kubernetes pod
eviction (no cluster), and any failure of a real model provider.

## 1. Method

`scripts/stage5_failure.py` runs one scenario at a time:

1. pass the isolation gate (`stage5_guard`), recreate the load stack (2 workers unless stated) and
   wait for `/readyz`;
2. log in and offer 24–30 incidents, then wait until at least two are terminal, so the fault lands on
   a live, loaded system rather than an idle one;
3. apply the fault(s) for a bounded window, probing `/readyz` and one ingest every few seconds with a
   3-second timeout each (a hung dependency cannot stall the probe loop for long);
4. restore the fault and measure time-to-`/readyz`-200;
5. offer six post-recovery incidents and wait for every incident to reach a terminal state;
6. assert: all terminal, none `FAILED`, no duplicate executed remediation action, exactly one outbox
   intent per incident, no duplicate outbox event keys, audit chain intact, Redis queue drained,
   development PostgreSQL digest unchanged;
7. tear the stack down and compare development state.

A scenario that does not recover is written as `failed`/`error` with its observed state; it is never
reported as a pass.

## 2. Scenarios and what each one actually tests

| Scenario | Fault | What it proves (if it passes) |
|---|---|---|
| `pg-pause` | `docker pause postgres-load` for 20–30 s | readiness detects an unresponsive database; ingestion fails fast instead of hanging forever; recovery is immediate once the database answers |
| `redis-pause` | `docker pause redis-load` for 20–30 s | same for the queue/lock store |
| `pg-connections` | terminate every application backend (`pg_terminate_backend`) | connection-pool recovery after a reset, without losing the schema |
| `pg-restart` | `docker restart postgres-load` | **data-directory loss** (tmpfs), not a connection reset — see §5 |
| `worker-kill` | `docker kill` one of two workers mid-processing | the surviving worker or the restarted one takes over; no duplicate remediation; no stranded incident |
| `api-restart` | `docker restart api-load` | clients see a brief outage; after restart the API reuses the same database and queue without losing work |
| `combined` | pause PostgreSQL and Redis together for 12 s | no deadlock, no crash loop; both dependencies recover |

## 3. Results

Seven scenarios were run on 2026-11-30/12-01. **Six passed; `pg-restart` failed and is reported as
failed.** All timings are real seconds; the fault window is longer than the requested hold because it
includes the time to apply and lift the fault.

| Scenario | Fault | Window | Recovery | `/readyz` 503 | Ingest rejected | Completed / pending | Checks | Artifact |
|---|---|---|---|---|---|---|---|---|
| `pg-pause` | pause PostgreSQL | 20.3 s | 0.01 s | 1 | 1 | 30 / 0, all `RECOVERED` | all 8 true | `failure-pg-pause-20261130T055048Z.json` |
| `redis-pause` | pause Redis | 20.3 s | 0.02 s | 1 | 1 | 30 / 0, all `RECOVERED` | all 8 true | `failure-redis-pause-20261130T055319Z.json` |
| `worker-kill` | kill 1 of 2 workers | 0.5 s | 0.01 s | 0 | 0 | 36 / 0, all `RECOVERED` | all 8 true | `failure-worker-kill-20261130T055604Z.json` |
| `combined` | pause PostgreSQL + Redis | 38.3 s | 0.02 s | 3 | 3 | 27 `RECOVERED` / 0 | all 8 true | `failure-combined-20261201T043949Z.json` |
| `api-restart` | restart the API container | 3.2 s | 2.08 s | 3 | 3 | 30 / 0, all `RECOVERED` | all 8 true | `failure-api-restart-20261201T044254Z.json` |
| `pg-connections` | terminate all app backends | 2.4 s | 0.01 s | 0 | 0 | 33 / 0, all `RECOVERED` | all 8 true | `failure-pg-connections-20261201T045441Z.json` |
| `pg-restart` | restart PostgreSQL (tmpfs) | 2.7 s | 180.1 s (timeout) | 3 | 3 | 0 / 24 | **none — `status: error`** | `failure-pg-restart-20261130T175434Z.json` |

`combined` reports 27 terminal incidents for a 26-incident post-fault batch because one incident had
already completed before the fault was applied; `completed` counts only the post-recovery batch.

Two further attempts (`failure-combined-20261130T180426Z.json`,
`failure-pg-connections-20261201T045129Z.json`) were aborted mid-fault when the host disconnected. They
are kept as evidence of the runner's phase-boundary saves, not as results; both scenarios were re-run
cleanly above.

**Reading the zeroes in `pg-connections` and `worker-kill`:** the probe interval is a few seconds and
the connection pool reconnected (or the second worker took over) before the next `/readyz` sample, so
zero 503s is a real observation *at that sampling rate*, not a claim that nothing was interrupted.
The durability checks — every incident terminal, no duplicate action, one outbox intent each, audit
chain intact — are what prove the recovery.

### 3.1 `pg-restart`: why it failed

The API stayed at `503` with `relation "incidents" does not exist` for the full 180 s recovery budget.
PostgreSQL was running; its data directory was empty because the load stack stores it on tmpfs. Nothing
in the running API recreates a schema for a live process, so the failure is total until an operator (or
a restart with `ROOTLENS_CREATE_SCHEMA=1`) rebuilds it. Connection reset without data loss is covered
by `pg-connections`, and it passed.

## 4. What the injections demonstrated

- **Readiness is honest.** Pausing PostgreSQL or Redis drives `/readyz` to `503` (the API reports
  `dependencies unavailable`); it never returns 200 while a dependency is frozen. Ingest during the
  freeze fails with a bounded timeout rather than being accepted and lost.
- **Durability survives dependency outages.** Every scenario that completed ended with all incidents
  `RECOVERED`, one outbox intent per incident, an intact audit chain and an empty queue. Nothing was
  dropped, and nothing was executed twice.
- **Crash takeover works.** Killing one of two workers left no stranded incident, no duplicate
  executed action and no duplicate outbox key: the fenced lease plus visibility timeout did its job.
- **The simulated clock shortens every wait.** With `ROOTLENS_SIM_SPEED=20`, the load profile's lock
  TTL of 15 s and visibility timeout of 10 s are 15 and 10 *simulated* seconds — the harness's
  shortened values are deliberate, and production defaults were not changed.
- **A wiped database is not self-healed.** After the tmpfs-backed PostgreSQL loses its data
  directory, the running API keeps returning `503` with `relation "incidents" does not exist`; only a
  restart (which recreates the schema when `ROOTLENS_CREATE_SCHEMA=1`) restores it. That is correct
  for a real deployment — schema loss is an operator incident — but it must be documented, not
  assumed away.

## 5. Load-stack design note (important when reading `pg-restart`)

PostgreSQL in `docker-compose.loadtest.yml` is on **tmpfs** so that every run starts from an empty
database without touching any volume. A container restart therefore destroys the data directory. The
`pg-restart` scenario consequently measures "the database came back empty", which is a legitimate but
much harsher fault than a connection reset. The connection-reset behaviour is measured separately by
`pg-connections` (`pg_terminate_backend`), which preserves the schema.

## 6. Not covered

- Multi-node failures (only one host), network partitions, DNS failure, clock skew.
- Kubernetes eviction, node drain, HPA behaviour under load.
- A real LLM provider timing out or returning malformed output (the mock provider's fault-injection
  cases cover the workflow's handling, not a real network).
- Long-running soak (the longest run was 8 minutes of offered load).
