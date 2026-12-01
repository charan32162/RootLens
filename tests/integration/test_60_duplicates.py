"""Duplicate handling against real PostgreSQL and the live API: no 500s, no duplicate incidents/approvals."""

from __future__ import annotations

import uuid

import pytest

from rootlens.enums import ApprovalStatus, IncidentState as S, Role
from rootlens.models import Principal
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
