# Multi-worker safety (Stage 4)

Status: implemented and tested. Unit: `tests/unit/test_fencing.py` (takeover, stale writes,
heartbeat). Integration: `tests/integration/test_95_stage4.py` (live lease is not stealable, an old
owner cannot renew or mutate after a takeover) against real Redis.

## 1. The failure being fixed

Stage 3 processed an incident under a lock with a TTL, and a recovered delivery could **break** it:

```python
token = kv.acquire_lock(name, ttl)
if token is None and takeover:
    kv.break_lock(name)          # "the previous owner is probably dead"
    token = kv.acquire_lock(name, ttl)
```

Two problems:

1. **"Probably dead" is not "dead".** A worker whose lease expired while it was waiting on a slow
   LLM call or tool is still running. Breaking the lock gives two workers the same incident.
2. **The displaced worker kept writing.** Nothing stopped it from appending timeline entries,
   transitioning state or executing a remediation after another worker had taken over. The result
   was interleaved writes (lost updates, double remediation planning, approvals requested twice)
   with no error anywhere.

A lock without a fence only prevents *starting* twice; it cannot stop a stale writer.

## 2. The fence

The lock token is `<owner>:<epoch>`, issued atomically:

```lua
local epoch = redis.call('INCR', KEYS[2])          -- lockseq:<name>, monotonic per lock
local token = ARGV[1] .. ':' .. epoch
if redis.call('SET', KEYS[1], token, 'NX', 'PX', ARGV[2]) then return token end
return false
```

- `SET NX` means only one owner at a time.
- `INCR` before it means **every acquisition gets a strictly larger epoch**, even for the same
  `owner` string (two processes configured with the same consumer name still get distinct tokens).
  A token from an earlier acquisition can never be mistaken for the current one.
- `renew` is `PEXPIRE` only if `GET == token`; `release` is `DEL` only if `GET == token`. Both are
  Lua scripts, so they are atomic.

`renew_lock` with a stale token returns `False`; the lock stays with the new owner. That is the
property the whole design rests on: **a displaced worker cannot extend or release someone else's
lease.**

## 3. `IncidentLease`

`agent/fencing.py` wraps the primitives for the processor:

| Method | Behaviour |
|---|---|
| `acquire()` | one fenced attempt; `False` means another worker owns the incident. Never breaks a live lock. |
| `renew()` | extends only with the current token; `False` means the lease was lost. |
| `check()` | `True` while this lease owns the lock; renews when more than half the TTL has elapsed. |
| `guard()` | raises `LockLostError` when `check()` is false. |
| `release()` | stops the heartbeat and deletes the lock only if still ours. |

`acquire()` starts a daemon heartbeat thread that renews every `ROOTLENS_QUEUE_LOCK_RENEW_S`
(default 20 s, clamped to at most `lock_ttl / 2`). A live run therefore keeps its lease even when a
single step takes longer than the TTL; a dead process stops renewing and its lease expires
naturally.

There is deliberately **no force-break path in incident processing**. `KeyValueStore.break_lock`
still exists for administration and tests, and the processor no longer calls it.

## 4. Where the guard is checked

Before any write that a stale worker could corrupt, the code calls `fencing.guard()`:

| Location | What it protects |
|---|---|
| `IncidentStateMachine.transition` | state changes and their timeline entries |
| `Workflow.advance` | each agent step |
| `ToolRegistry._execute` (outside its error boundary) | remediation/tool side effects |

The guard is installed with `fenced(lease.guard)` around the whole run and propagated through a
`ContextVar`, so no domain interface changed: the state machine, workflow and registry do not take
a lease parameter and their unit tests are unaffected. Outside a leased run `guard()` is a no-op.

`LockLostError` is deliberately distinct from a processing failure:

- the processor does not record a failure, does not count a retry, and does not acknowledge the
  delivery;
- the delivery stays pending, so whoever holds the incident now — or the new owner after recovery —
  continues it.

## 5. Contention behaviour

When a worker receives an incident that another worker holds:

| Situation | Behaviour |
|---|---|
| Normal delivery, lease live | `_run_incident` returns "held elsewhere"; the delivery is **not** acknowledged (it stays pending and is retried once the other worker finishes) |
| Recovered delivery (`takeover`), lease live | the same deferral, logged as `incident_lease_deferred`; no lock is broken |
| Lease lost mid-run (guard) | `LockLostError`, `incident_lease_lost` logged, `incident_lease_lost_total` incremented, no state written, delivery left pending |
| Holder crashes | no renewal; lease expires after `lock_ttl_s`; the next delivery succeeds normally |

The metrics make the difference visible: `incident_duplicate_processing_prevented_total` (another
worker held it), `incident_lease_lost_total` (a write was refused), and
`incident_lock_release_failed_total`-style log events for cleanup problems.

## 6. Timing guidance

| Setting | Default | Rule |
|---|---|---|
| `ROOTLENS_QUEUE_LOCK_TTL_S` | `60` | must exceed the longest gap between two guard checks (a tool or LLM call is bounded by `ROOTLENS_TOOL_TIMEOUT_S` / `ROOTLENS_LLM_TIMEOUT_S`) |
| `ROOTLENS_QUEUE_LOCK_RENEW_S` | `20` | clamped to `ttl / 2`; the heartbeat runs while the run is in progress |

The heartbeat makes the lease robust to a single slow step, but a run that is *frozen* (process
stopped, host suspended) longer than the TTL loses the lease by design: the fence is what stops it
from writing when it wakes up.

## 7. Tests

| Test | Proves |
|---|---|
| `tests/unit/test_fencing.py` | epoch monotonicity, live lease not stealable, stale token cannot renew/release, guard raises after takeover, heartbeat keeps a lease alive, `LockLostError` leaves the delivery pending |
| `tests/integration/test_95_stage4.py::test_live_lease_blocks_takeover_and_the_old_owner_cannot_renew` | same semantics on real Redis: `SET NX` + `INCR` epoch, stale renew `False`, `lock_token` still the new owner's |
| `tests/integration/test_50_streams.py::test_duplicate_delivery_does_not_run_the_incident_twice` | a duplicate delivery does not run an incident twice |

## 8. Limitations

- The fence is only as strong as Redis. If Redis is unavailable, `guard()` fails closed: the run
  aborts with `LockLostError` rather than continuing without proof of ownership. That is a
  deliberate availability-for-safety trade, and the delivery is retried.
- The epoch counter is per lock name (`lockseq:<name>`). Deleting it (flush, key eviction) restarts
  the sequence at 1. Because tokens also contain the owner and are only compared for exact
  equality, a restart does not let a stale token match — but an operator who flushes Redis mid-run
  should expect the affected incidents to be reprocessed from PostgreSQL.
- Exactly-once side effects are still not claimed: the fence prevents stale writes, it does not make
  an external API call idempotent. Remediation tools keep their own idempotency keys.
