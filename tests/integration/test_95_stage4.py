"""Stage 4 integration checks against real PostgreSQL and a password-protected Redis.

These are the properties that only the real adapters can prove:

- T1 atomicity: the incident, its links, its timeline and the outbox intent are one commit, so a
  failure in the middle leaves either everything or nothing (never an incident nobody queues).
- outbox claims are exclusive: `FOR UPDATE SKIP LOCKED` + a lease means two dispatchers never
  publish the same row at the same time.
- retention never removes a pending stream entry, and refuses when the boundary is unprovable.
- Redis refuses unauthenticated clients.
- a fenced lease cannot be taken over while it is live, and the previous owner cannot renew or
  mutate after a legitimate takeover.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta

import pytest

from rootlens.agent.fencing import IncidentLease
from rootlens.errors import LockLostError
from rootlens.integrations.redis_adapters import RedisStreamQueue
from tests.integration.conftest import build_test_core, flush_test_redis, require_env, reset_contract_schema

pytestmark = pytest.mark.integration
QUEUE = "incidents"


def _event(core, event_id: str | None = None) -> dict[str, str]:
    return {
        "source": "payment-api",
        "event_type": "http_5xx_spike",
        "severity": "high",
        "timestamp": core.rt.now().isoformat(),
        "metadata": {"integration_stage": 4},
        **({"event_id": event_id} if event_id else {}),
    }


def _queue(group: str | None = None) -> RedisStreamQueue:
    return RedisStreamQueue.from_url(
        require_env("ROOTLENS_TEST_REDIS_URL"),
        group=group or f"it4-group-{uuid.uuid4().hex[:8]}",
        prefix=f"it4:{uuid.uuid4().hex}:q:",
    )


# ---- T1: one transaction for the state change and the publish intent -------------------------


def test_failed_link_rolls_back_the_incident_and_its_outbox_intent(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated failure inside T1")

    core.repo.link_event = boom

    with pytest.raises(RuntimeError, match="inside T1"):
        core.ingest(_event(core), force_new=True, actor="integration")

    assert core.repo.list_incidents() == []          # incident rolled back with the failed link
    assert core.outbox is not None
    assert core.outbox.stats()["PENDING"] == 0       # no "queue this" intent survived either
    assert core.work.size(QUEUE) == 0                # and nothing was published


def test_outbox_row_is_committed_with_the_incident_or_not_at_all(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    def boom(**_kwargs):
        raise RuntimeError("simulated outbox insert failure")

    core.repo.add_outbox_event = boom

    with pytest.raises(RuntimeError, match="outbox insert failure"):
        core.ingest(_event(core), force_new=True, actor="integration")

    assert core.repo.list_incidents() == []
    assert core.repo.outbox_stats()["PENDING"] == 0
    assert core.work.size(QUEUE) == 0


def test_successful_ingest_commits_exactly_one_outbox_intent_and_publishes_it(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    result = core.ingest(_event(core), force_new=True, actor="integration")

    stats = core.repo.outbox_stats()
    assert stats["PENDING"] == 0 and stats["DISPATCHED"] == 1
    assert core.work.size(QUEUE) == 1
    [delivery] = core.work.claim(QUEUE, "integration-consumer", count=1)
    assert delivery.item == result.incident_id

    # A second event for the same incident must not create a second intent (event_key is UNIQUE):
    # `correlated` is the merge path, and it leaves the existing DISPATCHED row alone.
    duplicate = core.ingest(_event(core, "duplicate-of-1"), force_new=False)
    assert duplicate.status in {"duplicate", "correlated", "merged"}
    assert duplicate.incident_id == result.incident_id
    assert core.repo.outbox_stats() == {"PENDING": 0, "DISPATCHED": 1, "FAILED": 0}


# ---- outbox claim exclusivity ---------------------------------------------------------------


def test_concurrent_claims_never_return_the_same_row(targets) -> None:
    reset_contract_schema(targets.contract_url)
    core = build_test_core(targets)
    now = core.rt.now()
    total = 6
    for i in range(total):
        core.repo.add_outbox_event(
            id=f"obx-{i}", event_key=f"incident:claim-{i}:queued", topic=QUEUE,
            payload={"incident_id": f"claim-{i}"}, created_at=now,
        )

    barrier = threading.Barrier(2)
    results: dict[str, list[int]] = {}

    def claim(owner: str) -> None:
        barrier.wait(timeout=10)
        rows = core.repo.claim_outbox(owner, lease_s=30, now=now, limit=total)
        results[owner] = [r.seq for r in rows]

    threads = [threading.Thread(target=claim, args=(owner,)) for owner in ("worker-a", "worker-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert set(results) == {"worker-a", "worker-b"}
    claimed = results["worker-a"] + results["worker-b"]
    assert len(claimed) == total                 # every row is claimable exactly once
    assert len(set(claimed)) == total            # and never handed to both workers

    # A row held by a live lease is not claimable again until the lease expires.
    assert core.repo.claim_outbox("worker-c", lease_s=30, now=now, limit=total) == []
    later = now + timedelta(seconds=31)
    reclaimed = core.repo.claim_outbox("worker-c", lease_s=30, now=later, limit=total)
    assert len(reclaimed) == total


# ---- safe retention -------------------------------------------------------------------------


def test_trim_never_removes_a_pending_entry_and_refuses_when_unprovable() -> None:
    queue = _queue()
    for i in range(5):
        queue.enqueue(QUEUE, f"inc-{i}")

    [settled] = queue.claim(QUEUE, "worker-a", count=1)
    assert settled.item == "inc-0"
    assert queue.ack(QUEUE, settled.id) == 1
    [pending] = queue.claim(QUEUE, "worker-b", count=1)
    assert pending.item == "inc-1"                      # deliberately left unacknowledged

    trimmed = queue.trim(QUEUE, keep_min=0, max_age_s=0)
    assert trimmed >= 1                                 # inc-0 is settled and below the pending id
    recovered = queue.recover(QUEUE, "worker-c", min_idle_ms=0, count=10)
    assert pending.item in {d.item for d in recovered}  # the pending message survived the trim
    queue.ack(QUEUE, *(d.id for d in recovered))

    # Nothing has ever been delivered to a brand-new group: no settled boundary, so no trim.
    fresh = _queue(group="never-delivered")
    for i in range(3):
        fresh.enqueue(QUEUE, f"inc-{i}")
    assert fresh.trim(QUEUE, keep_min=0, max_age_s=0) == 0
    assert fresh.size(QUEUE) == 3


# ---- Redis authentication -------------------------------------------------------------------


def test_redis_rejects_unauthenticated_clients() -> None:
    import redis

    url = require_env("ROOTLENS_TEST_REDIS_URL")
    unauthenticated = redis.Redis(
        host="127.0.0.1", port=56379, db=15, socket_connect_timeout=5, socket_timeout=5
    )
    try:
        with pytest.raises(redis.exceptions.AuthenticationError):
            unauthenticated.ping()
    finally:
        unauthenticated.close()

    authenticated = redis.Redis.from_url(url, decode_responses=True)
    try:
        assert authenticated.ping() is True
    finally:
        authenticated.close()


# ---- fenced leases --------------------------------------------------------------------------


def test_live_lease_blocks_takeover_and_the_old_owner_cannot_renew(targets) -> None:
    reset_contract_schema(targets.contract_url)
    core = build_test_core(targets)
    kv = core.kv
    name = f"incident:{uuid.uuid4().hex}"

    first = IncidentLease(kv, name, "worker-a", 60, renew_interval_s=30)
    second = IncidentLease(kv, name, "worker-b", 60, renew_interval_s=30)
    assert first.acquire() is True
    assert second.acquire() is False                    # a live lease is never force-broken

    # Legitimate takeover only after the lease is gone (expiry releases it the same way).
    assert kv.release_lock(name, first.token) is True
    assert second.acquire() is True
    assert second.token != first.token
    first_epoch = int(str(first.token).split(":")[1])
    second_epoch = int(str(second.token).split(":")[1])
    assert second_epoch > first_epoch                   # the fence is monotonically issued

    assert first.renew() is False                       # a stale token can no longer extend the lock
    with pytest.raises(LockLostError):
        first.guard()                                   # and cannot mutate state either
    assert kv.lock_token(name) == second.token

    second.release()
    assert kv.lock_token(name) is None


def test_expired_lease_of_a_crashed_worker_is_taken_over(targets) -> None:
    """Failure injection: worker-a dies without releasing; worker-b waits for the TTL, then proceeds."""
    reset_contract_schema(targets.contract_url)
    core = build_test_core(targets)
    name = f"incident:{uuid.uuid4().hex}"

    # No heartbeat and no release: this is what a SIGKILLed worker leaves behind.
    assert core.kv.acquire_lock(name, 2, owner="worker-a") is not None
    assert core.kv.acquire_lock(name, 2, owner="worker-b") is None   # not stealable while live

    time.sleep(2.2)
    takeover = core.kv.acquire_lock(name, 2, owner="worker-b")
    assert takeover is not None and takeover.startswith("worker-b:")
    core.kv.release_lock(name, takeover)


class _DownQueue:
    """Redis is unreachable at publish time."""

    def __init__(self, real) -> None:
        self._real = real
        self.attempts = 0

    def enqueue(self, queue: str, item: str) -> str:
        self.attempts += 1
        raise ConnectionError("simulated Redis outage")

    def __getattr__(self, name: str):
        return getattr(self._real, name)


def test_publish_outage_keeps_the_intent_and_recovers_without_losing_the_incident(targets) -> None:
    """Failure injection: the commit succeeds while Redis is down; the outbox publishes afterwards."""
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)
    real = core.work
    down = _DownQueue(real)
    core.outbox._work = down                                    # test-only injection point

    result = core.ingest(_event(core), force_new=True, actor="integration")

    assert result.status == "created"                           # the API contract is unaffected
    assert down.attempts >= 1
    assert core.repo.outbox_stats()["PENDING"] == 1             # intent survived the outage
    assert core.repo.outbox_stats()["DISPATCHED"] == 0
    assert real.size(QUEUE) == 0

    core.outbox._work = real                                    # Redis is back
    # The failed publish was rescheduled with the outbox retry backoff; advance the
    # shared simulated clock past that window (max 2.4 s simulated) before retrying.
    core.rt.clock.sleep(3.0)
    assert core.outbox.dispatch(limit=10) == 1
    stats = core.repo.outbox_stats()
    assert stats["PENDING"] == 0 and stats["DISPATCHED"] == 1
    [delivery] = real.claim(QUEUE, "integration-consumer", count=1)
    assert delivery.item == result.incident_id
