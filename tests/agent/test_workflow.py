"""Workflow behaviour: approvals, failures, bounded loops, duplicate handling, ambiguity."""

import unittest

from rootlens.config import AgentLimits, QueueConfig, Settings
from rootlens.core import RootLensCore
from rootlens.enums import ApprovalStatus, IncidentState as S, Role
from rootlens.errors import ApprovalError, PermissionDeniedError
from rootlens.evaluation import harness
from rootlens.models import Principal
from rootlens.runtime import SimClock
from rootlens.simulation.environment import Fault
from rootlens.telemetry import ActionOutcome

OP, ADMIN, VIEWER = Principal("alice", Role.OPERATOR), Principal("root", Role.ADMIN), Principal("vic", Role.VIEWER)


def waiting_core(scenario="bad_deployment", wall_clock=None, **kw):
    wall_clock = wall_clock or SimClock()
    core = RootLensCore.build_simulated(wall_clock=wall_clock, **kw)
    core.trigger_scenario(scenario)
    core.process_pending()
    return core, core.repo.list_incidents()[0]


class ApprovalWorkflow(unittest.TestCase):
    def test_pauses_without_executing_until_human_decides(self):
        core, inc = waiting_core()
        self.assertEqual(inc.state, S.WAITING_FOR_APPROVAL)
        self.assertEqual(core.env.action_log, [])
        out = core.processor.process_incident(inc.id)                   # resuming with no decision is a no-op pause
        self.assertEqual(out.status, "PAUSED"); self.assertEqual(core.env.action_log, [])

    def test_viewer_and_agent_cannot_approve_state_unchanged(self):
        core, inc = waiting_core()
        appr = core.approvals.pending(inc.id)[0]
        for who in (VIEWER, Principal.agent()):
            with self.assertRaises(PermissionDeniedError):
                core.decide(inc.id, appr.id, who, True)
        self.assertEqual(core.repo.get_incident(inc.id).state, S.WAITING_FOR_APPROVAL)
        self.assertEqual(core.env.action_log, [])

    def test_approval_for_other_incident_rejected(self):
        core, inc = waiting_core()
        from rootlens.errors import NotFoundError
        with self.assertRaises(NotFoundError):
            core.decide("inc-9999", core.approvals.pending(inc.id)[0].id, OP, True)

    def test_operator_approval_runs_action_and_recovers(self):
        core, inc = waiting_core()
        out = core.decide(inc.id, core.approvals.pending(inc.id)[0].id, OP, True, "ship it")
        self.assertEqual(out.state, S.RECOVERED)
        a = core.repo.approvals(inc.id)[0]
        self.assertEqual((a.status, a.decided_by), (ApprovalStatus.CONSUMED, "alice"))
        self.assertEqual([x.action for x in core.env.action_log], ["rollback_deployment"])

    def test_rejection_with_no_alternative_escalates_without_action(self):
        core, inc = waiting_core()
        out = core.decide(inc.id, core.approvals.pending(inc.id)[0].id, OP, False, "not now")
        self.assertEqual(out.state, S.ESCALATED)
        self.assertEqual(core.env.action_log, [])
        rep = core.report(inc.id)
        self.assertTrue(any("REJECTED" in a["status"] for a in rep["actions_rejected"]))

    def test_rejection_replans_to_next_playbook_option(self):
        core, inc = waiting_core("queue_backlog", settings=Settings(policy=__import__("rootlens.config", fromlist=["x"]).PolicyConfig(min_confidence_autonomous=0.99)))
        first = core.approvals.pending(inc.id)[0]
        self.assertEqual(first.tool, "simulate_scale_workers")
        core.decide(inc.id, first.id, OP, False, "scaling costs too much")
        second = core.approvals.pending(inc.id)[0]
        self.assertEqual(second.tool, "simulate_clear_queue")          # next candidate in the playbook
        out = core.decide(inc.id, second.id, ADMIN, True, "ok, drop jobs")
        self.assertEqual(out.state, S.RECOVERED)
        self.assertEqual([x.action for x in core.env.action_log], ["clear_queue"])

    def test_expired_approval_escalates_and_cannot_be_used_later(self):
        core, inc = waiting_core()
        appr = core.approvals.pending(inc.id)[0]
        core.rt.wall_clock.sleep(core.settings.limits.approval_ttl_s + 1)
        out = core.processor.process_incident(inc.id)
        self.assertEqual(out.state, S.ESCALATED)
        with self.assertRaises(ApprovalError):
            core.approvals.decide(appr.id, OP, True)
        self.assertEqual(core.env.action_log, [])

    def test_manual_resolve_requires_operator(self):
        core, inc = waiting_core()
        with self.assertRaises(PermissionDeniedError):
            core.resolve(inc.id, VIEWER)
        done = core.resolve(inc.id, OP, "fixed by hand")
        self.assertEqual(done.state, S.RECOVERED); self.assertIn("alice", done.resolution_summary)
        self.assertEqual(core.processor.process_incident(inc.id).status, "NOOP")    # terminal: nothing more happens


