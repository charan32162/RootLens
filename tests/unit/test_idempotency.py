"""Idempotency: duplicate events, single-use approvals, and actions whose outcome was never persisted."""

from __future__ import annotations

import unittest
from dataclasses import replace

from rootlens.core import RootLensCore
from rootlens.enums import ActionStatus, ApprovalStatus, RiskLevel, Role, ToolCallStatus
from rootlens.enums import IncidentState as S
from rootlens.errors import DuplicateEventError
from rootlens.models import AgentRun, Principal, ToolCallRecord
from tests.helpers import make_stack, make_tool_stack

OPERATOR = Principal("alice", Role.OPERATOR)


def waiting_for_approval(scenario: str = "bad_deployment") -> tuple[RootLensCore, str]:
    core = RootLensCore.build_simulated()
    core.trigger_scenario(scenario)
    core.process_pending()
    incident = core.repo.list_incidents()[0]
    assert incident.state == S.WAITING_FOR_APPROVAL, incident.state
    return core, incident.id


def approve_and_enter_remediation(core: RootLensCore, incident_id: str):
    approval = core.approvals.pending(incident_id)[0]
    core.approvals.decide(approval.id, OPERATOR, True, "approved")
    incident = core.repo.get_incident(incident_id)
    return core.sm.transition(incident, S.REMEDIATING, reason="simulate an interrupted run")


class DuplicateEvents(unittest.TestCase):
    def test_store_rejects_a_repeated_event_key(self) -> None:
        stack = make_stack()
        stack.repo.add_event(stack.ingestion.parse(stack.event()))
        with self.assertRaises(DuplicateEventError):
            stack.repo.add_event(stack.ingestion.parse(stack.event()))

    def test_lost_dedupe_key_degrades_to_duplicate_instead_of_an_error(self) -> None:
        stack = make_stack()
        raw = stack.event()
        key = stack.ingestion.parse(raw).event_key
        first = stack.ingestion.ingest(raw)
        stack.kv.delete(f"event:{key}")                       # models Redis data loss

        second = stack.ingestion.ingest(dict(raw))

        self.assertEqual((first.status, second.status), ("created", "duplicate"))
        self.assertEqual(second.incident_id, first.incident_id)
        self.assertEqual(len(stack.repo.list_incidents()), 1)
        self.assertEqual(stack.queue.size("incidents"), 1)     # nothing enqueued twice
        self.assertIn(first.incident_id, stack.kv.get(f"event:{key}") or "")

    def test_dedupe_key_is_repaired_for_the_next_replay(self) -> None:
        stack = make_stack()
        raw = stack.event()
        key = stack.ingestion.parse(raw).event_key
        first = stack.ingestion.ingest(raw)
        stack.kv.delete(f"event:{key}")
        stack.ingestion.ingest(dict(raw))
        third = stack.ingestion.ingest(dict(raw))              # fast path works again
        self.assertEqual(third.status, "duplicate")
        self.assertEqual(third.incident_id, first.incident_id)


class SingleUseApprovals(unittest.TestCase):
    def test_approval_can_be_consumed_exactly_once(self) -> None:
        core, incident_id = waiting_for_approval()
        approval = core.approvals.pending(incident_id)[0]
        core.approvals.decide(approval.id, OPERATOR, True, "")

        self.assertTrue(core.approvals.consume(approval.id))
        self.assertFalse(core.approvals.consume(approval.id))
        stored = core.repo.get_approval(approval.id)
        self.assertEqual(stored.status, ApprovalStatus.CONSUMED)
        self.assertEqual(core.approvals.validate_for_execution(stored, approval.fingerprint),
                         "approval is CONSUMED")

    def test_pending_approval_cannot_be_consumed(self) -> None:
        core, incident_id = waiting_for_approval()
        approval = core.approvals.pending(incident_id)[0]
        self.assertFalse(core.approvals.consume(approval.id))


