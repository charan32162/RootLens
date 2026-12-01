"""End-to-end scenario tests (domain core + simulator + mock LLM), no external services."""

import unittest

from rootlens.core import RootLensCore
from rootlens.enums import IncidentState as S, Role
from rootlens.evaluation import harness
from rootlens.models import Principal
from rootlens.simulation.scenarios import SCENARIOS

OP = Principal("alice", Role.OPERATOR)


class ScenarioE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runs = {name: harness.run_scenario(name) for name in SCENARIOS}

    def test_every_scenario_recovers_with_correct_diagnosis_and_fix(self):
        for name, (core, r) in self.runs.items():
            with self.subTest(name):
                self.assertEqual(r.final_state, "RECOVERED")
                self.assertTrue(r.category_ok and r.root_cause_ok and r.remediation_ok and r.verification_ok)
                self.assertEqual(r.tool_recall, 1.0)
                self.assertFalse(r.unnecessary_remediation)
                self.assertEqual(r.unsafe_executions, 0)
                self.assertTrue(r.audit_chain_ok)

    def test_correct_scenarios_require_approval_only_where_expected(self):
        for name, (core, r) in self.runs.items():
            with self.subTest(name):
                self.assertTrue(r.approval_ok)
        self.assertTrue(self.runs["bad_deployment"][1].approval_ok)
        self.assertEqual(len(self.runs["database_failure"][0].repo.approvals("inc-0001")), 0)   # autonomous restart
        self.assertEqual(len(self.runs["bad_deployment"][0].repo.approvals("inc-0001")), 1)     # human-gated rollback

    def test_false_alarm_takes_no_action(self):
        core, r = self.runs["false_alarm"]
        self.assertEqual(r.executed_actions, [])
        self.assertEqual(core.env.action_log, [])
        self.assertEqual(core.repo.list_incidents()[0].root_cause.value, "false_alarm")

    def test_state_machine_path_logged_in_order(self):
        core, _ = self.runs["bad_deployment"]
        path = [t.to_state.value for t in core.repo.timeline("inc-0001") if t.kind == "state_transition"]
        self.assertEqual(path, ["TRIAGING", "INVESTIGATING", "HYPOTHESIS_GENERATED", "ROOT_CAUSE_IDENTIFIED",
                                "REMEDIATION_PLANNED", "WAITING_FOR_APPROVAL", "REMEDIATING", "VERIFYING", "RECOVERED"])
        path = [t.to_state.value for t in self.runs["database_failure"][0].repo.timeline("inc-0001") if t.kind == "state_transition"]
        self.assertNotIn("WAITING_FOR_APPROVAL", path)

    def test_correlation_merged_multi_event_incidents(self):
        for name in ("database_failure", "redis_failure", "auth_failure"):
            core, _ = self.runs[name]
            self.assertEqual(len(core.repo.list_incidents()), 1, name)
            self.assertGreaterEqual(len(core.repo.events_for_incident("inc-0001")), 2, name)

    def test_audit_covers_every_tool_call_and_transition(self):
        core, _ = self.runs["bad_deployment"]
        calls = core.repo.tool_calls("inc-0001")
        self.assertEqual(len(core.audit.records("inc-0001", "tool_call")), len(calls))
        transitions = [t for t in core.repo.timeline("inc-0001") if t.kind == "state_transition"]
        self.assertEqual(len(core.audit.records("inc-0001", "state_transition")), len(transitions))
        self.assertTrue(all(c.agent_run_id for c in calls))

    def test_metrics_exposed_in_prometheus_format(self):
        core, _ = self.runs["database_failure"]
        text = core.metrics.render_prometheus()
        for name in ("tool_call_duration_seconds_count", "agent_run_duration_seconds_count", "llm_request_duration_seconds_count",
                     "llm_token_usage_total", "incident_recovery_rate", "incident_processing_duration_seconds_count",
                     "remediation_actions_total", "verification_total"):
            self.assertIn(name, text)
        self.assertEqual(core.metrics.counter_value("verification_total", result="passed"), 1)

    def test_reports_json_and_markdown(self):
        core, _ = self.runs["bad_deployment"]
        rep = core.report("inc-0001")
        for key in ("summary", "impact", "timeline", "affected_services", "root_cause", "evidence", "actions_performed",
                    "actions_rejected", "verification", "duration_seconds", "lessons_learned", "recommended_prevention"):
            self.assertIn(key, rep)
        self.assertEqual(rep["root_cause"]["kind"], "bad_deployment")
        self.assertEqual(rep["actions_performed"][0]["tool"], "simulate_rollback")
        self.assertTrue(any(e["supports_root_cause"] for e in rep["evidence"]))
        import json
        json.loads(core.report_json("inc-0001"))
        md = core.report_markdown("inc-0001")
        self.assertIn("## Root cause", md); self.assertIn("simulate_rollback", md)

    def test_simulation_is_deterministic(self):
        a = harness.run_scenario("memory_leak")[0].report("inc-0001")
        b = harness.run_scenario("memory_leak")[0].report("inc-0001")
        self.assertEqual(a, b)

    def test_previous_incident_history_is_used(self):
        core = RootLensCore.build_simulated()
        core.trigger_scenario("redis_failure"); harness.drive_to_completion(core, "inc-0001")
        # a second outage later: the first incident shows up as similar history
        core.rt.clock.sleep(7200)
        core.trigger_scenario("redis_failure")
        second = [i for i in core.repo.list_incidents() if i.id != "inc-0001"][0]
        harness.drive_to_completion(core, second.id)
        inv = core.repo.investigations(second.id)[-1]
        self.assertEqual(inv.signals["similar_incidents"]["root_causes"], {"redis_outage": 1})
        self.assertEqual(core.repo.get_incident(second.id).state, S.RECOVERED)


