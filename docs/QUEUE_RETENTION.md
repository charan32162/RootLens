# Queue retention (Stage 4)

Status: implemented and tested. Unit: `tests/unit/test_reliable_queue.py`. Integration:
`tests/integration/test_95_stage4.py` (a pending entry survives a trim; an unprovable boundary
trims nothing) against real Redis 7.

## 1. The bug in the old cap

The producer wrote every message with a length cap:

```python
xadd(stream, {"item": item, "attempts": 0}, maxlen=10_000, approximate=True)
```

Two problems:

1. **It trims by age of the entry, not by delivery state.** `XTRIM`/`MAXLEN` removes the oldest
   *entries* whether or not a consumer still has them pending. A worker that claimed an entry and
   is still working on it can have that entry deleted underneath it: `XAUTOCLAIM` then finds
   nothing, `XACK` is a no-op, and the incident is silently dropped from the transport. The PEL
   keeps a dangling id; the data is gone.
2. **`approximate=True`** lets Redis trim at node boundaries (macro nodes), so even "keep 10 000"
   could delete thousands more than intended — including, again, unacknowledged work.

Trimming is safe only when it can prove an entry has been settled. That proof is what `trim()`
computes.

## 2. What "settled" means

An entry is settled when it is older than every message that might still be delivered or retried:

```
boundary = min(
    oldest pending id,              # nothing at or after a pending id may be trimmed
    last-delivered-id,              # when nothing is pending, nothing after this is undelivered
    id of the keep_min-th newest,   # never drop below keep_min entries
    id at (now - max_age_s),        # never keep anything older than the window
)
```

`XTRIM <stream> MINID <boundary>` then removes exactly the entries with id `< boundary`, with
`approximate=False`. A pending entry has an id `>= boundary` by construction, so it survives.

If any input is unknown the function returns `0` and trims nothing. The cases that refuse:

| Situation | Why it is unprovable |
|---|---|
| no consumer group yet | nobody has delivered anything, so "settled" has no meaning |
| `pending > 0` but `XPENDING` returns no minimum id | the boundary cannot be computed |
| nothing delivered and no pending (`last-delivered-id = 0-0`) | every entry is still undelivered |
| stream shorter than `keep_min` | the floor keeps everything |

## 3. Where it runs

`ROOTLENS_QUEUE_MODE=streams` only. `ReliableListQueue.trim()` returns `0`: the legacy list has no
pending list, so settledness can never be proven.

The worker runs a retention pass on its own scheduler (`ROOTLENS_QUEUE_TRIM_INTERVAL_S`, default
300 s), separately from the delivery tick, so a long incident does not delay trimming and a trim
does not delay delivery:

```python
trimmer = ReconcileScheduler(core.settings.queue.trim_interval_s)
...
if trimmer is None or trimmer.due():
    done += _retry_transient(lambda: _apply_retention(core), ...)
```

| Setting | Default | Meaning |
|---|---|---|
| `ROOTLENS_QUEUE_TRIM_ENABLED` | `1` | `0` disables trimming entirely (the stream then grows) |
| `ROOTLENS_QUEUE_TRIM_KEEP_MIN` | `1000` | newest entries always kept |
| `ROOTLENS_QUEUE_TRIM_MAX_AGE_S` | `86400` | retention window |
| `ROOTLENS_QUEUE_TRIM_INTERVAL_S` | `300` | trim cadence |

`ROOTLENS_QUEUE_STREAM_MAXLEN` is kept only for configuration compatibility. It is **not applied**
to writes any more; no code path passes `maxlen` to `XADD`.

## 4. What this costs, and what it bounds

The stream is not memory-bounded by a fixed number any more; it is bounded by
`max(keep_min, entries produced in trim_interval_s + retention window)`. In practice that is far
larger than the old 10 000 cap, which is the price of not deleting unacknowledged work. Disk use is
the stream plus the AOF, and AOF rewrite keeps the file proportional to live data.

A pathological case: a delivery that is never acknowledged and never recovered pins the boundary at
its id, so nothing older is trimmed. That is the safe failure mode — the queue grows instead of
losing the message. Detect it with `XLEN` versus `pending` in `XINFO GROUPS`; the fix is to get the
delivery acknowledged (recover it, or let the visibility timeout hand it to a live consumer).

## 5. Tests

| Test | Proves |
|---|---|
| `tests/unit/test_reliable_queue.py` | numeric id comparison (`10-0` > `9-0`), boundary arithmetic, refusal cases, no `maxlen` on writes |
| `tests/integration/test_95_stage4.py::test_trim_never_removes_a_pending_entry_and_refuses_when_unprovable` | a real pending entry survives `trim`, and a group that never delivered trims `0` |

## 6. Limitation

Trimming is a maintenance operation, not a durability guarantee. It never *adds* a guarantee: the
incident rows in PostgreSQL remain the source of truth, and the reconciler will re-queue an open
incident that has no delivery at all.
