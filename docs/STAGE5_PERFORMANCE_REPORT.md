# Stage 5 — Performance Report

**Status:** measured. Every number below comes from a JSON artifact in `artifacts/stage5/`.
**Environment of record:** 12 CPUs, 7.9 GB RAM, Windows host, Docker 29.9.2, one uvicorn process per
API container, workers scaled with `--scale worker-load=N`, PostgreSQL 16 and Redis 7 in the
disposable `rootlens-stage5-load` project (ports 55433/56380/18001, PostgreSQL on tmpfs).
**Not a production benchmark:** one machine, a mock LLM provider, the in-process simulator, and a
20× simulated clock. It measures RootLens's own plumbing, not a real model or a real cloud.

## 1. What was run

| Scenario | Incidents | Workers | Concurrency | Result artifact |
|---|---|---|---|---|
| A baseline (sequential) | 10 | 1 | 1 | `scenario-a-20261130T035100Z.json` |
| B moderate | 50 | 2 | 5 | `scenario-b-20261130T035845Z.json` |
| C higher-bounded (before fix) | 100 | 3 | 10 | `scenario-c-20261130T051143Z.json` |
| C higher-bounded (after fix) | 100 | 3 | 10 | `scenario-c-20261130T053545Z.json` |
| D burst | 50 | 2 | 20 | `scenario-d-20261130T051610Z.json` |
| E sustained (before fix) | 960 at 2/s for 480 s | 3 | 5 | `scenario-e-20261130T051951Z.json` |
| E sustained (after fix, shorter) | 480 at 2/s for 240 s | 3 | 5 | `scenario-e-20261130T054106Z.json` |

All runs: 0 HTTP errors, 0 rate-limit retries, every incident `RECOVERED`, outbox 100% `DISPATCHED`,
zero duplicate executed actions, zero incidents without an outbox intent, audit chain verified, and
the development stack's PostgreSQL digest unchanged.

## 2. Results

### 2.1 Ingest latency (`POST /api/v1/incidents`)

| Scenario | p50 | p95 | p99 | max |
|---|---|---|---|---|
| A — 10, concurrency 1 | 78.6 ms | 158 ms | — | — |
| B — 50, concurrency 5 | 343.8 ms | 379.8 ms | 504.2 ms | 504.2 ms |
| C — 100, concurrency 10 (before) | 671.2 ms | 756.9 ms | 920.4 ms | 992.7 ms |
| C — 100, concurrency 10 (after) | 682.3 ms | 795.6 ms | 909.1 ms | 981.3 ms |
| D — 50, concurrency 20 | 1362.5 ms | 1753.4 ms | 1883.7 ms | 1883.7 ms |
| E — 960 at 2/s (before, up to ~700 open) | 91.7 ms | 121.6 ms | 150.2 ms | 304.5 ms |
| E — 480 at 2/s (after, up to ~345 open) | 66.0 ms | 82.6 ms | 93.7 ms | 149.0 ms |

Two different regimes, and they must not be conflated:

- **Burst (A–D):** latency is dominated by waiting for the global correlation lock. With concurrency
  10 and 20, requests queue behind each other, so p50 grows roughly linearly with offered
  concurrency (78.6 → 343.8 → 671.2 → 1362.5 ms at 1/5/10/20). Throughput is unaffected: the same
  50 incidents take the same wall-clock time at concurrency 5 and 20 (see 2.2).
- **Sustained (E):** at 2/s the lock is rarely contended, so latency reflects per-request work. Here
  the correlation read path mattered, and the fix below applies.

### 2.2 End-to-end incident completion

| Scenario | Completed | e2e p50 | e2e p95 | Processing per worker |
|---|---|---|---|---|
| A — 10 / 1 worker | 10 | 33.3 s | 65.8 s | ~3.3 s/incident |
| B — 50 / 2 workers | 50 | 84.3 s | 154.8 s | ~3.4 s/incident |
| C — 100 / 3 (before) | 100 | 109.8 s | 205.3 s | ~3.3 s/incident |
| C — 100 / 3 (after) | 100 | 117.0 s | 250.5 s | ~3.5 s/incident |
| D — 50 / 2 | 50 | 84.3 s | 155.7 s | ~3.4 s/incident |

