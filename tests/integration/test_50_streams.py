"""Real Redis Streams delivery: pending list, crash recovery, duplicates, delayed retries, worker restart."""

from __future__ import annotations

import uuid

import pytest

from rootlens.integrations.redis_adapters import RedisStreamQueue
from rootlens.integrations.worker import run_once
from tests.integration.conftest import build_test_core, flush_test_redis, require_env, reset_contract_schema

pytestmark = pytest.mark.integration
QUEUE = "incidents"


def _queue(group: str | None = None) -> RedisStreamQueue:
    return RedisStreamQueue.from_url(
        require_env("ROOTLENS_TEST_REDIS_URL"),
        group=group or f"it-group-{uuid.uuid4().hex[:8]}",
        prefix=f"it:{uuid.uuid4().hex}:q:",
    )


def _event(core) -> dict[str, str]:
    return {
        "source": "payment-api",
        "event_type": "http_5xx_spike",
        "severity": "high",
        "timestamp": core.rt.now().isoformat(),
        "metadata": {"integration_stage": 3},
    }


def test_delivery_stays_pending_until_acknowledged() -> None:
    queue = _queue()
    queue.enqueue(QUEUE, "inc-1")
    assert queue.size(QUEUE) == 1

    [delivery] = queue.claim(QUEUE, "worker-a", count=1)
    assert (delivery.item, delivery.attempts) == ("inc-1", 1)
    assert queue.size(QUEUE) == 1                       # delivered but unacknowledged
    assert queue.claim(QUEUE, "worker-b", count=1) == []  # new messages only

    assert queue.ack(QUEUE, delivery.id) == 1
    assert queue.size(QUEUE) == 0
    assert queue.ack(QUEUE, delivery.id) == 0           # ack is idempotent


def test_message_claimed_by_a_dead_worker_is_recovered() -> None:
    queue = _queue()
    queue.enqueue(QUEUE, "inc-1")
    [delivery] = queue.claim(QUEUE, "dead-worker", count=1)

    assert queue.recover(QUEUE, "worker-b", min_idle_ms=60_000, count=10) == []
    recovered = queue.recover(QUEUE, "worker-b", min_idle_ms=0, count=10)
    assert [d.id for d in recovered] == [delivery.id]

    queue.ack(QUEUE, recovered[0].id)
    assert queue.size(QUEUE) == 0


def test_recovery_can_deliver_the_same_message_more_than_once() -> None:
    """At-least-once: XAUTOCLAIM hands the message to each consumer that claims it."""
    queue = _queue()
    queue.enqueue(QUEUE, "inc-1")
    queue.claim(QUEUE, "worker-a", count=1)

    first = queue.recover(QUEUE, "worker-b", min_idle_ms=0, count=10)
    second = queue.recover(QUEUE, "worker-c", min_idle_ms=0, count=10)

    assert [d.item for d in first] == ["inc-1"]
    assert [d.item for d in second] == ["inc-1"]


def test_retry_waits_for_its_delay_and_increments_attempts() -> None:
    queue = _queue()
    queue.enqueue(QUEUE, "inc-1")
    [delivery] = queue.claim(QUEUE, "worker-a", count=1)
    queue.ack(QUEUE, delivery.id)

    queue.schedule_retry(QUEUE, "inc-1", attempts=1, delay_s=60)
    assert queue.promote_due(QUEUE) == 0

    queue.schedule_retry(QUEUE, "inc-1", attempts=1, delay_s=0)
    assert queue.promote_due(QUEUE) == 1
    [retried] = queue.claim(QUEUE, "worker-a", count=1)
    assert (retried.item, retried.attempts) == ("inc-1", 2)


def test_queue_recreates_its_group_when_redis_loses_the_stream() -> None:
    """A flush or eviction removes the group; the process must heal, not raise NOGROUP forever."""
    import redis

    prefix = f"it:{uuid.uuid4().hex}:q:"
    queue = RedisStreamQueue.from_url(require_env("ROOTLENS_TEST_REDIS_URL"), group="heal-group", prefix=prefix)
    queue.enqueue(QUEUE, "inc-1")
    assert queue.claim(QUEUE, "w1", count=1)

    client = redis.Redis.from_url(require_env("ROOTLENS_TEST_REDIS_URL"), decode_responses=True)
    try:
        client.delete(f"{prefix}{QUEUE}")      # removes the stream and its consumer group
    finally:
        client.close()

    assert queue.size(QUEUE) == 0             # recreates the group instead of raising NOGROUP
    queue.enqueue(QUEUE, "inc-2")
    assert [d.item for d in queue.claim(QUEUE, "w1", count=1)] == ["inc-2"]


def test_one_scheduled_retry_per_item() -> None:
    queue = _queue()
    queue.schedule_retry(QUEUE, "inc-1", attempts=1, delay_s=60)
    queue.schedule_retry(QUEUE, "inc-1", attempts=2, delay_s=0)
    assert queue.promote_due(QUEUE) == 1
    [delivery] = queue.claim(QUEUE, "worker-a", count=1)
    assert delivery.attempts == 3


def test_incident_survives_a_worker_that_dies_after_claiming(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)

    crashed = build_test_core(targets)
    revived = build_test_core(targets, visibility_timeout_s=0)   # immediate recovery after the crash

    result = crashed.ingest(_event(crashed), force_new=True, actor="integration")
    [claimed] = crashed.work.claim(QUEUE, "crashed-worker", count=1)
    assert claimed.item == result.incident_id
    assert crashed.repo.get_incident(result.incident_id).state.value == "DETECTED"

    done = run_once(revived, sleep=lambda _s: None, jitter=lambda _lo, _hi: 1.0)

    assert done >= 1
    assert revived.repo.get_incident(result.incident_id).state.value != "DETECTED"
    assert revived.work.size(QUEUE) == 0
    assert revived.repo.timeline(result.incident_id)


def test_duplicate_delivery_does_not_run_the_incident_twice(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    result = core.ingest(_event(core), force_new=True, actor="integration")
    core.processor.process_all()
    incident = core.repo.get_incident(result.incident_id)
    runs = len(core.repo.agent_runs(incident.id))
    assert runs == 1

    core.work.enqueue(QUEUE, incident.id)      # replay the same incident id
    run_once(core, sleep=lambda _s: None, jitter=lambda _lo, _hi: 1.0)

    self_state = core.repo.get_incident(incident.id).state
    assert self_state.value in {"RECOVERED", "ESCALATED"}
    assert len(core.repo.agent_runs(incident.id)) == runs      # NOOP, no second agent run
    assert core.work.size(QUEUE) == 0
