"""Reliable delivery semantics: claim/ack, abandoned-message recovery, duplicates, delayed retries.

These tests use the in-memory queue, whose semantics (pending list, visibility timeout, retry set)
mirror the Redis Streams adapter exercised in tests/integration/test_50_streams.py.
"""

from __future__ import annotations

import unittest

from rootlens.adapters.memory import InMemoryQueue
from rootlens.agent.processor import consumer_id
from rootlens.config import QueueConfig, Settings
from rootlens.core import RootLensCore
from rootlens.enums import IncidentState as S
from rootlens.ports import Delivery

QUEUE = "incidents"


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def zero_backoff() -> Settings:
    return Settings(queue=QueueConfig(retry_base_s=0.0, retry_max_s=0.0))


class QueueDeliverySemantics(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.queue = InMemoryQueue(now=self.clock)

    def test_claim_keeps_the_message_until_ack(self) -> None:
        self.queue.enqueue(QUEUE, "inc-1")
        self.assertEqual(self.queue.size(QUEUE), 1)

        [delivery] = self.queue.claim(QUEUE, "w1")
        self.assertEqual((delivery.item, delivery.attempts), ("inc-1", 1))
        self.assertEqual(self.queue.size(QUEUE), 1)                  # pending, not lost
        self.assertEqual(self.queue.claim(QUEUE, "w2"), [])          # already claimed

        self.assertEqual(self.queue.ack(QUEUE, delivery.id), 1)
        self.assertEqual(self.queue.size(QUEUE), 0)
        self.assertEqual(self.queue.ack(QUEUE, delivery.id), 0)      # ack is idempotent

    def test_crash_after_claim_is_recoverable_after_the_visibility_timeout(self) -> None:
        self.queue.enqueue(QUEUE, "inc-1")
        [delivery] = self.queue.claim(QUEUE, "dead-worker")

        self.assertEqual(self.queue.recover(QUEUE, "w2", min_idle_ms=60_000), [])   # still in flight
        self.clock.t += 61.0
        [recovered] = self.queue.recover(QUEUE, "w2", min_idle_ms=60_000)
        self.assertEqual(recovered.item, delivery.item)
        self.assertEqual(recovered.attempts, delivery.attempts + 1)     # redelivery counts as an attempt

        self.queue.ack(QUEUE, recovered.id)
        self.assertEqual(self.queue.size(QUEUE), 0)

    def test_recovery_resets_the_idle_timer(self) -> None:
        self.queue.enqueue(QUEUE, "inc-1")
        self.queue.claim(QUEUE, "w1")
        self.clock.t += 61.0
        self.assertEqual(len(self.queue.recover(QUEUE, "w2", min_idle_ms=60_000)), 1)
        self.assertEqual(self.queue.recover(QUEUE, "w2", min_idle_ms=60_000), [])
        self.clock.t += 61.0
        self.assertEqual(len(self.queue.recover(QUEUE, "w2", min_idle_ms=60_000)), 1)

    def test_duplicate_delivery_is_possible_and_expected(self) -> None:
        """At-least-once: a recovered message is delivered again. Callers must be idempotent."""
        self.queue.enqueue(QUEUE, "inc-1")
        self.queue.claim(QUEUE, "w1")
        self.clock.t += 61.0
        first = self.queue.recover(QUEUE, "w2", min_idle_ms=60_000)
        self.clock.t += 61.0
        second = self.queue.recover(QUEUE, "w3", min_idle_ms=60_000)
        self.assertEqual([d.item for d in first], ["inc-1"])
        self.assertEqual([d.item for d in second], ["inc-1"])

    def test_scheduled_retry_waits_for_its_delay_and_increments_attempts(self) -> None:
        self.queue.enqueue(QUEUE, "inc-1")
        [delivery] = self.queue.claim(QUEUE, "w1")
        self.queue.ack(QUEUE, delivery.id)
        self.queue.schedule_retry(QUEUE, "inc-1", attempts=1, delay_s=5.0)
        self.assertEqual(self.queue.size(QUEUE), 1)                  # visible as pending work

        self.clock.t = 4.0
        self.assertEqual(self.queue.promote_due(QUEUE), 0)
        self.assertEqual(self.queue.claim(QUEUE, "w1"), [])

        self.clock.t = 5.0
        self.assertEqual(self.queue.promote_due(QUEUE), 1)
        [retried] = self.queue.claim(QUEUE, "w1")
        self.assertEqual((retried.item, retried.attempts), ("inc-1", 2))

    def test_one_scheduled_retry_per_item(self) -> None:
        self.queue.schedule_retry(QUEUE, "inc-1", attempts=1, delay_s=10.0)
        self.queue.schedule_retry(QUEUE, "inc-1", attempts=2, delay_s=0.0)
        self.assertEqual(self.queue.promote_due(QUEUE), 1)
        self.assertEqual(self.queue.size(QUEUE), 1)
        [delivery] = self.queue.claim(QUEUE, "w1")
        self.assertEqual(delivery.attempts, 3)                       # latest attempt count wins

    def test_raw_dequeue_still_serves_commands_and_dead_letters(self) -> None:
        self.queue.enqueue("sim-commands", "redis_failure")
        self.assertEqual(self.queue.dequeue("sim-commands"), "redis_failure")
        self.assertEqual(self.queue.size("sim-commands"), 0)

    def test_consumer_ids_are_distinct_per_process_instance(self) -> None:
        self.assertNotEqual(consumer_id(), consumer_id())


class ProcessorDeliverySemantics(unittest.TestCase):
    def _core(self, settings: Settings | None = None) -> tuple[RootLensCore, str]:
        core = RootLensCore.build_simulated(settings=settings or Settings())
        core.trigger_scenario("redis_failure")
        return core, core.repo.list_incidents()[0].id

    def test_successful_delivery_is_acknowledged(self) -> None:
        core, incident_id = self._core()
        outcomes = core.processor.process_all()
        self.assertEqual([o.state for o in outcomes], [S.RECOVERED])
        self.assertEqual(core.work.size(QUEUE), 0)

    def test_transient_outage_leaves_the_message_pending_without_failing_the_incident(self) -> None:
        core, incident_id = self._core()
        core.workflow.run = lambda _id: (_ for _ in ()).throw(ConnectionError("database is down"))

        self.assertEqual(core.processor.process_all(), [])
        self.assertEqual(core.work.size(QUEUE), 1)                   # still pending for redelivery
        self.assertEqual(core.repo.get_incident(incident_id).state, S.DETECTED)
        self.assertIsNone(core.kv.get(f"retries:{incident_id}"))      # an outage is not an attempt
        self.assertEqual(core.dlq.size(), 0)
        self.assertEqual(core.audit.records(incident_id, "processing_error"), [])

    def test_permanent_failure_schedules_a_delayed_retry_and_acks(self) -> None:
        core, incident_id = self._core()
        core.workflow.run = lambda _id: (_ for _ in ()).throw(RuntimeError("bad handler"))

        self.assertEqual(core.processor.process_all(), [])
        self.assertEqual(core.work.size(QUEUE), 1)                   # the scheduled retry
        self.assertEqual(core.processor.process_all(), [])            # not due yet
        self.assertEqual(core.dlq.size(), 0)
        self.assertEqual(int(core.kv.get(f"retries:{incident_id}") or 0), 1)

    def test_retry_exhaustion_dead_letters_and_marks_failed_with_audit(self) -> None:
        core, incident_id = self._core(zero_backoff())
        core.workflow.run = lambda _id: (_ for _ in ()).throw(RuntimeError("still broken"))

        outcome = core.processor.process_delivery(
            Delivery(QUEUE, "delivery-3", incident_id, attempts=core.settings.limits.max_retries)
        )

        self.assertEqual(outcome.state, S.FAILED)
        self.assertEqual(core.repo.get_incident(incident_id).state, S.FAILED)
        self.assertEqual(core.dlq.size(), 1)
        self.assertEqual(core.dlq.drain()[0]["item"], incident_id)
        self.assertEqual(len(core.audit.records(incident_id, "incident_dead_lettered")), 1)
        self.assertEqual(core.metrics.counter_value("incidents_dead_lettered_total"), 1)

    def test_redelivery_of_a_terminal_incident_is_a_noop(self) -> None:
        core, incident_id = self._core()
        core.processor.process_all()
        actions, runs = list(core.env.action_log), len(core.repo.agent_runs(incident_id))

        core.work.enqueue(QUEUE, incident_id)                        # duplicate message
        core.processor.process_all()

        self.assertEqual(core.env.action_log, actions)                 # no second remediation
        self.assertEqual(len(core.repo.agent_runs(incident_id)), runs)  # no second agent run
        self.assertEqual(core.repo.get_incident(incident_id).state, S.RECOVERED)
        self.assertEqual(core.work.size(QUEUE), 0)

    def test_duplicate_processing_is_prevented_by_the_incident_lock(self) -> None:
        core, incident_id = self._core()
        delivery = core.work.claim(QUEUE, "test-consumer", count=1)[0]   # the queued triggering event
        token = core.kv.acquire_lock(f"incident:{incident_id}", 60)
        self.assertIsNone(core.processor.process_delivery(delivery))
        self.assertEqual(core.metrics.counter_value("incident_duplicate_processing_prevented_total"), 1)
        # No work was done, so the delivery must stay pending for redelivery instead of being acked.
        self.assertEqual(core.work.size(QUEUE), 1)
        core.kv.release_lock(f"incident:{incident_id}", token)
        self.assertIsNotNone(core.processor.process_delivery(delivery))
        self.assertEqual(core.work.size(QUEUE), 0)

    def test_recovered_delivery_waits_for_a_live_lease_instead_of_breaking_it(self) -> None:
        """Stage 4: takeover never force-breaks a live lock; the delivery stays pending."""
        core, incident_id = self._core()
        delivery = core.work.claim(QUEUE, "dead-worker", count=1)[0]
        token = core.kv.acquire_lock(f"incident:{incident_id}", 600)

        self.assertIsNone(core.processor.process_delivery(delivery, recovered=True))
        self.assertEqual(core.work.size(QUEUE), 1)                   # pending, not lost or acked
        self.assertEqual(core.repo.get_incident(incident_id).state, S.DETECTED)   # nothing was done

        core.kv.release_lock(f"incident:{incident_id}", token)      # the owner died: lease expires
        outcome = core.processor.process_delivery(delivery, recovered=True)
        self.assertEqual(outcome.state, S.RECOVERED)
        self.assertEqual(core.work.size(QUEUE), 0)                   # acked, because the work was done
        self.assertEqual(core.repo.get_incident(incident_id).state, S.RECOVERED)

    def test_a_worker_that_lost_its_lease_does_not_write(self) -> None:
        """Fencing: the guard stops a run whose lease was taken over, before any mutation."""
        core, incident_id = self._core()
        delivery = core.work.claim(QUEUE, "slow-worker", count=1)[0]
        lease_key = f"incident:{incident_id}"

        def steal_then_run(_incident_id: str):
            core.kv.break_lock(lease_key)                            # a newer owner acquired the lease
            core.sm.transition(core.repo.get_incident(incident_id), S.TRIAGING, reason="stale worker")

        core.workflow.run = steal_then_run
        self.assertIsNone(core.processor.process_delivery(delivery))

        self.assertEqual(core.metrics.counter_value("incident_lease_lost_total"), 1)
        self.assertEqual(core.repo.get_incident(incident_id).state, S.DETECTED)  # no stale write landed
        self.assertEqual(core.work.size(QUEUE), 1)                   # delivery left for its new owner


if __name__ == "__main__":
    unittest.main()
