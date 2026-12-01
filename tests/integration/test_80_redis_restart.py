"""Redis durability: queued stream entries and unacknowledged pending entries survive a real restart."""

from __future__ import annotations

import time
import uuid

import pytest

from rootlens.integrations.redis_adapters import RedisStreamQueue
from tests.integration.conftest import compose_container, docker

pytestmark = pytest.mark.integration
QUEUE = "incidents"


def _wait_redis(url: str, seconds: float) -> None:
    import redis

    deadline = time.monotonic() + seconds
    client = redis.Redis.from_url(url, decode_responses=True)
    try:
        while time.monotonic() < deadline:
            try:
                if client.ping():
                    return
            except redis.exceptions.RedisError:
                pass
            time.sleep(0.5)
        raise AssertionError("Redis did not come back after the restart")
    finally:
        client.close()


def test_stream_and_pending_entries_survive_a_redis_restart(targets) -> None:
    import redis

    client = redis.Redis.from_url(targets.test_redis_url, decode_responses=True)
    try:
        assert client.config_get("appendonly")["appendonly"] == "yes"
    finally:
        client.close()

    prefix, group = f"it:{uuid.uuid4().hex}:q:", f"restart-{uuid.uuid4().hex[:6]}"
    queue = RedisStreamQueue.from_url(targets.test_redis_url, group=group, prefix=prefix)

    for index in range(3):
        queue.enqueue(QUEUE, f"inc-{index}")
    claimed = queue.claim(QUEUE, "worker-before-restart", count=3)
    assert [d.item for d in claimed] == ["inc-0", "inc-1", "inc-2"]
    assert queue.ack(QUEUE, claimed[0].id) == 1          # one done, two still pending

    docker("restart", compose_container("redis-test"))
    _wait_redis(targets.test_redis_url, 60)

    reopened = RedisStreamQueue.from_url(targets.test_redis_url, group=group, prefix=prefix)
    assert reopened.size(QUEUE) == 2                    # acked message is not outstanding

    recovered = reopened.recover(QUEUE, "worker-after-restart", min_idle_ms=0, count=10)
    assert sorted(d.item for d in recovered) == ["inc-1", "inc-2"]
    assert all(d.attempts >= 2 for d in recovered)      # redelivery is visible in the attempt count

    for delivery in recovered:
        reopened.ack(QUEUE, delivery.id)
    assert reopened.size(QUEUE) == 0
