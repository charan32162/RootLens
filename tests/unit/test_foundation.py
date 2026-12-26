import threading
import unittest
from datetime import timedelta

from tests.helpers import make_stack
from rootlens.audit import verify_chain
from rootlens.config import Settings
from rootlens.enums import IncidentState as S
from rootlens.errors import (CircuitOpenError, ConcurrencyError, InvalidTransitionError, LLMTimeoutError,
                               ValidationError)
from rootlens.graph import DependencyGraph, default_topology
from rootlens.redaction import redact, redact_text
from rootlens.resilience import CircuitBreaker, DeadLetterQueue, retry
from rootlens.state_machine import ALLOWED, TERMINAL


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.s = make_stack()
        res = self.s.ingestion.ingest(self.s.event())
        self.inc = self.s.repo.get_incident(res.incident_id)

    def test_valid_path_logs_timeline_and_audit(self):
        for target in (S.TRIAGING, S.INVESTIGATING, S.HYPOTHESIS_GENERATED, S.ROOT_CAUSE_IDENTIFIED):
            self.s.sm.transition(self.inc, target, reason="test")
        tl = [t for t in self.s.repo.timeline(self.inc.id) if t.kind == "state_transition"]
        self.assertEqual(len(tl), 4)
        self.assertEqual(self.s.repo.get_incident(self.inc.id).state, S.ROOT_CAUSE_IDENTIFIED)
        self.assertEqual(len(self.s.audit.records(self.inc.id, "state_transition")), 4)

    def test_invalid_transition_rejected_and_audited(self):
        with self.assertRaises(InvalidTransitionError):
            self.s.sm.transition(self.inc, S.RECOVERED, reason="skip everything")
        self.assertEqual(self.s.repo.get_incident(self.inc.id).state, S.DETECTED)
        self.assertEqual(self.s.audit.records(self.inc.id, "state_transition")[-1]["outcome"], "rejected")

    def test_terminal_states_have_no_exits_for_agent(self):
        for t in TERMINAL:
            self.assertEqual(ALLOWED[t], frozenset())
        inc = self.inc
        self.s.sm.transition(inc, S.ESCALATED, reason="x")
        with self.assertRaises(InvalidTransitionError):
            self.s.sm.transition(inc, S.TRIAGING, reason="zombie")

    def test_self_transition_rejected(self):
        with self.assertRaises(InvalidTransitionError):
            self.s.sm.transition(self.inc, S.DETECTED, reason="noop")

    def test_human_manual_resolve_only_with_human_flag(self):
        self.s.sm.transition(self.inc, S.ESCALATED, reason="x")
        with self.assertRaises(InvalidTransitionError):
            self.s.sm.transition(self.inc, S.RECOVERED, reason="agent tries")
        self.s.sm.transition(self.inc, S.RECOVERED, reason="fixed by hand", actor="alice", human=True)
        self.assertEqual(self.s.repo.get_incident(self.inc.id).state, S.RECOVERED)

    def test_every_non_terminal_state_can_reach_a_terminal_state(self):
        for state in S:
            seen, frontier = {state}, [state]
            while frontier:
                for nxt in ALLOWED[frontier.pop()]:
                    if nxt not in seen:
                        seen.add(nxt); frontier.append(nxt)
            self.assertTrue(seen & TERMINAL, state)

    def test_stale_write_detected(self):
        a = self.s.repo.get_incident(self.inc.id)
        b = self.s.repo.get_incident(self.inc.id)
        self.s.sm.transition(a, S.TRIAGING, reason="a wins")
        with self.assertRaises(ConcurrencyError):
            self.s.sm.transition(b, S.TRIAGING, reason="b is stale")


class GraphTests(unittest.TestCase):
    def test_dependents_and_dependencies(self):
        g = default_topology()
        self.assertEqual(g.dependents("postgres"), {"payment-api", "auth-service", "api-gateway", "frontend"})
        self.assertEqual(g.dependencies("payment-api"), {"postgres", "redis"})
        self.assertEqual(g.dependents("redis"), {"payment-api", "notification-worker", "api-gateway", "frontend"})

    def test_distance_and_affinity(self):
        g = default_topology()
        self.assertEqual(g.distance("payment-api", "postgres"), 1)
        self.assertIsNone(g.distance("payment-api", "ghost"))
        self.assertEqual(g.affinity("payment-api", "payment-api"), 1.0)
        self.assertEqual(g.affinity("payment-api", "ghost"), 0.0)

    def test_cycles_and_self_dependency(self):
        g = DependencyGraph([("a", "b"), ("b", "a")])
        self.assertEqual(g.dependencies("a"), {"b"})   # terminates, excludes self
        with self.assertRaises(ValueError):
            g.add_dependency("a", "a")


