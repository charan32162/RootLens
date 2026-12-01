"""End-to-end API -> PostgreSQL/Redis queue -> real worker -> PostgreSQL test."""

from __future__ import annotations

import time

import pytest

from tests.integration.conftest import postgres_connect

pytestmark = pytest.mark.integration


def test_api_incident_is_processed_by_the_live_worker(api_client, targets):
    response = api_client.post(
        "/api/v1/incidents",
        json={
            "source": "payment-api",
            "event_type": "http_5xx_spike",
            "severity": "high",
            "metadata": {"integration_stage": 2},
        },
    )
    assert response.status_code == 201, response.text
    incident_id = response.json()["incident_id"]

    state = "DETECTED"
    detail = None
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        detail = api_client.get(f"/api/v1/incidents/{incident_id}")
        assert detail.status_code == 200, detail.text
        state = detail.json()["incident"]["state"]
        if state != "DETECTED":
            break
        time.sleep(0.5)

    assert state != "DETECTED", (
        f"worker did not process {incident_id}; last detail: {detail.text}"
    )
    assert detail is not None
    assert detail.json()["incident"]["id"] == incident_id

    import redis

    app_redis = redis.Redis.from_url(targets.app_redis_url, decode_responses=True)
    try:
        # The queue is a consumer-group stream. A non-DETECTED state appears while the run is still
        # in progress, so wait for the delivery to be acknowledged instead of racing the workflow.
        deadline = time.monotonic() + 60
        pending = {"pending": 1}
        while time.monotonic() < deadline:
            pending = app_redis.xpending("rootlens:q:incidents", "rootlens-workers")
            if pending["pending"] == 0:
                break
            time.sleep(0.5)
        assert pending["pending"] == 0, pending
        assert app_redis.zcard("rootlens:q:incidents:retry") == 0
    finally:
        app_redis.close()

    with postgres_connect(targets.app_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT state, title FROM incidents WHERE id = %s",
                (incident_id,),
            )
            row = cursor.fetchone()
    assert row is not None
    # The live worker may advance the incident between the API poll and this
    # direct query. Require genuine processing, not a frozen state snapshot.
    assert row[0] != "DETECTED"
    assert row[1]

    ready = api_client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
