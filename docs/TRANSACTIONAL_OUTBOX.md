# Transactional outbox (Stage 4)

Status: implemented and tested. Unit: `tests/unit/test_outbox.py`. Integration:
`tests/integration/test_95_stage4.py` (T1 rollback, claim exclusivity) against real PostgreSQL.
Schema: revision `0002_transactional_outbox` (see [ALEMBIC_MIGRATIONS.md](ALEMBIC_MIGRATIONS.md)).

## 1. The failure being fixed

Stage 3 persisted an incident and then published its id to Redis, in that order, as two separate
steps:

```python
self._repo.create_incident(incident)      # committed here ...
self._work.enqueue("incidents", incident.id)   # ... and if the process dies here, nobody queues it
```

The commit is durable and the publish is not part of it, so the interval between them is a real
loss window: a crash, a `kill -9`, a Redis outage or a failed `XADD` leaves an incident that no
worker will ever pick up. Stage 3 reduced the damage with the PostgreSQL reconciler (an open
incident idle for `ROOTLENS_QUEUE_RECONCILE_STALE_S` is re-queued), but a repair loop is not the
same guarantee: it acts only after the staleness window, and it depends on the sweeper running.

The same hole existed on the duplicate path: a duplicate event is answered from PostgreSQL even
when its Redis dedupe key is gone, but that answer originally re-queued nothing.

## 2. The guarantee

> If an incident is committed, an intent to queue it is committed in the same transaction.
> Publishing after the commit is at-least-once: an intent is retried until it is published or
> explicitly dead-lettered.

The outbox row is the intent, not the delivery. It records "this incident must reach the queue";
the queue itself remains the transport and PostgreSQL remains the source of truth.

## 3. Schema

`outbox_events` (revision `0002_transactional_outbox`, model `OutboxRow`):

| Column | Type | Purpose |
|---|---|---|
| `seq` | `BIGINT` identity, PK | dispatch order, and the row identity used by claims |
| `id` | `VARCHAR(64)` unique | public id of the intent (`obx-…`) |
| `event_key` | `VARCHAR(200)` **unique** | idempotency key: `incident:<incident_id>:queued` |
| `topic` | `VARCHAR(64)` | destination queue (`incidents`) |
| `payload` | `JSONB` | `{"incident_id": "..."}` |
| `status` | `VARCHAR(16)` | `PENDING` / `DISPATCHED` / `FAILED` (`CHECK`) |
| `attempts` | `INT` | failed publishes so far (`CHECK attempts >= 0`) |
| `available_at` | `TIMESTAMPTZ` | earliest next attempt (backoff) |
| `created_at` / `dispatched_at` | `TIMESTAMPTZ` | audit trail |
| `claimed_by` / `claimed_until` | `VARCHAR(128)` / `TIMESTAMPTZ` | the fenced lease of the dispatcher |
| `last_error` | `TEXT` | why the last attempt failed |

Indexes: `ix_outbox_claim (status, available_at, seq)` for the claim scan and
`ix_outbox_created (created_at)` for retention pruning.

## 4. Transaction boundary (T1)

For a newly detected incident, one commit contains:

1. the `incidents` row,
2. the `incident_events` link (plus context-event links),
3. the `incident_timeline` entries,
4. the `outbox_events` intent.

`IngestionService._create` opens `UnitOfWork.transaction()` around all four; the outbox insert is
the last statement inside it. `_merge` uses the same mechanism for the link, the incident update
and the timeline entry (an incident that already exists has already been queued). A failure
anywhere inside the block rolls all of it back — integration test
`test_failed_link_rolls_back_the_incident_and_its_outbox_intent` asserts zero incidents, zero
outbox rows and zero queued items afterwards.

The audit record is deliberately **outside** T1. It is a separate append-only hash chain with its
own commit semantics; a failure to audit must not roll back a persisted incident, and a rolled-back
transaction must not leave an audit row claiming the incident exists.

`ROOTLENS_QUEUE_OUTBOX_ENABLED=0` restores the Stage 3 shape (`create_all`-style repository
transactions plus an enqueue after the commit) through `_NoUnitOfWork`, for rollback only.

## 5. Dispatch protocol

`OutboxDispatcher.dispatch()`:

```
claim   UPDATE outbox_events SET claimed_by=<owner>, claimed_until=now+lease
        WHERE seq IN (SELECT seq FROM outbox_events
                      WHERE status='PENDING' AND available_at<=now
                        AND (claimed_until IS NULL OR claimed_until<=now)
                      ORDER BY seq FOR UPDATE SKIP LOCKED LIMIT n)
        RETURNING ...
publish XADD incidents <incident_id>
mark    UPDATE ... SET status='DISPATCHED' WHERE seq=? AND claimed_by=<owner> AND status='PENDING'
```

- **Claim** is one statement over a `FOR UPDATE SKIP LOCKED` CTE, so two dispatchers (two workers,
  or two threads) never receive the same row, and a slow claim never blocks a fast one.
- **Publish** is the existing reliable Redis Streams `enqueue`; no `MAXLEN` (see
  [QUEUE_RETENTION.md](QUEUE_RETENTION.md)).
- **Mark** is fenced by `claimed_by`: a worker whose lease expired and whose row was taken over
  cannot mark it `DISPATCHED`. The publish it already performed may then be a duplicate, which the
  processor tolerates (processing is idempotent and the delivery stays pending until acknowledged).

Failure handling (`_on_failure`):

| Attempt | Effect |
|---|---|
| `< ROOTLENS_QUEUE_OUTBOX_MAX_ATTEMPTS` (10) | `attempts+1`, `available_at = now + backoff`, row stays `PENDING` |
| `>= max` | `status='FAILED'`, `last_error` kept, `outbox_event_failed` audited and counted |

Backoff is `2s, 4s, 8s … capped at 60s` with ±20% jitter (`outbox_retry_base_s`,
`outbox_retry_max_s`).

After a successful ingest commit the request path also calls `dispatch_event(key)` for that one
row. It never raises: the request has already committed, and a publish failure must not turn a
successful ingest into an HTTP 500. The committed row is the retry contract.

## 6. Idempotency and duplicates

- `add_outbox_event` uses `INSERT … ON CONFLICT (event_key) DO NOTHING` on PostgreSQL and SQLite,
  so a retried ingest cannot abort the surrounding transaction.
- A duplicate event whose incident exists calls `_requeue`: it reopens a `FAILED` row
  (`reopen_outbox_event`) and then re-inserts the same `event_key`, which repairs a lost publish
  without ever creating a second intent.
- `prune` deletes only `DISPATCHED` rows older than `ROOTLENS_QUEUE_OUTBOX_RETENTION_S` (7 days) in
  bounded batches; `PENDING` and `FAILED` rows are never removed automatically, because they are
  the evidence of unfinished work.

## 7. Operations

| Setting | Default | Meaning |
|---|---|---|
| `ROOTLENS_QUEUE_OUTBOX_ENABLED` | `1` | `0` = Stage 3 path (no intent, direct enqueue) |
| `ROOTLENS_QUEUE_OUTBOX_BATCH` | `50` | rows per dispatch tick |
| `ROOTLENS_QUEUE_OUTBOX_LEASE_S` | `30` | claim lease |
| `ROOTLENS_QUEUE_OUTBOX_MAX_ATTEMPTS` | `10` | dead-letter threshold |
| `ROOTLENS_QUEUE_OUTBOX_RETENTION_S` | `604800` | how long `DISPATCHED` rows are kept |
| `ROOTLENS_QUEUE_OUTBOX_PRUNE_INTERVAL_S` | `3600` | prune cadence in the worker |

The worker dispatches on every tick and prunes on its own schedule. Gauges
`outbox_events{status=…}` and counters `outbox_dispatched_total`, `outbox_dispatch_failed_total`,
`outbox_dead_lettered_total` expose the backlog; `outbox.stats()` returns the same counts.

A `PENDING` backlog that does not drain means Redis is unreachable or the publish keeps failing —
check `last_error`, then the queue. A `FAILED` row needs an operator: fix the cause and re-send the
event (which reopens it), or leave it as the record of a lost intent.

## 8. What this does and does not prove

Proved by tests: the intent commits or rolls back with the incident; a claimed row is handed to
exactly one dispatcher at a time; a live claim is not stealable; the intent is published and marked
`DISPATCHED` on the happy path; a dead-lettered row is visible and audited.

Not proved, by design: exactly-once delivery. Publishing at least once means a crash between
`XADD` and the `DISPATCHED` mark re-publishes. That is safe because processing an incident twice is
a no-op (`test_duplicate_delivery_does_not_run_the_incident_twice`), and it is cheaper than a
distributed transaction between PostgreSQL and Redis.
