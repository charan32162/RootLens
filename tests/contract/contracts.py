"""Port contract tests. Subclass a mixin, implement the factory, and the same assertions verify ANY adapter.

    class TestPostgresRepo(RepositoryContract, unittest.TestCase):
        def make_repo(self): return SqlAlchemyRepository(engine_with_clean_schema())
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from rootlens.enums import ApprovalStatus, IncidentState, RiskLevel, RootCause, Severity, ToolCallStatus
from rootlens.errors import ConcurrencyError, NotFoundError
from rootlens.models import (
    AgentRun, Approval, Event, EvidenceItem, Hypothesis, Incident, Investigation, RemediationAction, RemediationPlan,
    TimelineEntry, ToolCallRecord,
)

T0 = datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC)


def incident(i: int = 1, state: IncidentState = IncidentState.DETECTED) -> Incident:
    return Incident(id=f"inc-{i}", title="t", state=state, severity=Severity.HIGH, affected_services=["payment-api", "postgres"],
                    created_at=T0 + timedelta(seconds=i), updated_at=T0, first_event_at=T0, last_event_at=T0)


def event(i: int, linked: str | None = None, at: datetime | None = None) -> Event:
    return Event(id=f"evt-{i}", source="payment-api", event_type="http_5xx_spike", severity=Severity.HIGH,
                 timestamp=at or T0 + timedelta(seconds=i), received_at=T0, event_key=f"k{i}",
                 metadata={"error_rate": 0.4, "tags": ["a", "b"]}, incident_id=linked)


class RepositoryContract:
    def make_repo(self):   # pragma: no cover - overridden
        raise TypeError("override this factory hook")

    def setUp(self):
        self.repo = self.make_repo()

    def _ensure_incident(self):
        """Create the parent row required by real foreign keys (PostgreSQL).

        SQLite accepts orphan child rows unless foreign-key enforcement is enabled;
        the PostgreSQL contract must not rely on that accident. This is test setup,
        not a relaxation of any assertion.
        """
        try:
            self.repo.get_incident("inc-1")
        except NotFoundError:
            self.repo.create_incident(incident())

    def test_incident_roundtrip_is_a_copy(self):
        self.repo.create_incident(incident())
        got = self.repo.get_incident("inc-1")
        self.assertEqual((got.title, got.affected_services, got.severity, got.state), ("t", ["payment-api", "postgres"], Severity.HIGH, IncidentState.DETECTED))
        got.title = "local edit"
        self.assertEqual(self.repo.get_incident("inc-1").title, "t")

    def test_optimistic_concurrency_and_not_found(self):
        self.repo.create_incident(incident())
        a, b = self.repo.get_incident("inc-1"), self.repo.get_incident("inc-1")
        a.title = "A"; self.repo.update_incident(a)
        b.title = "B"
        with self.assertRaises(ConcurrencyError):
            self.repo.update_incident(b)
        self.assertEqual(self.repo.get_incident("inc-1").title, "A")
        with self.assertRaises(NotFoundError):
            self.repo.get_incident("nope")

    def test_full_incident_fields_survive(self):
        inc = incident(); inc.root_cause = RootCause.BAD_DEPLOYMENT; inc.root_cause_confidence = 0.8; inc.tainted = True
        inc.tried_actions = ["fp1"]; inc.excluded_root_causes = ["redis_outage"]; inc.triage = {"impact": "x", "n": 1}
        self.repo.create_incident(inc)
        got = self.repo.get_incident("inc-1")
        self.assertEqual((got.root_cause, got.root_cause_confidence, got.tainted, got.tried_actions, got.excluded_root_causes, got.triage),
                         (RootCause.BAD_DEPLOYMENT, 0.8, True, ["fp1"], ["redis_outage"], {"impact": "x", "n": 1}))

    def test_list_filters_by_state_in_creation_order(self):
        self.repo.create_incident(incident(2)); self.repo.create_incident(incident(1, IncidentState.RECOVERED)); self.repo.create_incident(incident(3))
        self.assertEqual([i.id for i in self.repo.list_incidents()], ["inc-1", "inc-2", "inc-3"])
        self.assertEqual([i.id for i in self.repo.list_incidents({IncidentState.DETECTED})], ["inc-2", "inc-3"])

    def test_events_link_order_and_context_window(self):
        self.repo.create_incident(incident())
        for i in (3, 1, 2):
            self.repo.add_event(event(i))
        self.repo.link_event("evt-1", "inc-1"); self.repo.link_event("evt-2", "inc-1")
        self.assertEqual([e.id for e in self.repo.events_for_incident("inc-1")], ["evt-1", "evt-2"])
        self.assertEqual(self.repo.get_event("evt-1").metadata, {"error_rate": 0.4, "tags": ["a", "b"]})
        batched = self.repo.event_types_by_incident(["inc-1", "inc-missing"])
        self.assertEqual(batched.get("inc-1"), {e.event_type for e in self.repo.events_for_incident("inc-1")})
        self.assertNotIn("inc-missing", batched)
        self.assertEqual(self.repo.event_types_by_incident([]), {})
        unlinked = self.repo.recent_context_events(T0, T0 + timedelta(seconds=10))
        self.assertEqual([e.id for e in unlinked], ["evt-3"])
        self.assertEqual(self.repo.recent_context_events(T0 + timedelta(seconds=50), T0 + timedelta(seconds=60)), [])
        with self.assertRaises(NotFoundError):
            self.repo.link_event("ghost", "inc-1")

    def test_event_key_is_unique_and_lookup_by_key_works(self):
        from rootlens.errors import DuplicateEventError
        self.repo.create_incident(incident())
        e = event(1, linked="inc-1")
        self.repo.add_event(e)
        with self.assertRaises(DuplicateEventError):
            self.repo.add_event(event(1, linked="inc-1"))      # same event_key
        got = self.repo.event_by_key(e.event_key)
        self.assertEqual((got.id, got.incident_id), ("evt-1", "inc-1"))
        self.assertIsNone(self.repo.event_by_key("missing-key"))

    def test_timeline_is_append_only_ordered(self):
        self._ensure_incident()
        for k in range(3):
            self.repo.append_timeline(TimelineEntry(f"tl-{k}", "inc-1", T0 + timedelta(seconds=k), "event", f"m{k}", details={"k": k}))
        self.assertEqual([t.message for t in self.repo.timeline("inc-1")], ["m0", "m1", "m2"])
        self.assertEqual(self.repo.timeline("inc-1")[1].details, {"k": 1}); self.assertEqual(self.repo.timeline("other"), [])

    def test_investigation_with_evidence_and_hypotheses(self):
        self._ensure_incident()
        inv = Investigation("inv-2", "inc-1", 2, T0); inv2 = Investigation("inv-1", "inc-1", 1, T0)
        inv.evidence = [EvidenceItem("E1", "query_metrics", "s", {"args": {"a": 1}, "result": {"x": [1, 2]}}, True, ["payment-api"], ["f"])]
        inv.hypotheses = [Hypothesis("h1", RootCause.REDIS_OUTAGE, "st", 0.9, ["E1"], [], "why", ["redis"])]
        inv.signals = {"a": {"present": True}}; inv.rejected_hypotheses, inv.total_hypotheses = 1, 3
        self.repo.save_investigation(inv); self.repo.save_investigation(inv2)
        got = self.repo.investigations("inc-1")
        self.assertEqual([i.round for i in got], [1, 2])
        self.assertEqual((got[1].evidence[0].data, got[1].evidence[0].untrusted, got[1].evidence[0].injection_flags), ({"args": {"a": 1}, "result": {"x": [1, 2]}}, True, ["f"]))
        self.assertEqual((got[1].hypotheses[0].root_cause, got[1].signals, got[1].rejected_hypotheses), (RootCause.REDIS_OUTAGE, {"a": {"present": True}}, 1))
        inv.hypotheses = []; self.repo.save_investigation(inv)                       # upsert
        self.assertEqual(len(self.repo.investigations("inc-1")), 2); self.assertEqual(self.repo.investigations("inc-1")[1].hypotheses, [])

    def test_plans_and_actions_upsert(self):
        self._ensure_incident()
        act = RemediationAction("a1", "simulate_rollback", {"service": "payment-api"}, RiskLevel.HIGH_RISK, "r", "e", "fp", requires_approval=True, policy_reasons=["x"])
        plan = RemediationPlan("p1", "inc-1", 1, RootCause.BAD_DEPLOYMENT, T0, [act], "sum")
        self.repo.save_plan(plan)
        act.result = {"ok": True}; plan.verification_passed = True; self.repo.save_plan(plan)
        got = self.repo.plans("inc-1")
        self.assertEqual(len(got), 1); self.assertEqual((got[0].actions[0].args, got[0].actions[0].risk, got[0].actions[0].result, got[0].verification_passed),
                                                       ({"service": "payment-api"}, RiskLevel.HIGH_RISK, {"ok": True}, True))

    def test_approvals(self):
        self._ensure_incident()
        a = Approval("ap1", "inc-1", "p1", "a1", "fp", "simulate_rollback", {"service": "x"}, RiskLevel.HIGH_RISK, T0, T0 + timedelta(hours=1))
        self.repo.save_approval(a)
        a.status, a.decided_by = ApprovalStatus.APPROVED, "alice"; self.repo.save_approval(a)
        got = self.repo.get_approval("ap1")
        self.assertEqual((got.status, got.decided_by, got.args), (ApprovalStatus.APPROVED, "alice", {"service": "x"}))
        self.assertEqual([x.id for x in self.repo.approvals("inc-1")], ["ap1"])
        with self.assertRaises(NotFoundError):
            self.repo.get_approval("ghost")

    def test_transition_approval_is_conditional_and_keeps_only_winners_fields(self):
        self._ensure_incident()
        a = Approval("ap3", "inc-1", "p1", "a1", "fp3", "simulate_rollback", {"service": "x"}, RiskLevel.HIGH_RISK,
                     T0, T0 + timedelta(hours=1))
        self.repo.save_approval(a)
        self.assertTrue(self.repo.transition_approval(
            "ap3", expected=ApprovalStatus.PENDING, status=ApprovalStatus.APPROVED,
            decided_by="alice", decided_at=T0, comment="approved"))
        self.assertFalse(self.repo.transition_approval(
            "ap3", expected=ApprovalStatus.PENDING, status=ApprovalStatus.REJECTED,
            decided_by="bob", decided_at=T0, comment="late rejection"))
        got = self.repo.get_approval("ap3")
        self.assertEqual((got.status, got.decided_by, got.comment), (ApprovalStatus.APPROVED, "alice", "approved"))
        self.assertTrue(self.repo.transition_approval(
            "ap3", expected=ApprovalStatus.APPROVED, status=ApprovalStatus.EXPIRED))
        self.assertEqual(self.repo.get_approval("ap3").status, ApprovalStatus.EXPIRED)
        with self.assertRaises(NotFoundError):
            self.repo.transition_approval("ghost", expected=ApprovalStatus.PENDING, status=ApprovalStatus.EXPIRED)

    def test_consume_approval_is_atomic_and_single_use(self):
        self._ensure_incident()
        a = Approval("ap2", "inc-1", "p1", "a1", "fp2", "simulate_rollback", {"service": "x"}, RiskLevel.HIGH_RISK,
                     T0, T0 + timedelta(hours=1))
        self.repo.save_approval(a)
        self.assertFalse(self.repo.consume_approval("ap2", T0))      # PENDING, not APPROVED
        a.status = ApprovalStatus.APPROVED
        self.repo.save_approval(a)
        self.assertTrue(self.repo.consume_approval("ap2", T0))       # exactly one winner
        self.assertFalse(self.repo.consume_approval("ap2", T0))
        self.assertEqual(self.repo.get_approval("ap2").status, ApprovalStatus.CONSUMED)
        with self.assertRaises(NotFoundError):
            self.repo.consume_approval("ghost", T0)

    def test_tool_calls_and_runs(self):
        self._ensure_incident()
        self.repo.add_tool_call(ToolCallRecord("tc1", "query_metrics", {"service": "x"}, RiskLevel.READ_ONLY, "agent", ToolCallStatus.SUCCESS, T0, 1.5, incident_id="inc-1", agent_run_id="r1"))
        self.repo.add_tool_call(ToolCallRecord("tc2", "query_metrics", {}, RiskLevel.READ_ONLY, "agent", ToolCallStatus.INVALID, T0, 0.1, error={"code": "x"}))
        self.assertEqual([c.id for c in self.repo.tool_calls("inc-1")], ["tc1"])
        run = AgentRun("r1", "inc-1", T0); self.repo.save_agent_run(run); run.status, run.steps = "COMPLETED", 7; self.repo.save_agent_run(run)
        self.assertEqual([(r.status, r.steps) for r in self.repo.agent_runs("inc-1")], [("COMPLETED", 7)])


class KeyValueContract:
    def make_kv(self):   # -> (kv, advance(seconds))
        raise TypeError("override this factory hook")

    def setUp(self):
        self.kv, self.advance = self.make_kv()

    def test_set_nx_get_delete(self):
        self.assertTrue(self.kv.set_nx("k", "1", 5)); self.assertFalse(self.kv.set_nx("k", "2", 5))
        self.assertEqual(self.kv.get("k"), "1"); self.kv.delete("k"); self.assertIsNone(self.kv.get("k"))

    def test_ttl_expiry(self):
        self.kv.set("t", "v", 1); self.assertEqual(self.kv.get("t"), "v")
        self.advance(1.5); self.assertIsNone(self.kv.get("t")); self.assertTrue(self.kv.set_nx("t", "w", 5))

    def test_incr_counts(self):
        self.assertEqual([self.kv.incr("c", 60) for _ in range(3)], [1, 2, 3])

    def test_locks_are_owner_checked(self):
        tok = self.kv.acquire_lock("L", 5)
        self.assertIsNotNone(tok); self.assertIsNone(self.kv.acquire_lock("L", 5))
        self.assertFalse(self.kv.release_lock("L", "not-the-owner")); self.assertIsNone(self.kv.acquire_lock("L", 5))
        self.assertTrue(self.kv.release_lock("L", tok)); self.assertIsNotNone(self.kv.acquire_lock("L", 5))
        self.assertFalse(self.kv.break_lock("dead"))
        self.assertIsNotNone(self.kv.acquire_lock("dead", 5))
        self.assertTrue(self.kv.break_lock("dead"))          # a presumed-dead owner's lock can be cleared
        self.assertIsNotNone(self.kv.acquire_lock("dead", 5))


class QueueContract:
    def make_queue(self):
        raise TypeError("override this factory hook")

    def test_fifo_size_and_empty(self):
        q = self.make_queue()
        self.assertIsNone(q.dequeue("a")); [q.enqueue("a", x) for x in ("1", "2", "3")]; q.enqueue("b", "x")
        self.assertEqual((q.size("a"), q.size("b")), (3, 1))
        self.assertEqual([q.dequeue("a") for _ in range(3)], ["1", "2", "3"]); self.assertEqual(q.size("a"), 0)


class AuditSinkContract:
    def make_sink(self):
        raise TypeError("override this factory hook")

    def test_append_order_and_last_hash(self):
        s = self.make_sink(); self.assertEqual(s.last_hash(), "0" * 64)
        for i in range(3):
            s.append({"id": str(i), "hash": f"h{i}", "prev_hash": f"h{i-1}", "details": {"i": i}})
        self.assertEqual([r["id"] for r in s.all()], ["0", "1", "2"]); self.assertEqual(s.last_hash(), "h2")
        self.assertEqual(s.all()[1]["details"], {"i": 1})