class AuditTests(unittest.TestCase):
    def test_chain_valid_then_tamper_detected(self):
        s = make_stack()
        for i in range(5):
            s.audit.record(actor="t", action=f"a{i}", outcome="ok", details={"i": i})
        recs = s.sink.all()
        self.assertTrue(verify_chain(recs))
        recs[2]["details"]["i"] = 999
        self.assertFalse(verify_chain(recs))
        self.assertFalse(verify_chain(recs[:1] + recs[2:]))  # deletion detected

    def test_secrets_redacted_in_audit(self):
        s = make_stack()
        rec = s.audit.record(actor="t", action="a", outcome="ok",
                             details={"api_key": "sk-abcdefghijklmnopqrstuv", "note": "password=hunter2 ok"})
        self.assertNotIn("sk-abc", str(rec)); self.assertNotIn("hunter2", str(rec))


class RedactionTests(unittest.TestCase):
    def test_patterns(self):
        self.assertNotIn("eyJ", redact_text("tok eyJhbGciOiJI.eyJzdWIiOiIx.abcdefghijk"))
        self.assertNotIn("s3cr3t", redact_text("postgresql://user:s3cr3t@db/x"))
        self.assertEqual(redact({"password": "x", "flag": True, "nested": {"token": 5}})["nested"]["token"], "[REDACTED]")
        self.assertIs(redact({"credential_changed": True})["credential_changed"], True)


class ResilienceTests(unittest.TestCase):
    def test_retry_backoff_schedule(self):
        waits, calls = [], []
        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise LLMTimeoutError("t")
            return "ok"
        self.assertEqual(retry(flaky, attempts=4, sleep=waits.append, base_delay_s=1, factor=2), "ok")
        self.assertEqual(waits, [1, 2])

    def test_non_retryable_not_retried_and_exhaustion_raises(self):
        n = []
        with self.assertRaises(ValidationError):
            retry(lambda: (n.append(1), (_ for _ in ()).throw(ValidationError("bad")))[1], attempts=5, sleep=lambda s: None)
        self.assertEqual(len(n), 1)
        with self.assertRaises(LLMTimeoutError):
            retry(lambda: (_ for _ in ()).throw(LLMTimeoutError("t")), attempts=2, sleep=lambda s: None)

    def test_circuit_breaker_opens_and_half_opens(self):
        s = make_stack()
        cb = CircuitBreaker(s.clock, failure_threshold=2, reset_timeout_s=30)
        boom = lambda: (_ for _ in ()).throw(LLMTimeoutError("x"))
        for _ in range(2):
            with self.assertRaises(LLMTimeoutError):
                cb.call(boom)
        self.assertEqual(cb.state, "open")
        with self.assertRaises(CircuitOpenError):
            cb.call(lambda: 1)
        s.clock.advance(31)
        self.assertEqual(cb.state, "half_open")
        with self.assertRaises(LLMTimeoutError):   # failed probe re-opens immediately
            cb.call(boom)
        self.assertEqual(cb.state, "open")
        s.clock.advance(31)
        self.assertEqual(cb.call(lambda: 7), 7)
        self.assertEqual(cb.state, "closed")

    def test_dead_letter_queue(self):
        s = make_stack()
        dlq = DeadLetterQueue(s.queue)
        dlq.push("inc-1", "boom", 3, s.clock.now())
        self.assertEqual(dlq.size(), 1)
        self.assertEqual(dlq.drain()[0]["reason"], "boom")


