# Queue reliability design (Stage 3)

Status: implemented and verified against real PostgreSQL 16.15 and Redis 7.4.12.
Delivery guarantee: **at-least-once, with idempotent processing**. Exactly-once is
explicitly **not** claimed and the architecture cannot provide it (see §7).

## 1. The failure being fixed

Stage 2 dequeued with `LPOP`:

```
API --RPUSH--> Redis list --LPOP--> worker --process--> PostgreSQL
                                  ^
                                  +-- a crash here loses the message permanently
```

`LPOP` removes the entry before any work happens, so every crash, deploy, OOM kill
or container restart between the pop and the final database commit destroyed an
incident. `IncidentProcessor.reconcile()` recovered the *incident* after roughly
120 s, but only because the incident row already existed — the queue itself offered
no acknowledgement, no pending list and no redelivery.

## 2. Chosen architecture

| Piece | Role |
|---|---|
| PostgreSQL `incidents` row | Durable source of truth for incident state, progress and audit |
| Redis Stream `rootlens:q:incidents` + consumer group `rootlens-workers` | Transport with acknowledgement, pending list and redelivery |
| `ReconcileScheduler` (DB sweeper) | Dispatcher of last resort: re-enqueues non-terminal incidents that stopped moving |
| Retry ZSET `rootlens:q:incidents:retry` | Delayed retries (score = due time) |
| Dead-letter list | Permanent failures, with reason and attempt count |

```mermaid
flowchart LR
    API[API / ingestion] -->|1 commit incident| PG[(PostgreSQL)]
    API -->|2 XADD item=incident_id| S[[Redis Stream]]
    S -->|3 XREADGROUP >| W[Worker]
    W -->|4 XACK only after work| S
    W -->|5 transient: leave pending| S
    W -->|6 retry| Z[[retry ZSET]]
    Z -->|promote_due| S
    W -->|7 exhausted| DLQ[(dead-letter list)]
    PG -->|8 stale scan| R[ReconcileScheduler]
    R -->|9 XADD| S
```

Why this and not the alternatives in §3: the stream supplies the acknowledgement and
pending list the design needs without new infrastructure, and the incident row already
carries everything required to resume (state, step counter, plans, tool-call records).
No outbox table, no schema migration, no second datastore.

## 3. Alternatives evaluated

| Option | Guarantee | Crash recovery | Cost in this project |
|---|---|---|---|
| **A. Redis Streams + consumer group** (chosen) | at-least-once | `XAUTOCLAIM` after visibility timeout | New adapter behind an existing port; no schema change |
| B. Reliable list (RPOPLPUSH to processing list) | at-least-once | manual requeue scan of the processing list | Simpler than A but no visibility timeout, no per-message attempt counter; hand-rolled recovery |
| C. PostgreSQL transactional outbox | at-least-once, atomic with the business commit | dispatcher marks rows sent | Closes the producer window A leaves open, but needs a new table and migration machinery; `alembic/versions` is empty and the schema is built with `create_all`, so "no migrations" was a hard constraint |
| D. External broker (Kafka/SQS) | at-least-once | broker native | New service to operate for a single-node demo-sized system |

A was chosen because it closes the loss window at the point where it actually
occurred (consumer side) with the least new machinery, and because the sweeper
already covers the producer side.

## 4. Lifecycle

1. **Produce.** `IngestionService` commits the incident, then `ReliableQueue.enqueue`
   (`XADD` `{"item": incident_id, "attempts": 0}`). If the `XADD` fails after the
   commit, the incident exists but is not queued — the sweeper re-enqueues it.
2. **Claim.** Worker calls `claim` → `XREADGROUP ... >` for up to 100 entries. Entries
   leave the "new" area and enter the group's pending list (PEL) with the consumer
   name; only then is processing attempted.
3. **Process.** `process_incident` takes the per-incident lock and runs the workflow.
4. **Acknowledge.** `XACK` happens only when the run finished **or** a permanent
   failure was recorded (retry scheduled or dead-lettered). A transient
   PostgreSQL/Redis error leaves the entry pending (`delivery_deferred`). A held
   incident lock also leaves it pending (`delivery_deferred_locked`) — the rule whose
   absence a Stage 3 failure-injection run exposed: acknowledging a skipped delivery
   consumes the message without doing the work.
5. **Recover.** Each worker cycle calls `recover_pending`: `promote_due` (ZSET →
   stream) then `XAUTOCLAIM` with `min_idle_time = visibility timeout` (60 s).
   Recovered deliveries are processed with `takeover=True`, which clears a lock left
   behind by the presumed-dead owner (`break_lock`), so a crash does not stall the
   incident for the full 600 s lock TTL.
6. **Retry.** A non-permanent failure schedules one entry in the retry ZSET with
   exponential backoff and ±20 % jitter (5 s, 10 s, 20 s, 40 s, capped at 60 s), then
   acks the original delivery. `attempts` is carried in the stream field so a
   redelivery knows its count.
7. **Dead-letter.** On exhaustion (`max_retries`, default 3) the incident goes to the
   dead-letter list, an `incident_dead_lettered` audit record is written, and the
   incident transitions to `FAILED` (unless already terminal). A missing row is
   tolerated — a message must never crash the cycle because its incident was rolled back.

## 5. Modes and rollback

`ROOTLENS_QUEUE_MODE` selects the adapter behind the `ReliableQueue` port:

| Value | Adapter | Semantics |
|---|---|---|
| `streams` (default) | `RedisStreamQueue` | at-least-once: pending list, `XACK`, `XAUTOCLAIM`, delayed retries |
| `list` | `ReliableListQueue` | pre-Stage-3 `RPUSH`/`LPOP` behaviour, kept for a one-setting rollback; at-most-once |

Rollback is configuration-only: set `ROOTLENS_QUEUE_MODE=list` and restart the worker.
No data migration is required in either direction, and no schema changed in Stage 3.

## 6. Configuration

| Setting | Default | Meaning |
|---|---|---|
| `queue.mode` | `streams` | adapter selection |
| `queue.group` | `rootlens-workers` | consumer group |
| `queue.visibility_timeout_s` | 60 | idle time before a pending entry may be re-claimed |
| `queue.retry_base_s` / `retry_max_s` | 5 / 60 | backoff bounds |
| `queue.reconcile_stale_s` | 120 | sweeper staleness threshold |
| `limits.max_retries` | 3 | attempts before dead-lettering |
| `processor.LOCK_TTL_S` | 600 | safety expiry of the per-incident lock |

## 7. Known limits

- **At-least-once, not exactly-once.** A delivery can run twice (redelivery, lock
  takeover, sweeper). Safety comes from idempotent processing, not from the transport.
- **Producer window.** Commit→`XADD` is not atomic. A crash in that window delays the
  incident until the sweeper sees it stale (≤ `reconcile_stale_s` + scan interval).
- **Single worker process.** `process_all` handles deliveries sequentially; one slow
  LLM call blocks the batch (head-of-line blocking). Multiple workers are supported by
  the consumer group and the incident lock, but were not load-tested.
- **Legacy `list` mode** still loses messages on a crash — it exists for rollback only.
- **Stream growth.** Entries are acked, not trimmed; no `MAXLEN`/`XTRIM` policy is
  configured, so the stream grows until Redis memory pressure appears.
- **Windows only.** All verification was done on Windows 11 + Docker Desktop.