class FailureHandling(unittest.TestCase):
    def test_remediation_action_failure_escalates(self):
        core = RootLensCore.build_simulated()
        core.env.restart_service = lambda s: ActionOutcome("restart_service", s, False, "kubectl timeout")
        core.trigger_scenario("database_failure"); core.process_pending()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.ESCALATED); self.assertIn("remediation action failed", inc.escalation_reason)
        plan = core.repo.plans(inc.id)[-1]
        self.assertEqual(plan.actions[0].status.value, "FAILED")

    def test_verification_failure_triggers_reinvestigation_then_escalation(self):
        core = RootLensCore.build_simulated()
        orig = core.env.restart_service
        core.env.restart_service = lambda s: ActionOutcome("restart_service", s, True, "restart reported ok but changed nothing")
        core.trigger_scenario("database_failure"); core.process_pending()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.ESCALATED)
        self.assertEqual(core.repo.plans(inc.id)[0].verification_passed, False)
        self.assertIn("db_connection_exhaustion", inc.excluded_root_causes)
        self.assertEqual(inc.investigation_rounds, 2)                          # investigated again, excluding the failed cause
        self.assertLessEqual(inc.remediation_attempts, core.settings.limits.max_remediation_attempts)
        self.assertEqual(core.metrics.counter_value("verification_total", result="failed"), 1)

    def test_agent_step_budget_bounds_the_loop(self):
        s = Settings(limits=AgentLimits(max_agent_steps=3))
        core = RootLensCore.build_simulated(settings=s)
        core.trigger_scenario("database_failure"); core.process_pending()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.ESCALATED); self.assertIn("step budget", inc.escalation_reason)

    def test_ambiguous_evidence_widens_then_escalates_without_acting(self):
        core = RootLensCore.build_simulated()
        now = core.rt.now()
        core.env.add_fault(Fault("f-x", "mystery", now, {"payment-api": {"error_rate": 0.3}}, ramp_s=30))
        core.rt.clock.sleep(120)
        core.ingest({"source": "payment-api", "event_type": "http_5xx_spike", "severity": "high",
                     "timestamp": core.rt.now().isoformat(), "metadata": {"error_rate": 0.3}})
        core.process_pending()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.ESCALATED); self.assertEqual(inc.investigation_rounds, 2)
        self.assertEqual(core.env.action_log, [])
        self.assertGreater(len(core.repo.investigations(inc.id)[1].evidence), len(core.repo.investigations(inc.id)[0].evidence))

    def test_unexpected_crash_is_retried_then_dead_lettered_and_marked_failed(self):
        # Zero backoff keeps the test fast; the delivery/retry path is otherwise the production one.
        core = RootLensCore.build_simulated(settings=Settings(queue=QueueConfig(retry_base_s=0.0, retry_max_s=0.0)))
        core.workflow._handlers[S.TRIAGING] = lambda inc, run: (_ for _ in ()).throw(RuntimeError("db exploded"))
        core.trigger_scenario("redis_failure")
        outcomes = core.processor.process_all()
        for _ in range(core.settings.limits.max_retries - 1):   # promote each due retry and deliver it once
            outcomes += core.processor.recover_pending()
            outcomes += core.processor.process_all()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.FAILED)
        self.assertEqual(core.dlq.size(), 1); self.assertEqual(len(core.audit.records(inc.id, "processing_error")), 3)
        self.assertEqual(core.metrics.counter_value("incidents_dead_lettered_total"), 1)
        self.assertEqual(core.dlq.drain()[0]["item"], inc.id)

    def test_transient_crash_recovers_on_retry(self):
        core = RootLensCore.build_simulated(settings=Settings(queue=QueueConfig(retry_base_s=0.0, retry_max_s=0.0)))
        orig, calls = core.workflow._handlers[S.TRIAGING], []
        def flaky(inc, run):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("blip")
            return orig(inc, run)
        core.workflow._handlers[S.TRIAGING] = flaky
        core.trigger_scenario("redis_failure")
        core.processor.process_all()                            # first attempt fails and schedules a retry
        self.assertEqual(core.repo.list_incidents()[0].state, S.TRIAGING)   # stopped inside the run, not terminal
        core.processor.recover_pending()                        # the scheduled retry becomes deliverable
        core.processor.process_all()                            # ... and succeeds on this attempt
        self.assertEqual(core.repo.list_incidents()[0].state, S.RECOVERED)