class AdapterTests(unittest.TestCase):
    def test_kv_ttl_nx_locks(self):
        s = make_stack()
        self.assertTrue(s.kv.set_nx("k", "1", 10)); self.assertFalse(s.kv.set_nx("k", "2", 10))
        s.clock.advance(11); self.assertIsNone(s.kv.get("k")); self.assertTrue(s.kv.set_nx("k", "3", 10))
        tok = s.kv.acquire_lock("l", 5)
        self.assertIsNone(s.kv.acquire_lock("l", 5)); self.assertFalse(s.kv.release_lock("l", "wrong"))
        self.assertTrue(s.kv.release_lock("l", tok)); self.assertIsNotNone(s.kv.acquire_lock("l", 5))
        self.assertEqual([s.kv.incr("c", 60) for _ in range(3)], [1, 2, 3])

    def test_repo_returns_copies(self):
        s = make_stack()
        res = s.ingestion.ingest(s.event())
        inc = s.repo.get_incident(res.incident_id)
        inc.title = "mutated locally"
        self.assertNotEqual(s.repo.get_incident(res.incident_id).title, "mutated locally")


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.s = make_stack()

    def test_create_enqueue_and_timeline(self):
        r = self.s.ingestion.ingest(self.s.event())
        self.assertEqual(r.status, "created")
        self.assertEqual(self.s.queue.size("incidents"), 1)
        self.assertEqual(self.s.repo.get_incident(r.incident_id).state, S.DETECTED)
        self.assertEqual(self.s.metrics.counter_value("incidents_created_total"), 1)

    def test_duplicate_event_is_idempotent(self):
        ev = self.s.event()
        a = self.s.ingestion.ingest(ev); b = self.s.ingestion.ingest(dict(ev))
        self.assertEqual((a.status, b.status), ("created", "duplicate"))
        self.assertEqual(b.incident_id, a.incident_id)
        self.assertEqual(len(self.s.repo.list_incidents()), 1)
        self.assertEqual(self.s.queue.size("incidents"), 1)

    def test_explicit_event_id_dedupes_even_if_payload_differs(self):
        a = self.s.ingestion.ingest({**self.s.event(), "event_id": "abc"})
        b = self.s.ingestion.ingest({**self.s.event(offset_s=-1), "event_id": "abc"})
        self.assertEqual(b.status, "duplicate"); self.assertEqual(a.incident_id, b.incident_id)

    def test_duplicate_event_key_is_rejected_even_after_the_redis_cache_expires(self):
        # event_key is the durable idempotency key (UNIQUE in the store). ROOTLENS dedupe_ttl_s only
        # bounds the Redis fast path, so an identical event can never be stored or queued twice.
        ev = self.s.event(); first = self.s.ingestion.ingest(ev)
        self.s.clock.advance(self.s.settings.dedupe_ttl_s + 1)
        replay = self.s.ingestion.ingest(ev)
        self.assertEqual(replay.status, "duplicate")
        self.assertEqual(replay.incident_id, first.incident_id)
        self.assertEqual(len(self.s.repo.list_incidents()), 1)
        self.assertEqual(self.s.queue.size("incidents"), 1)

    def test_validation_rejects_bad_input(self):
        bad = [
            {}, {**self.s.event(), "source": "Payment API!"}, {**self.s.event(), "event_type": "rm_rf"},
            {**self.s.event(), "severity": "apocalyptic"}, {**self.s.event(), "timestamp": "2026-01-01T00:00:00"},
            {**self.s.event(), "timestamp": "yesterday"}, {**self.s.event(), "extra": 1},
            {**self.s.event(), "metadata": {"a": {"nested": 1}}}, {**self.s.event(), "metadata": {"s": "x" * 501}},
            {**self.s.event(), "metadata": [1]}, {**self.s.event(offset_s=3600)},
        ]
        for raw in bad:
            with self.assertRaises(ValidationError, msg=str(raw)[:80]):
                self.s.ingestion.ingest(raw)
        self.assertEqual(self.s.repo.list_incidents(), [])
        self.assertGreaterEqual(len(self.s.audit.records(action="event_rejected")), len(bad))

    def test_correlates_related_services_into_one_incident(self):
        a = self.s.ingestion.ingest(self.s.event("postgres", "db_connection_saturation", "high",
                                                 connections=100))
        b = self.s.ingestion.ingest(self.s.event("payment-api", "http_5xx_spike", "high", offset_s=20))
        c = self.s.ingestion.ingest(self.s.event("payment-api", "latency_spike", "critical", offset_s=25))
        self.assertEqual((b.status, c.status), ("correlated", "correlated"))
        self.assertEqual({a.incident_id}, {b.incident_id, c.incident_id})
        inc = self.s.repo.get_incident(a.incident_id)
        self.assertEqual(inc.severity.label, "critical")
        self.assertEqual(set(inc.affected_services), {"postgres", "payment-api"})
        self.assertEqual(len(self.s.repo.events_for_incident(inc.id)), 3)
        self.assertEqual(self.s.queue.size("incidents"), 1)   # processed once

    def test_unrelated_services_not_merged(self):
        a = self.s.ingestion.ingest(self.s.event("frontend", "latency_spike", "medium"))
        b = self.s.ingestion.ingest(self.s.event("notification-worker", "queue_backlog", "medium", offset_s=5))
        self.assertNotEqual(a.incident_id, b.incident_id)

    def test_outside_time_window_not_merged(self):
        a = self.s.ingestion.ingest(self.s.event("postgres", "db_connection_saturation"))
        b = self.s.ingestion.ingest(self.s.event("payment-api", "http_5xx_spike", offset_s=0) | {
            "timestamp": (self.s.clock.now() + timedelta(seconds=0)).isoformat()})
        self.assertEqual(b.status, "correlated")
        self.s.clock.advance(3600)
        c = self.s.ingestion.ingest(self.s.event("payment-api", "latency_spike"))
        self.assertEqual(c.status, "created"); self.assertNotEqual(c.incident_id, a.incident_id)

    def test_resolved_incident_not_reopened_by_new_event(self):
        a = self.s.ingestion.ingest(self.s.event())
        inc = self.s.repo.get_incident(a.incident_id)
        self.s.sm.transition(inc, S.ESCALATED, reason="x")
        b = self.s.ingestion.ingest(self.s.event(event_type="latency_spike", offset_s=5))
        self.assertEqual(b.status, "created")

    def test_deployment_context_attached_to_later_incident(self):
        d = self.s.ingestion.ingest(self.s.event("payment-api", "deployment_completed", "info", version="2.4.0"))
        self.assertEqual(d.status, "context")
        self.s.clock.advance(240)
        r = self.s.ingestion.ingest(self.s.event("payment-api", "http_5xx_spike"))
        kinds = [t.kind for t in self.s.repo.timeline(r.incident_id)]
        self.assertIn("context_event", kinds)
        inc = self.s.repo.get_incident(r.incident_id)
        self.assertEqual(inc.first_event_at, inc.last_event_at)   # context does not move the symptom onset
        self.assertEqual(len(self.s.repo.events_for_incident(inc.id)), 2)

    def test_concurrent_correlated_events_create_single_incident(self):
        evs = [self.s.event("payment-api", "http_5xx_spike", offset_s=i) for i in range(8)]
        results = []
        def go(e):
            for _ in range(50):
                try:
                    results.append(self.s.ingestion.ingest(e)); return
                except ConcurrencyError:
                    continue
        threads = [threading.Thread(target=go, args=(e,)) for e in evs]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(len(self.s.repo.list_incidents()), 1)
        self.assertEqual(sum(r.status == "created" for r in results), 1)


