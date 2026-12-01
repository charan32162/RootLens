import unittest

from rootlens.errors import NotFoundError
from rootlens.runtime import SimClock
from rootlens.simulation.environment import Fault, FixRule, SimulationEnvironment
from rootlens.simulation.scenarios import SCENARIOS, SimulationEngine


def env_at(clock=None):
    c = clock or SimClock()
    return c, SimulationEnvironment(c)


class EnvironmentTests(unittest.TestCase):
    def test_baseline_is_healthy_and_noise_is_deterministic(self):
        c, e = env_at(); c2, e2 = env_at()
        for s in e.services():
            self.assertTrue(e.snapshot(s).healthy, s)
            self.assertEqual(e.snapshot(s).metrics, e2.snapshot(s).metrics)

    def test_headline_numbers_from_the_spec(self):
        c, e = env_at(); eng = SimulationEngine(e, c)
        run = eng.trigger("database_failure"); eng.play(run, lambda ev: None)
        pay, pg = e.snapshot("payment-api").metrics, e.snapshot("postgres").metrics
        self.assertGreater(pay["error_rate"], 0.35); self.assertGreater(pay["p95_latency_ms"], 4000)
        self.assertGreaterEqual(pg["db_connections"], 95); self.assertEqual(e.baseline("payment-api")["db_connections"], 30)

    def test_ramp_and_recovery_curve(self):
        c, e = env_at()
        e.add_fault(Fault("f", "x", c.now(), {"payment-api": {"error_rate": 0.4}}, ramp_s=100, recover_s=60,
                          fix_rules=(FixRule("restart", "payment-api"),)))
        c.advance(50); mid = e.snapshot("payment-api").metrics["error_rate"]
        c.advance(100); full = e.snapshot("payment-api").metrics["error_rate"]
        e.restart_service("payment-api"); c.advance(30); half = e.snapshot("payment-api").metrics["error_rate"]
        c.advance(60); gone = e.snapshot("payment-api").metrics["error_rate"]
        self.assertLess(mid, full); self.assertGreater(half, gone); self.assertLess(gone, 0.02)

    def test_series_window_and_validation(self):
        c, e = env_at(); c.advance(600)
        s = e.metric_series("payment-api", "cpu_pct", 300)
        self.assertEqual(len(s.points), 11); self.assertEqual(s.points[-1].timestamp, c.now())
        with self.assertRaises(NotFoundError): e.metric_series("payment-api", "bogus", 60)
        with self.assertRaises(NotFoundError): e.snapshot("ghost")

    def test_logs_only_when_fault_active_and_include_injection(self):
        c, e = env_at(); eng = SimulationEngine(e, c)
        self.assertTrue(all(l.level == "INFO" for l in e.logs("payment-api", 600)))
        run = eng.trigger("dependency_timeout_injection"); eng.play(run, lambda ev: None)
        levels = {l.level for l in e.logs("payment-api", 300)}
        self.assertEqual(levels, {"INFO", "ERROR", "WARN"})
        self.assertEqual(len(e.logs("payment-api", 3600, limit=5)), 5)

    def test_actions_and_their_failure_modes(self):
        c, e = env_at()
        self.assertFalse(e.rollback_deployment("payment-api").success)            # nothing to roll back to
        e.deploy("payment-api", "9.9.9"); self.assertTrue(e.rollback_deployment("payment-api").success)
        self.assertEqual(e.snapshot("payment-api").version, "2.3.0")
        self.assertFalse(e.scale_workers("postgres", 3).success)                   # not scalable
        self.assertFalse(e.scale_workers("notification-worker", 0).success)
        self.assertTrue(e.scale_workers("notification-worker", 4).success)
        self.assertFalse(e.clear_queue("payment-api").success)                     # no queue
        self.assertTrue(e.clear_queue("notification-worker").success)
        self.assertFalse(e.disable_feature_flag("payment-api", "nope").success)
        self.assertTrue(e.disable_feature_flag("payment-api", "new_checkout").success)
        self.assertTrue(e.rotate_config("auth-service").success)
        for fn in (e.restart_service, e.rotate_config, e.rollback_deployment):
            with self.assertRaises(NotFoundError): fn("ghost")
        self.assertEqual(len(e.action_log), 10)

    def test_scale_below_threshold_does_not_clear_fault(self):
        c, e = env_at(); eng = SimulationEngine(e, c)
        eng.play(eng.trigger("queue_backlog"), lambda ev: None)
        e.scale_workers("notification-worker", 3); c.advance(120)
        self.assertFalse(e.snapshot("notification-worker").healthy)                # needs >= 6
        e.scale_workers("notification-worker", 6); c.advance(120)
        self.assertTrue(e.snapshot("notification-worker").healthy)

    def test_wrong_fix_does_not_help(self):
        c, e = env_at(); eng = SimulationEngine(e, c)
        eng.play(eng.trigger("bad_deployment"), lambda ev: None)
        e.restart_service("payment-api"); c.advance(300)
        self.assertFalse(e.snapshot("payment-api").healthy)                         # restart does not fix a bad release
        e.rollback_deployment("payment-api"); c.advance(120)
        self.assertTrue(e.snapshot("payment-api").healthy)

    def test_false_alarm_resolves_by_itself(self):
        c, e = env_at(); eng = SimulationEngine(e, c)
        run = eng.trigger("false_alarm"); c.advance(40)
        self.assertGreater(e.snapshot("payment-api").metrics["p95_latency_ms"], 800)
        c.advance(200); self.assertTrue(e.snapshot("payment-api").healthy); self.assertEqual(e.active_faults(), [])


class ScenarioEngineTests(unittest.TestCase):
    def test_catalog_and_aliases(self):
        self.assertGreaterEqual(len(SCENARIOS), 9)
        for must in ("database_failure", "bad_deployment", "redis_failure", "memory_leak", "queue_backlog",
                     "dependency_timeout", "auth_failure", "false_alarm"):
            self.assertIn(must, SCENARIOS)
        c, e = env_at(); eng = SimulationEngine(e, c)
        self.assertEqual(eng.trigger("bad-deployment").spec.name, "bad_deployment")
        with self.assertRaises(NotFoundError): eng.trigger("meteor_strike")

    def test_every_scenario_degrades_then_events_are_time_ordered(self):
        for name, spec in SCENARIOS.items():
            c, e = env_at(); eng = SimulationEngine(e, c); stamps = []
            run = eng.trigger(name); eng.play(run, lambda ev: stamps.append(ev["timestamp"]))
            self.assertEqual(stamps, sorted(stamps), name)
            self.assertEqual(len(stamps), len(spec.events))
            if name != "false_alarm":
                self.assertTrue([s for s in e.services() if not e.snapshot(s).healthy], name)
            self.assertTrue(spec.truth.expected_tools, name)

    def test_reproducible_across_runs(self):
        def snap():
            c, e = env_at(); eng = SimulationEngine(e, c); eng.play(eng.trigger("memory_leak"), lambda ev: None)
            return {s: e.snapshot(s).metrics for s in e.services()}, [l.message for l in e.logs("notification-worker", 600)]
        self.assertEqual(snap(), snap())


if __name__ == "__main__":
    unittest.main()