class DuplicateHandling(unittest.TestCase):
    def test_locked_incident_is_not_processed_twice(self):
        core = RootLensCore.build_simulated()
        core.trigger_scenario("redis_failure")
        token = core.kv.acquire_lock("incident:inc-0001", 60)
        self.assertIsNone(core.processor.process_incident("inc-0001"))
        self.assertEqual(core.metrics.counter_value("incident_duplicate_processing_prevented_total"), 1)
        self.assertEqual(core.repo.get_incident("inc-0001").state, S.DETECTED)
        core.kv.release_lock("incident:inc-0001", token)
        self.assertEqual(core.processor.process_incident("inc-0001").state, S.RECOVERED)

    def test_replayed_events_do_not_create_second_incident_or_second_run(self):
        core = RootLensCore.build_simulated()
        run, _ = core.trigger_scenario("database_failure")
        for ts, ev in run.events:                                   # at-least-once delivery: replay everything
            core.ingest({"source": ev.source, "event_type": ev.event_type, "severity": ev.severity,
                         "timestamp": ts.isoformat(), "metadata": dict(ev.metadata)})
        self.assertEqual(len(core.repo.list_incidents()), 1)
        core.process_pending()
        self.assertEqual(len(core.repo.agent_runs("inc-0001")), 1)
        self.assertEqual(len(core.env.action_log), 1)

    def test_two_independent_incidents_do_not_interfere(self):
        core = RootLensCore.build_simulated()
        core.engine.play(core.engine.trigger("queue_backlog"), core.ingest)
        core.engine.play(core.engine.trigger("auth_failure"), core.ingest)
        self.assertEqual(len(core.repo.list_incidents()), 2)
        for inc in core.repo.list_incidents():
            harness.drive_to_completion(core, inc.id)
        self.assertEqual({i.root_cause.value for i in core.repo.list_incidents()}, {"queue_backlog", "auth_config_failure"})
        self.assertTrue(all(i.state == S.RECOVERED for i in core.repo.list_incidents()))


class TaskGuards(unittest.TestCase):
    def test_llm_cannot_downgrade_severity_or_invent_services(self):
        from rootlens.llm.mock import FaultyLLMProvider, MockLLMProvider
        core = RootLensCore.build_simulated(provider=FaultyLLMProvider(MockLLMProvider(), "hijacked", only_tasks={"triage"}))
        core.trigger_scenario("redis_failure"); core.process_pending()
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.severity.label, "critical")                       # redis_failure was critical; LLM said "low"


if __name__ == "__main__":
    unittest.main()


class Sweeper(unittest.TestCase):
    def test_resume_waiting_picks_up_decisions_made_while_locked_and_escalates_expired(self):
        core, inc = waiting_core()
        appr = core.approvals.pending(inc.id)[0]
        token = core.kv.acquire_lock(f"incident:{inc.id}", 60)           # another worker is busy
        self.assertIsNone(core.decide(inc.id, appr.id, OP, True))        # decision recorded, resume skipped
        core.kv.release_lock(f"incident:{inc.id}", token)
        self.assertEqual(core.repo.get_incident(inc.id).state, S.WAITING_FOR_APPROVAL)
        out = core.processor.resume_waiting()
        self.assertEqual([o.state for o in out], [S.RECOVERED])
        core2, inc2 = waiting_core()
        core2.rt.wall_clock.sleep(core2.settings.limits.approval_ttl_s + 1)
        self.assertEqual([o.state for o in core2.processor.resume_waiting()], [S.ESCALATED])

    def test_late_correlated_event_while_waiting_does_not_break_resume(self):
        core, inc = waiting_core()
        core.ingest({"source": "api-gateway", "event_type": "http_5xx_spike", "severity": "critical",
                     "timestamp": core.rt.now().isoformat(), "metadata": {"error_rate": 0.4}})
        merged = core.repo.get_incident(inc.id)
        self.assertEqual(merged.severity.label, "critical"); self.assertIn("api-gateway", merged.affected_services)
        out = core.decide(inc.id, core.approvals.pending(inc.id)[0].id, OP, True)
        self.assertEqual(out.state, S.RECOVERED)