class ConfigTests(unittest.TestCase):
    def test_env_overrides_and_production_secret_guard(self):
        st = Settings.from_env({"ROOTLENS_MAX_AGENT_STEPS": "7", "ROOTLENS_VERIFY_WAIT_S": "1.5"})
        self.assertEqual((st.limits.max_agent_steps, st.limits.verify_wait_s), (7, 1.5))
        with self.assertRaises(ValueError):
            Settings.from_env({"ROOTLENS_ENVIRONMENT": "production", "ROOTLENS_JWT_SECRET": "short"})
        with self.assertRaises(ValueError):
            Settings.from_env({"ROOTLENS_MAX_AGENT_STEPS": "many"})
        self.assertNotIn("secret", repr(Settings(jwt_secret="topsecretvalue")))

    def test_operational_limits_are_parsed_with_backward_compatible_defaults(self):
        defaults = Settings.from_env({})
        self.assertEqual(
            (defaults.rate_limit_per_minute, defaults.jwt_ttl_s, defaults.prompt_token_budget,
             defaults.llm_cache_ttl_s, defaults.dedupe_ttl_s),
            (120, 3600, 6000, 300, 3600),
        )
        st = Settings.from_env({
            "ROOTLENS_RATE_LIMIT_PER_MINUTE": " 45 ",
            "ROOTLENS_JWT_TTL_S": "900",
            "ROOTLENS_PROMPT_TOKEN_BUDGET": "4096",
            "ROOTLENS_LLM_CACHE_TTL_S": "30",
            "ROOTLENS_DEDUPE_TTL_S": "120",
        })
        self.assertEqual(
            (st.rate_limit_per_minute, st.jwt_ttl_s, st.prompt_token_budget,
             st.llm_cache_ttl_s, st.dedupe_ttl_s),
            (45, 900, 4096, 30, 120),
        )

    def test_operational_limits_reject_invalid_values(self):
        names = ("ROOTLENS_RATE_LIMIT_PER_MINUTE", "ROOTLENS_JWT_TTL_S",
                 "ROOTLENS_PROMPT_TOKEN_BUDGET", "ROOTLENS_LLM_CACHE_TTL_S", "ROOTLENS_DEDUPE_TTL_S")
        for name in names:
            for bad in ("", "abc", "0", "-1", "1.5", "9999999999"):
                with self.subTest(name=name, bad=bad), self.assertRaises(ValueError) as ctx:
                    Settings.from_env({name: bad})
                self.assertIn(name, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()


class ConcurrencyMergeTests(unittest.TestCase):
    def test_ingestion_merge_during_workflow_does_not_lose_updates_or_block_it(self):
        s = make_stack()
        r = s.ingestion.ingest(s.event("postgres", "db_connection_saturation"))
        mine = s.repo.get_incident(r.incident_id)                       # workflow loaded this copy
        s.ingestion.ingest(s.event("payment-api", "http_5xx_spike", "critical", offset_s=5))   # merges concurrently
        s.sm.transition(mine, S.TRIAGING, reason="go")                  # stale version, same state -> merged, not failed
        now = s.repo.get_incident(r.incident_id)
        self.assertEqual(now.state, S.TRIAGING)
        self.assertEqual(set(now.affected_services), {"postgres", "payment-api"})
        self.assertEqual(now.severity.label, "critical")

    def test_state_changed_by_another_writer_is_never_overwritten(self):
        s = make_stack()
        r = s.ingestion.ingest(s.event())
        a, b = s.repo.get_incident(r.incident_id), s.repo.get_incident(r.incident_id)
        s.sm.transition(a, S.ESCALATED, reason="human decided")
        with self.assertRaises(ConcurrencyError):
            s.sm.transition(b, S.TRIAGING, reason="stale agent")
        self.assertEqual(s.repo.get_incident(r.incident_id).state, S.ESCALATED)

    def test_failed_ingestion_releases_idempotency_key_so_retry_succeeds(self):
        s = make_stack()
        ev = s.event(); real = s.repo.add_event; boom = {"n": 0}
        def flaky(e):
            boom["n"] += 1
            if boom["n"] == 1:
                raise RuntimeError("db down")
            return real(e)
        s.repo.add_event = flaky
        with self.assertRaises(RuntimeError):
            s.ingestion.ingest(ev)
        self.assertEqual(s.ingestion.ingest(ev).status, "created")      # not swallowed as a duplicate


class AuditRaceTests(unittest.TestCase):
    def test_chain_head_race_is_retried_not_forked(self):
        from rootlens.adapters.memory import InMemoryAuditSink
        from rootlens.audit import AuditLogger, verify_chain

        class RacySink(InMemoryAuditSink):
            """Simulates another process appending between our last_hash() read and append()."""
            raced = False
            def append(self, record):
                if not self.raced:
                    self.raced = True
                    other = {"id": "other", "prev_hash": self.last_hash(), "details": {}}
                    from rootlens.audit import _digest
                    other["hash"] = _digest(other["prev_hash"], {k: v for k, v in other.items() if k != "hash"})
                    super().append(other)
                    raise ConcurrencyError("stale head")
                if record["prev_hash"] != self.last_hash():
                    raise ConcurrencyError("stale head")
                super().append(record)

        s = make_stack(); sink = RacySink(); log = AuditLogger(sink, s.rt)
        log.record(actor="a", action="x", outcome="ok"); log.record(actor="a", action="y", outcome="ok")
        recs = sink.all()
        self.assertEqual([r["id"] for r in recs][:1], ["other"]); self.assertEqual(len(recs), 3)
        self.assertTrue(verify_chain(recs))


class ScaledClockTests(unittest.TestCase):
    def test_scaling_and_sleep(self):
        from datetime import UTC, datetime
        from rootlens.runtime import ScaledClock
        real = {"t": 1000.0}; slept = []
        epoch = datetime.fromtimestamp(1000.0, tz=UTC)
        c = ScaledClock(epoch, speed=20, time_fn=lambda: real["t"], sleep_fn=slept.append)
        self.assertEqual(c.now(), epoch)
        real["t"] += 3; self.assertEqual((c.now() - epoch).total_seconds(), 60)       # 3 real s == 60 virtual s
        c.sleep(60); self.assertEqual(slept, [3.0])
        with self.assertRaises(ValueError):
            ScaledClock(epoch, speed=0)
        a = ScaledClock(epoch, 20, lambda: real["t"], slept.append); self.assertEqual(a.now(), c.now())   # processes agree


class ReconcileTests(unittest.TestCase):
    def test_reconcile_recovers_incident_lost_after_dequeue(self):
        from rootlens.core import RootLensCore
        core = RootLensCore.build_simulated(); core.trigger_scenario("redis_failure")
        self.assertIsNotNone(core.queue.dequeue("incidents"))              # worker took it, then died: nothing queued, not processed
        self.assertEqual(core.process_pending(), [])
        self.assertEqual(core.processor.reconcile(stale_after_s=120), [])  # too fresh -> leave it
        core.rt.clock.sleep(300)
        out = core.processor.reconcile(stale_after_s=120)
        self.assertEqual([o.state for o in out], [S.RECOVERED])