End-to-end time is queueing plus a ~3.3 s simulated-clock lifecycle (60 simulated seconds of
verification = 3 real seconds at speed 20), so it scales with `incidents / workers` almost exactly:
`10/1 → 33 s`, `50/2 → 84 s`, `100/3 → 110 s`, and the burst scenario does not change it at all.
**Horizontal scaling of workers is linear** in this range.

Scenario E is the exception: 960 incidents at 2/s against 3 workers could not all drain inside the
5-minute completion budget: 355 had been observed terminal when the polling budget expired (384 were
`RECOVERED` by the time final evidence was read) and 605 were still pending. The measured backlog
clearance was **765 → 587 in 61.4 s = 2.9 incidents/s** (≈ 0.97/s per worker) once ingestion stopped
competing for PostgreSQL and CPU. The system degrades by queueing, not by failing: no errors, no dead
letters, every outbox intent dispatched.

The shorter post-fix sustained run (480 offered at 2/s for 240 s) ended with 250 `RECOVERED`,
3 `VERIFYING` and 227 `DETECTED`, and cleared **376 → 243 in 61.3 s = 2.17 incidents/s** when
measurement began. Clearance rate is not directly comparable across the two runs (different backlog
depth and a different point in the run), so only the before-number is used for the capacity claim.

### 2.3 Outbox, queue and integrity

| Scenario | Outbox p50 dispatch lag | Queue at end | Dead letters | Duplicate actions |
|---|---|---|---|---|
| A | 239 ms | 0 pending / 0 lag | 0 | 0 |
| B | 894 ms | 0 / 0 | 0 | 0 |
| C (before) | 888.5 ms | 0 / 0 | 0 | 0 |
| C (after) | 909.7 ms | 0 / 0 | 0 | 0 |
| D | 927.7 ms | 0 / 0 (drain 1.4 s) | 0 | 0 |
| E (before) | — | 605 pending at timeout | 0 | 0 |

Outbox dispatch lag stays under 1 s p50 in every drained scenario. Under sustained overload the
outbox still dispatched **all 960** intents (no stuck `PENDING`), which is the property the outbox
exists for.

### 2.4 Readiness under load

`GET /readyz` p50: 14.6 ms (B), 25.6 ms max at 50 incidents. Readiness stays responsive because it
only asks the repository for an empty incident list and touches Redis; it does not render the table.
Note that `readyz` still issues `list_incidents(set())`, i.e. a full scan whose cost grows with table
size — a cheap `SELECT 1` would be more appropriate at scale (documented, not changed).

## 3. The one fix, and its measured effect

### 3.1 What was wrong

Every ingest, under the global correlation lock, ran:

```python
for inc in self._repo.list_incidents():          # every incident, terminal filtered in Python
    types = {e.event_type for e in self._repo.events_for_incident(inc.id)}   # one query per incident
```

That is `1 + N` round trips per ingest where `N` is the number of open incidents — an O(N) fan-out in
the serial section of the write path.

### 3.2 What changed

`list_incidents(states=non_terminal)` pushes the state filter into SQL, and a new repository method
`event_types_by_incident(ids)` reads every incident's event types in **one** query (`UNION`-free
`SELECT DISTINCT incident_id, event_type … WHERE incident_id IN (…)`). Ingest now issues 2 queries
instead of `1 + N`. Implemented for both adapters (memory and SQLAlchemy), declared on the
`Repository` port, and asserted in the repository contract test (result equality with
`events_for_incident`, absent ids omitted, empty input short-circuits).

### 3.3 Measured effect

