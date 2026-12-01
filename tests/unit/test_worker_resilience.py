"""Worker resilience: transient database/Redis outages must not kill the worker or corrupt incidents."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from rootlens.core import RootLensCore
from rootlens.enums import ActionStatus, IncidentState as S
from rootlens.errors import ConcurrencyError, LLMTimeoutError, ToolTimeoutError
from rootlens.models import AgentRun
from rootlens.resilience import is_transient_infra_error
from rootlens.security.ratelimit import RateLimitExceeded

try:
    import redis
    import sqlalchemy  # noqa: F401
    from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

    HAVE_INFRA = True
except ImportError:  # optional extras absent: worker cannot be imported, so skip these tests
    HAVE_INFRA = False


def _db_error(message: str = "connection failed: the database system is shutting down") -> Exception:
    return OperationalError("SELECT 1", {}, Exception(message))


def _fake_core(process_all, commands: list[str] | None = None) -> SimpleNamespace:
    commands = list(commands or [])

    def dequeue(_name: str) -> str | None:
        return commands.pop(0) if commands else None

    return SimpleNamespace(
        queue=SimpleNamespace(dequeue=dequeue),
        settings=SimpleNamespace(queue=SimpleNamespace(reconcile_stale_s=30.0)),
        processor=SimpleNamespace(process_all=process_all, recover_pending=lambda: [],
                                  resume_waiting=lambda: [], reconcile=lambda **_kw: []),
        trigger_scenario=lambda _name: None,
    )


@unittest.skipUnless(HAVE_INFRA, "PostgreSQL/Redis drivers not installed")
class TransientErrorClassifier(unittest.TestCase):
    def test_connection_failures_are_transient(self):
        self.assertTrue(is_transient_infra_error(_db_error()))
        self.assertTrue(is_transient_infra_error(redis.exceptions.ConnectionError("redis down")))
        self.assertTrue(is_transient_infra_error(redis.exceptions.TimeoutError("redis slow")))

    def test_programming_and_data_errors_are_not_transient(self):
        for exc in (ValueError("bad"), KeyError("missing"), TypeError("wrong"),
                    IntegrityError("INSERT", {}, Exception("duplicate")),
                    ProgrammingError("SELECT", {}, Exception("undefined table"))):
            self.assertFalse(is_transient_infra_error(exc), msg=type(exc).__name__)

    def test_retryable_domain_errors_are_not_infrastructure_outages(self):
        for exc in (LLMTimeoutError("model timed out"), ToolTimeoutError("tool timed out"),
                    ConcurrencyError("stale version"), RateLimitExceeded("slow down")):
            self.assertFalse(is_transient_infra_error(exc), msg=type(exc).__name__)


@unittest.skipUnless(HAVE_INFRA, "PostgreSQL/Redis drivers not installed")
class WorkerRetry(unittest.TestCase):
    def setUp(self):
        from rootlens.integrations.worker import _retry_transient, run_once
        self.retry_transient, self.run_once = _retry_transient, run_once

    def test_backoff_is_exponential_jittered_and_bounded(self):
        waits, calls = [], []

        def always_down():
            calls.append(1)
            raise _db_error()

        with self.assertRaises(OperationalError):
            self.retry_transient(always_down, attempts=5, sleep=waits.append,
                                 jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(len(calls), 5)
        self.assertEqual(waits, [0.25, 0.5, 1.0, 2.0])      # capped at MAX_DELAY_S

    def test_non_transient_error_is_not_retried(self):
        calls, waits = [], []

        def programming_error():
            calls.append(1)
            raise ValueError("bug")

        with self.assertRaises(ValueError):
            self.retry_transient(programming_error, sleep=waits.append)
        self.assertEqual(len(calls), 1)
        self.assertEqual(waits, [])

    def test_postgres_offline_then_online_recovers_within_one_tick(self):
        attempts, waits = [], []

        def flaky():
            attempts.append(1)
            if len(attempts) < 3:
                raise _db_error()
            return [object()]

        done = self.run_once(_fake_core(flaky), sleep=waits.append, jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(done, 1)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(waits, [0.25, 0.5])

    def test_persistent_outage_keeps_process_alive_and_recovers_on_next_tick(self):
        down = {"value": True}

        def processor():
            if down["value"]:
                raise _db_error()
            return [object()]

        core = _fake_core(processor)
        for _ in range(2):
            self.assertEqual(self.run_once(core, sleep=lambda _s: None, jitter=lambda _lo, _hi: 1.0), 0)
        down["value"] = False
        self.assertEqual(self.run_once(core, sleep=lambda _s: None, jitter=lambda _lo, _hi: 1.0), 1)

    def test_programming_error_still_propagates_out_of_a_tick(self):
        def broken():
            raise ValueError("not an outage")

        with self.assertRaises(ValueError):
            self.run_once(_fake_core(broken), sleep=lambda _s: None)

    def test_sigterm_interrupts_backoff_without_extra_attempts(self):
        calls, stop = [], {"value": False}

        def always_down():
            calls.append(1)
            raise _db_error()

        def sleeper(_wait):
            stop["value"] = True                            # SIGTERM arrives during the backoff wait

        self.assertEqual(self.run_once(_fake_core(always_down), sleep=sleeper,
                                       stopped=lambda: stop["value"]), 0)
        self.assertEqual(len(calls), 1)

    def test_simulation_command_dequeue_is_retried(self):
        calls = []

        def dequeue(_name):
            calls.append(1)
            if len(calls) == 1:
                raise redis.exceptions.ConnectionError("redis restarting")
            return None

        core = _fake_core(lambda: [])
        core.queue.dequeue = dequeue
        self.assertEqual(self.run_once(core, sleep=lambda _s: None, jitter=lambda _lo, _hi: 1.0), 0)
        self.assertEqual(len(calls), 2)


@unittest.skipUnless(HAVE_INFRA, "PostgreSQL/Redis drivers not installed")
class ProcessorSemantics(unittest.TestCase):
    def _queued_incident(self):
        core = RootLensCore.build_simulated()
        core.trigger_scenario("redis_failure")
        return core, core.repo.list_incidents()[0]

    def test_transient_error_is_not_an_incident_failure(self):
        core, inc = self._queued_incident()
        original = core.workflow.run
        core.workflow.run = lambda _id: (_ for _ in ()).throw(_db_error())
        with self.assertRaises(OperationalError):
            core.processor.process_incident(inc.id)

        self.assertIsNone(core.kv.get(f"retries:{inc.id}"))             # no retry-counter increment
        self.assertEqual(core.dlq.size(), 0)                            # no dead letter
        self.assertEqual(core.audit.records(inc.id, "processing_error"), [])
        self.assertEqual(core.repo.get_incident(inc.id).state, S.DETECTED)

        core.workflow.run = original
        self.assertEqual(core.processor.process_incident(inc.id).state, S.RECOVERED)

    def test_domain_retryable_error_uses_the_processing_failure_path(self):
        core, inc = self._queued_incident()
        core.workflow.run = lambda _id: (_ for _ in ()).throw(LLMTimeoutError("model timed out"))

        self.assertIsNone(core.processor.process_incident(inc.id))
        self.assertEqual(int(core.kv.get(f"retries:{inc.id}") or 0), 1)
        self.assertEqual(len(core.audit.records(inc.id, "processing_error")), 1)
        self.assertEqual(core.repo.get_incident(inc.id).state, S.DETECTED)

    def test_lock_release_failure_does_not_mask_the_original_outage(self):
        core, inc = self._queued_incident()
        core.workflow.run = lambda _id: (_ for _ in ()).throw(_db_error("primary outage"))

        def failing_release(_name: str, _token: str) -> bool:
            raise _db_error("lock release outage")

        core.kv.release_lock = failing_release
        with self.assertRaises(OperationalError) as caught:
            core.processor.process_incident(inc.id)
        self.assertIn("primary outage", str(caught.exception))
        self.assertNotIn("lock release outage", str(caught.exception))


class RemediationIdempotency(unittest.TestCase):
    def test_settled_action_is_not_executed_again(self):
        core = RootLensCore.build_simulated()
        core.trigger_scenario("bad_deployment")
        core.process_pending()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.WAITING_FOR_APPROVAL)

        plan = core.repo.plans(inc.id)[-1]
        plan.actions[0].status = ActionStatus.SUCCEEDED
        core.repo.save_plan(plan)
        inc = core.sm.transition(inc, S.REMEDIATING, reason="simulate an interrupted run")

        core.workflow._remediating(inc, AgentRun("run-test", inc.id, core.rt.now()))
        self.assertEqual(core.env.action_log, [])                        # side effect not repeated
        self.assertEqual(core.repo.get_incident(inc.id).state, S.VERIFYING)


if __name__ == "__main__":
    unittest.main()
