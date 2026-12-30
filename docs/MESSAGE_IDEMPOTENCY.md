# Message idempotency (Stage 3)

At-least-once delivery means the same incident can be processed twice. Everything below
exists so that a duplicate changes nothing a human or auditor can observe. Exactly-once
side effects are **not** claimed.

## 1. Stable identities

| Object | Identity | Where enforced |
|---|---|---|
| Telemetry event | `event_key` = supplied `event_id`, else SHA-256 of canonical JSON `{source, type, timestamp, metadata}` | Redis `set_nx("event:{key}")` with TTL, **plus** a unique constraint on `telemetry_events.event_key` |
| Incident | one row per correlated event group | correlation lock + `event_key` dedupe |
| Queue message | stream entry id, payload `{"item": incident_id, "attempts": n}` | consumer group PEL |
| Remediation action | `action_fingerprint(incident_id, tool, args)` | `tried_actions`, `tool_calls`, approval binding |
| Approval | approval id, bound to the action fingerprint | atomic conditional decision (`PENDING -> APPROVED/REJECTED`) and `APPROVED -> CONSUMED` |

## 2. Ingestion duplicate path

```
ingest(event)
  +- Redis set_nx("event:{key}") false  -> 202 "duplicate" (no new incident, no new message)
  +- store_and_route
       +- add_event -> UNIQUE violation
            +- DuplicateEventError
                 +- repo.event_by_key(key)  -> repair the Redis key
                 +- 202 "duplicate" with the original event/incident id
```

The database constraint is the authority; the Redis key is a fast path. Losing Redis
(the key expires or is flushed) therefore cannot create a second incident — it only
costs one round trip to PostgreSQL. Covered by `tests/unit/test_idempotency.py` and
`tests/integration/test_60_duplicates.py`.

## 3. Duplicate processing path

| Duplicate situation | What happens |
|---|---|
| Same message delivered twice | second run sees a terminal incident and returns without new state, plan or action |
| Two workers, one incident | per-incident lock (`incident:{id}`, 600 s TTL); the loser does not ack, so its message stays pending instead of being consumed |
| Redelivery after a crash | `XAUTOCLAIM` re-claims; the stale lock is taken over explicitly (`break_lock`) because the previous owner missed the visibility timeout |
| Approval decided twice | `transition_approval` is a single conditional UPDATE (`WHERE status = 'PENDING'`): one decider wins, the loser gets `ApprovalError`, and only the winner writes the `approval_decision` audit record. The transition and the audit write commit in **one transaction** (PostgreSQL ambient session; equivalent in-memory snapshot), so an audit failure rolls both back (P1.1) |
| Approval expired or escalation races a decision | expiry and escalation also use the conditional `PENDING -> EXPIRED` transition, so they cannot overwrite an accepted decision |
| Concurrent state writes | optimistic `version` check → `ConcurrencyError` (409), never a silent overwrite |
| Event replay after a restart | `event_key` dedupe, as above |

## 4. Actions: evidence instead of hope

`process_incident` runs one state handler at a time, and each remediation action is
recorded in `tool_calls` together with its arguments. Before executing an action the
workflow looks for durable evidence that this exact action already ran
(`_prior_execution`, matching tool + args + a terminal status):

- **Evidence found** → the action is *not* repeated; `tried_actions` gets the
  fingerprint and the timeline records "not repeated: already executed in `<call id>`".
- **Evidence found, tool declared non-idempotent** (`ToolSpec.idempotent = False`) →
  the incident is **escalated**: "ran but its outcome was never persisted; refusing to
  repeat a non-idempotent action". A human decides.
- **No evidence** → the action runs normally.

### Declared idempotency (P0)

`ToolSpec.idempotent` now defaults to `False`, so a new tool is not retried after an
unknown outcome unless it explicitly declares that repeating it is safe. Built-in
declarations:

| Tools | Idempotent | Reason |
|---|---|---|
| All 14 read-only tools (`inspect_*`, `query_*`, `calculate_*`, `search_*`, `compare_*`, `get_*`, `check_*`, `verify_service_health`) | `True` | probes with no side effect |
| `simulate_scale_workers` | `True` | setting the same target replica count is stable |
| `simulate_disable_feature_flag` | `True` | setting the same flag off is stable |
| `simulate_service_restart` | `False` | a repeat restarts the service again |
| `simulate_clear_queue` | `False` | a repeat can drop newly queued jobs |
| `simulate_rollback` | `False` | each rollback moves deployment history again |
| `simulate_rotate_config` | `False` | each repeat rotates credentials again |
| `delete_data` | `False` | forbidden; registered only for policy refusal |

An unknown outcome (`TIMEOUT` or `ERROR` call record) for a non-idempotent built-in tool
escalates through the normal workflow without any test-time override.

The remaining gap is unavoidable without distributed transactions: an external side
effect can succeed and the process die before the `tool_calls` row is committed. That is
exactly why the non-idempotent branch escalates rather than retries. Read-only probes and
idempotent operations are allowed to repeat.

Verification probes (`verify_service_health`) are read-only and repeat by design.

## 5. Evidence from a real crash (historical Stage 3 run, 2026-11-29)

`artifacts/stage3/failure_injection_evidence.txt`: an incident was killed with `SIGKILL`
while `VERIFYING` (version 6, 6 steps), recovered after ~63 s by `XAUTOCLAIM`, and
finished at `RECOVERED` (version 7):

| Tool | Result |
|---|---|
| 9 analysis tools (`inspect_*`, `query_recent_logs`, `calculate_*`, `search_previous_incidents`, `compare_configuration_versions`) | each executed **once** despite the crash |
| `verify_service_health` | 3 executions — the read-only probe before and after recovery |
| audit trail | 2 `agent_run_started`, 1 `agent_run_finished`, 7 `state_transition`, 12 `tool_call` — no fabricated completion for the killed run |
| duplicate delivery of one `event_id` (3 POSTs) | 3 × 202, **1** incident created |

## 6. Guarantees and limits

Guaranteed:

- one incident per event key, even if Redis loses its dedupe keys;
- no repeated remediation when durable evidence exists;
- only one concurrent approval decision succeeds, and its audit record matches the accepted decision (committed atomically);
- an approval can authorise exactly one execution;
- no duplicate incident, plan, approval or audit record from a redelivered message;
- a non-idempotent action with an unknown outcome is escalated, never repeated.

Not guaranteed:

- **exactly-once side effects** — the crash window after a successful side effect and
  before its record is committed remains open (mitigated as above, not eliminated);
- ordering of incidents (the queue is FIFO per stream, but concurrent workers and retries
  can reorder);
- that a *manual* operator re-running an action outside the workflow is prevented — the
  guards apply to this process, not to humans using the API.

## 7. How to verify

```cmd
.venv\Scripts\python.exe -m pytest tests\unit\test_idempotency.py tests\unit\test_reliable_queue.py -v
.venv\Scripts\python.exe -m pytest tests\integration\test_60_duplicates.py -v
.venv\Scripts\python.exe artifacts\stage3\failure_injection.py
```

As of the P0 run (2026-12-24) the Docker-free suite is 306 passed + 4 Redis contract
skips (64 subtests) and the integration profile is 60 passed. The historical Stage 3
figures were 280 unit tests and 49 integration tests; the third command is the manual
crash/duplicate script whose output is committed under `artifacts/stage3/`.

Regression tests for the P0 changes:
`ApprovalBinding.test_concurrent_decisions_have_one_winner_and_matching_audit` (unit),
`tests/integration/test_60_duplicates.py::test_concurrent_approval_decisions_allow_one_winner_on_postgresql`
(real PostgreSQL), and `BuiltinToolIdempotencyDeclarations` (declarations plus the
built-in non-idempotent escalation path).