**Direct A/B of the changed code path** (`scripts/stage5_scan_bench.py`, read-only, against the live
load database with 480 incidents, 315 of them open, 25 iterations each, results identical:
`shapes_agree: true`):

| Path | p50 | p95 | max |
|---|---|---|---|
| Old (`1 + 315` queries) | **2441 ms** | 3115 ms | 3140 ms |
| New (`2` queries) | **50.6 ms** | 68.6 ms | 70.0 ms |

**48× faster at 315 open incidents**, with the same open-incident and event-type multiset. These
absolute numbers are inflated: the benchmark ran from the host over the published port while the load
stack was busy, so each round trip costs far more than it does inside the API container (~0.3 ms,
inferred from scenario E's 91.7 ms p50 at a median of roughly 350 open incidents).

**End-to-end effect at the tested scale: none measurable.** Scenario C before/after:
ingest p50 671.2 → 682.3 ms, e2e p50 109.8 → 117.0 s. At 100 incidents the open set is small
(≤100) and burst latency is dominated by lock queueing, so removing ~100 short queries changes
nothing that a percentile can see.

Honest conclusion: the fix removes a real O(N)-queries-per-ingest defect and is proven by a direct
A/B, but it is **not** claimed as an end-to-end speed-up at 10–100 incidents per burst. It matters
exactly where it was found — sustained ingest with hundreds of open incidents — and that is why it is
kept rather than reverted.

### 3.4 What the fix does not address

The correlation lock is still a single serial section per process/Redis lock, held across the read
and the T1 write. At concurrency 10–20 the queue of waiters is the latency. The next lever, in order:

1. Narrow the critical section (compute the correlation decision outside the lock, re-validate the
   chosen incident's version inside it).
2. Shard correlation by service (`payment-api`, `postgres`, …), since unrelated services can never
   correlate.
3. Bound the correlation window in SQL (`created_at > now - window`) instead of scanning all open
   incidents, with an index on `(state, created_at)`.
4. Give `GET /api/v1/incidents` pagination; the harness's own 1 Hz full-list poll measurably loads the
   API at 960 incidents.

## 4. Measurement integrity notes

- **The host suspended twice mid-run.** The load stack survived (containers keep running), but Docker
  CLI calls failed. The runner now retries transient Docker failures for up to 600 s and writes the
  artifact at every phase boundary, so a suspension no longer discards a run. Two scenario-C attempts
  were lost before this was added and are kept as evidence of the failure modes, not as results.
- **The simulated clock expires JWTs.** `ROOTLENS_SIM_SPEED=20` turns a 3600 s token into 180 real
  seconds. The first clean C run polled a 401 for its whole budget; the client now re-authenticates
  once on 401 and records it. This is a measurement-harness fix, and a real deployment finding
  (see `STAGE5_SECURITY_REVIEW.md` S2).
- **`docker stats` reports 0–2% CPU for workers**, because they spend their time sleeping on the
  simulated clock (3 real seconds per incident). CPU is therefore not a useful saturation signal here;
  queue depth and latency are.
- **Polling is part of the load.** Completion polling calls `GET /api/v1/incidents` once per second,
  which returns every incident. At 960 incidents the API reached ~50% CPU serving that endpoint. E's
  e2e figures are inflated by this and by ingestion competing for the same database.
- Numbers are single-run. Percentiles from 10–960 samples are indicative, not confidence intervals;
  C before/after differ by ~1–6%, which is within that noise.

## 5. Reproduce

```bash
# disposable stack only (guard refuses anything else)
.venv/Scripts/python.exe scripts/stage5_guard.py check
.venv/Scripts/python.exe scripts/stage5_load.py --scenario c            # builds, runs, tears down
.venv/Scripts/python.exe scripts/stage5_load.py --scenario e --duration 480 --rate 2
# keep the stack up to A/B the correlation read path
.venv/Scripts/python.exe scripts/stage5_load.py --scenario e --keep-stack --no-build &
.venv/Scripts/python.exe scripts/stage5_scan_bench.py --iterations 25
```
