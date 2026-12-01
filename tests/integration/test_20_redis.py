"""Real Redis queue, lock-expiry, and at-most-once checks."""

from __future__ import annotations

import time
import unittest
import uuid

import pytest

from rootlens.integrations.redis_adapters import RedisKeyValueStore, RedisWorkQueue
from tests.contract.contracts import QueueContract
from tests.integration.conftest import require_env

pytestmark = pytest.mark.integration


def _queue() -> RedisWorkQueue:
    return RedisWorkQueue.from_url(
        require_env("ROOTLENS_TEST_REDIS_URL"),
        prefix=f"it:{uuid.uuid4().hex}:q:",
    )


class TestRedisQueueContract(QueueContract, unittest.TestCase):
    def make_queue(self):
        return _queue()


def test_lpop_window_is_visible_and_at_most_once():
    queue = _queue()
    queue.enqueue("incidents", "incident-lost-after-dequeue")
    assert queue.size("incidents") == 1

    assert queue.dequeue("incidents") == "incident-lost-after-dequeue"
    # The item is already gone even though no processor has run.
    assert queue.size("incidents") == 0
    assert queue.dequeue("incidents") is None


def test_redis_lock_expires_even_when_holder_does_not_release():
    store = RedisKeyValueStore.from_url(
        require_env("ROOTLENS_TEST_REDIS_URL"),
        prefix=f"it:{uuid.uuid4().hex}:",
    )
    first = store.acquire_lock("short-lived", 0.25)
    assert first is not None
    assert store.acquire_lock("short-lived", 5) is None
    time.sleep(0.4)
    second = store.acquire_lock("short-lived", 5)
    assert second is not None
    assert store.release_lock("short-lived", second) is True
