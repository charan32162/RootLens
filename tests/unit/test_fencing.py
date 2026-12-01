"""Fenced lease semantics: unique epochs, owner-only renewal, and guard-before-mutation."""

from __future__ import annotations

import time
import unittest

from rootlens.adapters.memory import InMemoryKeyValueStore
from rootlens.agent.fencing import IncidentLease, fenced, guard
from rootlens.errors import LockLostError
from rootlens.runtime import SimClock


def store() -> InMemoryKeyValueStore:
    return InMemoryKeyValueStore(SimClock())


class LeaseTokens(unittest.TestCase):
    def test_tokens_are_unique_per_acquisition(self) -> None:
        kv = store()
        first = kv.acquire_lock("incident:x", 30, owner="worker-a")
        self.assertIsNotNone(first)
        self.assertTrue(kv.release_lock("incident:x", first or ""))
        second = kv.acquire_lock("incident:x", 30, owner="worker-a")
        self.assertNotEqual(first, second)              # monotonic epoch: never a reused token
        self.assertTrue(str(second).startswith("worker-a:"))

    def test_a_stale_token_cannot_renew_or_release_a_newer_lease(self) -> None:
        kv = store()
        stale = kv.acquire_lock("incident:x", 30, owner="worker-a")
        kv.break_lock("incident:x")                     # administrative failover
        fresh = kv.acquire_lock("incident:x", 30, owner="worker-b")

        self.assertFalse(kv.renew_lock("incident:x", stale or "", 30))
        self.assertFalse(kv.release_lock("incident:x", stale or ""))
        self.assertEqual(kv.lock_token("incident:x"), fresh)

    def test_guard_rejects_a_lease_that_was_taken_over(self) -> None:
        kv = store()
        lease = IncidentLease(kv, "incident:x", "worker-a", 30)
        self.assertTrue(lease.acquire())

        kv.break_lock("incident:x")
        kv.acquire_lock("incident:x", 30, owner="worker-b")
        with self.assertRaises(LockLostError):
            lease.guard()

    def test_guard_is_a_noop_without_an_active_lease(self) -> None:
        guard()                                          # must not raise outside a run

    def test_fenced_installs_and_restores_the_guard(self) -> None:
        calls: list[int] = []

        def my_guard() -> None:
            calls.append(1)
            raise LockLostError("lost")

        with fenced(my_guard):
            with self.assertRaises(LockLostError):
                guard()
        guard()                                          # restored: no guard, no raise
        self.assertEqual(calls, [1])

    def test_heartbeat_renews_a_lease_shorter_than_the_run(self) -> None:
        kv = store()
        lease = IncidentLease(kv, "incident:x", "worker-a", 0.30, renew_interval_s=0.05)
        self.assertTrue(lease.acquire())
        try:
            time.sleep(0.55)                             # 1.8x the TTL: without heartbeats it is gone
            self.assertTrue(lease.check())
            self.assertEqual(kv.lock_token("incident:x"), lease.token)
        finally:
            lease.release()
        self.assertIsNone(kv.lock_token("incident:x"))

    def test_release_is_owner_only(self) -> None:
        kv = store()
        lease = IncidentLease(kv, "incident:x", "worker-a", 30)
        self.assertTrue(lease.acquire())
        self.assertTrue(kv.release_lock("incident:x", "not-the-owner") is False)
        self.assertEqual(kv.lock_token("incident:x"), lease.token)
        lease.release()
        self.assertIsNone(kv.lock_token("incident:x"))


if __name__ == "__main__":
    unittest.main()
