"""Duplicate handling against real PostgreSQL and the live API: no 500s, no duplicate incidents/approvals."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta

import pytest

from rootlens.approvals import ApprovalService
from rootlens.audit import AuditLogger
from rootlens.enums import ApprovalStatus, RiskLevel, Role
from rootlens.enums import IncidentState as S
from rootlens.errors import ApprovalError
from rootlens.models import Principal, RemediationAction, action_fingerprint
from tests.integration.conftest import build_test_core, flush_test_redis, reset_contract_schema

pytestmark = pytest.mark.integration
OPERATOR = Principal("alice", Role.OPERATOR)


def _event(core, event_id: str) -> dict[str, str]:
    return {
        "source": "payment-api",
        "event_type": "http_5xx_spike",
        "severity": "high",
        "timestamp": core.rt.now().isoformat(),
        "metadata": {"integration_stage": 3, "case": "duplicate"},
        "event_id": event_id,
    }


def test_duplicate_event_after_redis_key_loss_is_answered_as_duplicate(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    first = core.ingest(_event(core, "stage3-dup-1"), force_new=True, actor="integration")
    assert first.status == "created"

    core.kv.delete("event:stage3-dup-1")          # models a Redis restart / key eviction
    second = core.ingest(_event(core, "stage3-dup-1"), force_new=True, actor="integration")

    assert second.status == "duplicate"           # not an IntegrityError / HTTP 500
    assert second.incident_id == first.incident_id
    assert len(core.repo.list_incidents()) == 1
    assert core.work.size("incidents") == 1


def test_approval_is_consumed_exactly_once_on_postgresql(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    core.trigger_scenario("bad_deployment")
    core.processor.process_all()
    incident = core.repo.list_incidents()[0]
    assert incident.state == S.WAITING_FOR_APPROVAL

    approval = core.approvals.pending(incident.id)[0]
    core.approvals.decide(approval.id, OPERATOR, True, "approved once")

    assert core.approvals.consume(approval.id) is True
    assert core.approvals.consume(approval.id) is False
    assert core.repo.get_approval(approval.id).status == ApprovalStatus.CONSUMED


def test_concurrent_approval_decisions_allow_one_winner_on_postgresql(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    core.trigger_scenario("bad_deployment")
    core.processor.process_all()
    incident = core.repo.list_incidents()[0]
    approval = core.approvals.pending(incident.id)[0]
    now = core.rt.wall_now()
    service_a, service_b = core.approvals, core.approvals.__class__(
        core.repo, core.rt, core.audit, core.settings.limits.approval_ttl_s
    )
    barrier = threading.Barrier(2)
    original_get = core.repo.get_approval

    def synchronized_get(approval_id: str):
        result = original_get(approval_id)
        if approval_id == approval.id and result.status == ApprovalStatus.PENDING:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
        return result

    core.repo.get_approval = synchronized_get  # type: ignore[method-assign]
    winners, errors = [], []
    operators = [OPERATOR, Principal("bob", Role.OPERATOR)]

    def worker(index):
        service = service_a if index == 0 else service_b
        try:
            winners.append((index, service.decide(
                approval.id, operators[index], index == 0, "approved" if index == 0 else "rejected")))
        except ApprovalError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=10) for t in threads]

    assert len(winners) == 1
    assert len(errors) == 1
    winner_index, returned = winners[0]
    stored = core.repo.get_approval(approval.id)
    expected = ApprovalStatus.APPROVED if winner_index == 0 else ApprovalStatus.REJECTED
    assert stored.status == expected
    assert stored.decided_by == operators[winner_index].id
    assert returned.status == stored.status
    decisions = core.audit.records(incident.id, "approval_decision")
    assert len(decisions) == 1
    assert decisions[0]["actor"] == stored.decided_by
    assert decisions[0]["outcome"] == ("approved" if winner_index == 0 else "rejected")
    assert timedelta(0) <= stored.decided_at - now < timedelta(minutes=1)
    assert core.audit.verify_chain()


def test_approval_audit_failure_rolls_back_transaction_on_postgresql(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    core.trigger_scenario("bad_deployment")
    core.processor.process_all()
    incident = core.repo.list_incidents()[0]
    approval = core.approvals.pending(incident.id)[0]
    before = len(core.audit.records())
    sink = core.audit._sink
    original_append = sink.append
    failed = {"done": False}

    def append_then_fail(record):
        original_append(record)             # joins the approval transaction
        if record.get("action") == "approval_decision" and not failed["done"]:
            failed["done"] = True
            raise RuntimeError("simulated audit failure")

    sink.append = append_then_fail  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="simulated audit failure"):
            core.approvals.decide(approval.id, OPERATOR, True, "must roll back")
    finally:
        sink.append = original_append  # type: ignore[method-assign]

    stored = core.repo.get_approval(approval.id)
    assert (stored.status, stored.decided_by, stored.comment) == (ApprovalStatus.PENDING, None, "")
    assert core.audit.records(incident.id, "approval_decision") == []
    assert len(core.audit.records()) == before
    assert core.audit.verify_chain()

    core.approvals.decide(approval.id, OPERATOR, True, "committed")
    assert core.repo.get_approval(approval.id).status == ApprovalStatus.APPROVED
    assert len(core.audit.records(incident.id, "approval_decision")) == 1
    assert len(core.audit.records()) == before + 1
    assert core.audit.verify_chain()


def test_concurrent_decisions_on_distinct_approvals_keep_audit_chain_intact(targets) -> None:
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    core = build_test_core(targets)

    core.trigger_scenario("bad_deployment")
    core.processor.process_all()
    incident = core.repo.list_incidents()[0]
    first = core.approvals.pending(incident.id)[0]
    plan = core.repo.plans(incident.id)[-1]
    extra_action = RemediationAction(
        "act-extra", "simulate_rollback", {"service": "auth-service"}, RiskLevel.HIGH_RISK,
        "extra", "extra", action_fingerprint(incident.id, "simulate_rollback", {"service": "auth-service"}),
    )
    second = core.approvals.request(plan, extra_action)
    assert second.id != first.id

    from rootlens.integrations.sqlalchemy_repository import SqlAuditSink, make_session_factory

    sf = make_session_factory(targets.contract_url.render_as_string(hide_password=False))
    services = [
        ApprovalService(core.repo, core.rt, AuditLogger(SqlAuditSink(sf), core.rt),
                        core.settings.limits.approval_ttl_s)
        for _ in range(2)
    ]
    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker(index: int) -> None:
        barrier.wait(timeout=5)
        try:
            approval_id = first.id if index == 0 else second.id
            results.append(services[index].decide(approval_id, OPERATOR, True, f"winner-{index}"))
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=15) for t in threads]

    assert errors == []
    assert len(results) == 2
    decisions = core.audit.records(incident.id, "approval_decision")
    assert {d["resource_id"] for d in decisions} == {first.id, second.id}
    assert len(decisions) == 2
    assert core.audit.verify_chain()


def test_live_api_duplicate_event_when_its_dedupe_key_is_gone(api_client, targets) -> None:
    import redis

    event_id = f"stage3-live-dup-{uuid.uuid4().hex[:8]}"
    body = {
        "source": "payment-api",
        "event_type": "http_5xx_spike",
        "severity": "high",
        "timestamp": "2026-01-01T00:00:10+00:00",
        "metadata": {"integration_stage": 3},
        "event_id": event_id,
    }

    first = api_client.post("/api/v1/events", json=body)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "created"

    client = redis.Redis.from_url(targets.app_redis_url, decode_responses=True)
    try:
        client.delete(f"rootlens:event:{event_id}")
    finally:
        client.close()

    second = api_client.post("/api/v1/events", json=body)

    assert second.status_code == 202, second.text
    assert second.json()["status"] == "duplicate"
    assert second.json()["incident_id"] == first.json()["incident_id"]
