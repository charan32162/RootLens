"""Worker processing against real PostgreSQL and Redis dependencies."""

from __future__ import annotations

import pytest

from rootlens.integrations.bootstrap import build_core_from_env
from rootlens.integrations.worker import run_once
from tests.integration.conftest import (
    flush_test_redis,
    reset_contract_schema,
)

pytestmark = pytest.mark.integration
QUEUE = "incidents"


def _core(targets, *, create_schema: bool):
    env = {
        "ROOTLENS_DATABASE_URL": targets.contract_url.render_as_string(hide_password=False),
        "ROOTLENS_REDIS_URL": targets.test_redis_url,
        "ROOTLENS_LLM_PROVIDER": "mock",
        "ROOTLENS_LLM_MODEL": "mock-1",
        "ROOTLENS_CLOCK_EPOCH": "2026-01-01T00:00:00+00:00",
        "ROOTLENS_SIM_SPEED": "20",
        "ROOTLENS_JWT_SECRET": "integration-test-only-secret-0123456789",
    }
    core, _settings = build_core_from_env(env, create_schema=create_schema)
    return core


@pytest.fixture
def worker_core(targets):
    reset_contract_schema(targets.contract_url)
    flush_test_redis(targets.test_redis_url)
    return _core(targets, create_schema=False)


def _event(core) -> dict[str, str]:
    return {
        "source": "payment-api",
        "event_type": "http_5xx_spike",
        "severity": "high",
        "timestamp": core.rt.now().isoformat(),
        "metadata": {"error_rate": 0.4},
    }


def test_real_worker_tick_processes_a_queued_incident(worker_core):
    core = worker_core
    result = core.ingest(_event(core), force_new=True, actor="integration")
    assert core.work.size(QUEUE) == 1

    done = run_once(
        core,
        sleep=lambda _seconds: None,
        jitter=lambda _low, _high: 1.0,
    )

    assert done >= 1
    assert core.work.size(QUEUE) == 0
    incident = core.repo.get_incident(result.incident_id)
    assert incident.state.value != "DETECTED"
    assert core.repo.timeline(incident.id)


def test_reconcile_recovers_an_incident_lost_after_dequeue(worker_core):
    core = worker_core
    result = core.ingest(_event(core), force_new=True, actor="integration")
    claimed = core.work.claim(QUEUE, "integration-dead-worker", count=1)
    assert [delivery.item for delivery in claimed] == [result.incident_id]
    # No ack: this models a worker that died after claiming the message. It is still pending.
    assert core.work.size(QUEUE) == 1
    assert core.repo.get_incident(result.incident_id).state.value == "DETECTED"

    # Too fresh: the normal 120-second stale threshold leaves it alone.
    assert core.processor.reconcile(stale_after_s=120) == []

    # A zero threshold models a later sweep of the same lost item.
    outcomes = core.processor.reconcile(stale_after_s=0)
    assert [o.incident_id for o in outcomes] == [result.incident_id]
    assert core.repo.get_incident(result.incident_id).state.value != "DETECTED"


def test_worker_core_can_read_the_real_schema(targets):
    reset_contract_schema(targets.contract_url)
    core = _core(targets, create_schema=True)
    assert core.repo.list_incidents() == []
