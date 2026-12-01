"""Transactional outbox: durable intent, idempotent publish, backoff, dead-lettering and pruning."""

from __future__ import annotations

import unittest
from datetime import timedelta

from rootlens.adapters.memory import InMemoryAuditSink, InMemoryQueue, InMemoryRepository
from rootlens.agent.outbox import OutboxDispatcher
from rootlens.audit import AuditLogger
from rootlens.core import RootLensCore
from rootlens.runtime import Runtime, SequentialIds, SimClock

KEY = "incident:inc-1:queued"


class BrokenQueue(InMemoryQueue):
    def __init__(self) -> None:
        super().__init__()
        self.fail = False

    def enqueue(self, queue: str, item: str) -> str:
        if self.fail:
            raise ConnectionError("redis is unreachable")
        return super().enqueue(queue, item)


def build(*, max_attempts: int = 3, base_delay_s: float = 10.0):
    clock = SimClock()
    rt = Runtime(clock, SequentialIds())
    repo = InMemoryRepository()
    queue = BrokenQueue()
    audit = AuditLogger(InMemoryAuditSink(), rt)
    dispatcher = OutboxDispatcher(repo, queue, rt, audit, owner="outbox:1", max_attempts=max_attempts,
                                  base_delay_s=base_delay_s, max_delay_s=60.0,
                                  jitter=lambda _lo, _hi: 1.0)
    return rt, repo, queue, audit, dispatcher


class OutboxDispatch(unittest.TestCase):
    def test_a_committed_intent_is_published_and_marked(self) -> None:
        rt, repo, queue, _audit, dispatcher = build()
        repo.add_outbox_event(id="obx-1", event_key=KEY, topic="incidents",
                              payload={"incident_id": "inc-1"}, created_at=rt.now())

        self.assertEqual(dispatcher.dispatch(limit=10), 1)
        [delivery] = queue.claim("incidents", "w1")
        self.assertEqual(delivery.item, "inc-1")
        self.assertEqual(repo.outbox_stats(), {"PENDING": 0, "DISPATCHED": 1, "FAILED": 0})

    def test_the_same_event_key_is_never_queued_twice(self) -> None:
        rt, repo, _queue, _audit, _dispatcher = build()
        for _ in range(3):
            repo.add_outbox_event(id="obx-1", event_key=KEY, topic="incidents",
                                  payload={"incident_id": "inc-1"}, created_at=rt.now())
        self.assertEqual(repo.outbox_stats()["PENDING"], 1)

    def test_a_publish_failure_backs_off_then_succeeds(self) -> None:
        rt, repo, queue, _audit, dispatcher = build(base_delay_s=10.0)
        repo.add_outbox_event(id="obx-1", event_key=KEY, topic="incidents",
                              payload={"incident_id": "inc-1"}, created_at=rt.now())
        queue.fail = True

        self.assertEqual(dispatcher.dispatch(limit=1), 0)
        self.assertEqual(repo.outbox_stats()["PENDING"], 1)          # still durable, not lost
        row = repo._outbox[1]                                        # inspect the persisted row
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["available_at"], rt.now() + timedelta(seconds=10))
        self.assertIn("redis is unreachable", row["last_error"])

        queue.fail = False
        self.assertEqual(dispatcher.dispatch(limit=1), 0)            # not due yet
        rt.clock.advance(11)
        self.assertEqual(dispatcher.dispatch(limit=1), 1)
        self.assertEqual(repo.outbox_stats()["DISPATCHED"], 1)
        self.assertEqual(queue.size("incidents"), 1)

    def test_exhausted_attempts_dead_letter_the_event_with_an_audit_record(self) -> None:
        rt, repo, queue, audit, dispatcher = build(max_attempts=2, base_delay_s=0.0)
        repo.add_outbox_event(id="obx-1", event_key=KEY, topic="incidents",
                              payload={"incident_id": "inc-1"}, created_at=rt.now())
        queue.fail = True

        dispatcher.dispatch(limit=1)
        dispatcher.dispatch(limit=1)

        self.assertEqual(repo.outbox_stats()["FAILED"], 1)
        self.assertEqual(queue.size("incidents"), 0)
        [record] = audit.records(action="outbox_event_failed")
        self.assertEqual(record["details"]["attempts"], 2)
        self.assertNotIn("redis://", str(record["details"]))         # no credentials in the audit log

    def test_a_claim_is_fenced_by_its_owner(self) -> None:
        rt, repo, _queue, _audit, _dispatcher = build()
        repo.add_outbox_event(id="obx-1", event_key=KEY, topic="incidents",
                              payload={"incident_id": "inc-1"}, created_at=rt.now())

        [record] = repo.claim_outbox("outbox:1", lease_s=30, now=rt.now())
        self.assertFalse(repo.mark_outbox_dispatched(record.seq, "outbox:2", rt.now()))
        self.assertTrue(repo.mark_outbox_dispatched(record.seq, "outbox:1", rt.now()))

    def test_pruning_removes_only_old_dispatched_rows(self) -> None:
        rt, repo, _queue, _audit, dispatcher = build()
        for i in (1, 2):
            repo.add_outbox_event(id=f"obx-{i}", event_key=f"incident:inc-{i}:queued", topic="incidents",
                                  payload={"incident_id": f"inc-{i}"}, created_at=rt.now())
        dispatcher.dispatch(limit=10)
        repo.add_outbox_event(id="obx-3", event_key="incident:inc-3:queued", topic="incidents",
                              payload={"incident_id": "inc-3"}, created_at=rt.now())

        self.assertEqual(dispatcher.prune(retention_s=604_800), 0)    # inside the retention window
        rt.clock.advance(604_801)
        self.assertEqual(dispatcher.prune(retention_s=604_800), 2)    # dispatched rows aged out
        self.assertEqual(repo.outbox_stats(), {"PENDING": 1, "DISPATCHED": 0, "FAILED": 0})


class DuplicateEventsRepairTheQueue(unittest.TestCase):
    def test_a_duplicate_event_requeues_an_incident_whose_publish_was_lost(self) -> None:
        """The Stage 3 defect: a deduplicated event returned early and never re-enqueued."""
        core = RootLensCore.build_simulated()
        raw = {"source": "payment-api", "event_type": "latency_spike", "severity": "high",
               "timestamp": core.rt.now().isoformat(), "metadata": {}}
        first = core.ingest(raw)
        self.assertEqual(first.status, "created")

        # Simulate a lost publish: the queue message is gone and the intent was never dispatched
        # (white-box reset of the in-memory row, which a real outage would leave PENDING).
        [delivery] = core.work.claim("incidents", "w1")
        core.work.ack("incidents", delivery.id)
        row = next(iter(core.repo._outbox.values()))
        row.update(status="PENDING", dispatched_at=None, attempts=0, claimed_by=None, claimed_until=None)
        self.assertEqual(core.work.size("incidents"), 0)
        self.assertEqual(core.repo.outbox_stats()["PENDING"], 1)

        duplicate = core.ingest(raw)

        self.assertEqual(duplicate.status, "duplicate")
        self.assertEqual(duplicate.incident_id, first.incident_id)
        self.assertEqual(core.work.size("incidents"), 1)             # the incident is queued again
        self.assertEqual(core.repo.outbox_stats()["DISPATCHED"], 1)


if __name__ == "__main__":
    unittest.main()