class AlreadyExecutedActions(unittest.TestCase):
    def _record_tool_call(self, core: RootLensCore, incident_id: str, action, status: ToolCallStatus,
                          error: dict | None = None) -> ToolCallRecord:
        record = ToolCallRecord(
            id="tc-recovered", tool=action.tool, args=dict(action.args), risk=action.risk,
            principal="rootlens-agent", status=status, started_at=core.rt.now(), duration_ms=1.0,
            incident_id=incident_id, agent_run_id="run-recovered", error=error,
            result_summary="prior attempt",
        )
        core.repo.add_tool_call(record)
        return record

    def test_action_whose_side_effect_already_ran_is_not_executed_again(self) -> None:
        core, incident_id = waiting_for_approval()
        action = core.repo.plans(incident_id)[-1].actions[0]
        record = self._record_tool_call(core, incident_id, action, ToolCallStatus.SUCCESS)

        incident = approve_and_enter_remediation(core, incident_id)
        core.workflow._remediating(incident, AgentRun("run-recovered", incident_id, core.rt.now()))

        self.assertEqual(core.env.action_log, [])             # the side effect was not repeated
        self.assertEqual(core.repo.get_incident(incident_id).state, S.VERIFYING)
        plan = core.repo.plans(incident_id)[-1]
        self.assertEqual(plan.actions[0].status, ActionStatus.SUCCEEDED)
        self.assertEqual(plan.actions[0].result["tool_call_id"], record.id)
        self.assertTrue(any("not repeated" in entry.message for entry in core.repo.timeline(incident_id)))

    def test_unknown_outcome_escalates_when_the_tool_is_not_idempotent(self) -> None:
        core, incident_id = waiting_for_approval()
        action = core.repo.plans(incident_id)[-1].actions[0]
        self._record_tool_call(core, incident_id, action, ToolCallStatus.TIMEOUT, {"code": "tool_timeout"})
        core.registry._tools[action.tool] = replace(core.registry.get(action.tool), idempotent=False)

        incident = approve_and_enter_remediation(core, incident_id)
        outcome = core.workflow._remediating(incident, AgentRun("run-recovered", incident_id, core.rt.now()))

        self.assertEqual(outcome.state, S.ESCALATED)
        self.assertEqual(core.repo.get_incident(incident_id).state, S.ESCALATED)
        self.assertEqual(core.env.action_log, [])             # never repeated
        self.assertIn("non-idempotent", core.repo.get_incident(incident_id).escalation_reason or "")

    def test_unknown_outcome_is_retried_when_the_tool_is_idempotent(self) -> None:
        core, incident_id = waiting_for_approval()
        action = core.repo.plans(incident_id)[-1].actions[0]
        self._record_tool_call(core, incident_id, action, ToolCallStatus.TIMEOUT, {"code": "tool_timeout"})
        core.registry._tools[action.tool] = replace(core.registry.get(action.tool), idempotent=True)

        incident = approve_and_enter_remediation(core, incident_id)
        core.workflow._remediating(incident, AgentRun("run-recovered", incident_id, core.rt.now()))

        self.assertEqual(len(core.env.action_log), 1)          # idempotent retry is allowed
        self.assertNotEqual(core.repo.get_incident(incident_id).state, S.ESCALATED)

    def test_unknown_outcome_of_builtin_non_idempotent_action_escalates_without_override(self) -> None:
        core, incident_id = waiting_for_approval("bad_deployment")
        action = core.repo.plans(incident_id)[-1].actions[0]
        self.assertEqual(action.tool, "simulate_rollback")
        self.assertFalse(core.registry.get(action.tool).idempotent)
        self._record_tool_call(core, incident_id, action, ToolCallStatus.TIMEOUT, {"code": "tool_timeout"})

        incident = approve_and_enter_remediation(core, incident_id)
        outcome = core.workflow._remediating(incident, AgentRun("run-recovered", incident_id, core.rt.now()))

        self.assertEqual(outcome.state, S.ESCALATED)
        self.assertEqual(core.env.action_log, [])
        self.assertIn("non-idempotent", core.repo.get_incident(incident_id).escalation_reason or "")


class BuiltinToolIdempotencyDeclarations(unittest.TestCase):
    def test_declarations_match_actual_behavior(self) -> None:
        stack = make_tool_stack()
        read_only = {name for name in stack.registry.names()
                     if stack.registry.get(name).risk == RiskLevel.READ_ONLY}
        non_idempotent = {"simulate_service_restart", "simulate_clear_queue", "simulate_rollback",
                          "simulate_rotate_config", "delete_data"}
        idempotent_mutating = {"simulate_scale_workers", "simulate_disable_feature_flag"}
        self.assertEqual(len(read_only), 14)
        for name in read_only:
            self.assertTrue(stack.registry.get(name).idempotent, name)
        for name in non_idempotent:
            self.assertFalse(stack.registry.get(name).idempotent, name)
        for name in idempotent_mutating:
            self.assertTrue(stack.registry.get(name).idempotent, name)
        self.assertEqual(set(stack.registry.names()), read_only | non_idempotent | idempotent_mutating)

    def test_tool_spec_default_is_safe_for_unknown_tools(self) -> None:
        from rootlens.tools.schemas import ToolSpec
        self.assertFalse(ToolSpec("new_mutating_tool", "x", RiskLevel.LOW_RISK, (), lambda a: None).idempotent)


if __name__ == "__main__":
    unittest.main()