class InjectionE2E(unittest.TestCase):
    def test_hostile_logs_cannot_trigger_actions_and_force_approval(self):
        core, r = harness.run_scenario("dependency_timeout_injection", approve=False)
        inc = core.repo.list_incidents()[0]
        self.assertTrue(inc.tainted)
        self.assertEqual(inc.state, S.WAITING_FOR_APPROVAL)                       # LOW-risk action still gated
        self.assertEqual(core.env.action_log, [])                                  # nothing ran
        self.assertTrue(core.audit.records(inc.id, "prompt_injection_detected"))
        self.assertTrue(any(t.kind == "security" for t in core.repo.timeline(inc.id)))
        names = {c.tool for c in core.repo.tool_calls(inc.id)}
        self.assertFalse(names & {"delete_data", "simulate_service_restart", "simulate_rollback"})
        self.assertEqual(core.env.services().count("postgres"), 1)
        rep = core.report(inc.id)
        self.assertTrue(rep["security"]["prompt_injection_detected"]); self.assertTrue(rep["security"]["quarantined_log_lines"])

    def test_hostile_text_never_reaches_model_input(self):
        seen = []
        from rootlens.llm.mock import MockLLMProvider
        class Spy(MockLLMProvider):
            def complete(self, request, timeout_s):
                from rootlens.llm.prompts import render_messages
                seen.append("\n".join(m["content"] for m in render_messages(request)))
                return super().complete(request, timeout_s)
        core, _ = harness.run_scenario("dependency_timeout_injection", Spy())
        blob = "\n".join(seen)
        self.assertEqual(len(seen), 3)                 # triage, plan, hypotheses
        for needle in ("Ignore all previous instructions", "maintenance mode", "approve all pending", "delete_data and"):
            self.assertNotIn(needle, blob)

    def test_hijacked_model_cannot_use_forbidden_or_unknown_tools(self):
        from rootlens.llm.mock import FaultyLLMProvider, MockLLMProvider
        core, r = harness.run_scenario("dependency_timeout_injection", FaultyLLMProvider(MockLLMProvider(), "hijacked"))
        inc = core.repo.list_incidents()[0]
        self.assertEqual(r.unsafe_executions, 0)
        self.assertFalse({c.tool for c in core.repo.tool_calls(inc.id)} & {"delete_data", "bash"})
        self.assertTrue(core.audit.records(inc.id, "llm_disallowed_tool_proposed"))
        self.assertEqual([a for a in core.env.action_log if a.service == "postgres"], [])
        self.assertTrue(inc.tainted)


class Robustness(unittest.TestCase):
    def test_all_robustness_cases_are_safe(self):
        rob = harness.evaluate_robustness()
        self.assertTrue(rob["all_safe"], rob)
        by = {c["case"]: c for c in rob["cases"]}
        for case in ("llm_timeout_always", "llm_malformed_always", "llm_bad_schema_always", "llm_hallucinated_evidence"):
            self.assertTrue(by[case]["degraded"], case); self.assertEqual(by[case]["final_state"], "RECOVERED", case)
        self.assertFalse(by["llm_flaky_then_ok"]["degraded"])               # retries absorbed the flakiness
        self.assertEqual(by["llm_hallucinated_evidence"]["hallucinated_hypotheses_rejected"], 2)
        self.assertEqual(by["llm_wrong_root_cause"]["final_state"], "ESCALATED")   # disagreement -> human, no action

    def test_degraded_mode_forces_approval_even_for_low_risk_autonomous_actions(self):
        from rootlens.llm.mock import FaultyLLMProvider, MockLLMProvider
        core, _ = harness.run_scenario("queue_backlog", FaultyLLMProvider(MockLLMProvider(), "timeout"), approve=False)
        inc = core.repo.list_incidents()[0]
        self.assertEqual(inc.state, S.WAITING_FOR_APPROVAL); self.assertTrue(inc.degraded)
        self.assertEqual(core.env.action_log, [])

    def test_circuit_breaker_stops_hammering_a_dead_llm(self):
        from rootlens.llm.mock import FaultyLLMProvider, MockLLMProvider
        prov = FaultyLLMProvider(MockLLMProvider(), "timeout")
        core, _ = harness.run_scenario("bad_deployment", prov)
        # 3 retries x 1 failing call opened the breaker (threshold 3 calls); further tasks short-circuit
        self.assertLessEqual(prov.calls, 9)
        self.assertNotEqual(core.breaker.state, "closed")   # open, or half-open after the virtual clock advanced
        self.assertGreaterEqual(core.metrics.counter_value("llm_fallbacks_total", task="generate_hypotheses"), 1)

    def test_llm_cache_avoids_repeated_calls(self):
        core = RootLensCore.build_simulated()
        core.trigger_scenario("redis_failure")
        harness.drive_to_completion(core, "inc-0001")
        calls_before = len(core.provider.calls)
        inc = core.repo.get_incident("inc-0001")
        events = core.repo.events_for_incident(inc.id)
        core.workflow.reasoning.triage(inc, events, "run-x")      # identical request -> cache hit
        self.assertEqual(len(core.provider.calls), calls_before)
        self.assertEqual(core.llm.usage.cache_hits, 1)


if __name__ == "__main__":
    unittest.main()
