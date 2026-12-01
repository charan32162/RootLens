"""Real dependency interruptions and recovery for PostgreSQL, Redis, API, worker."""

from __future__ import annotations

import time

import pytest

from tests.integration.conftest import postgres_connect

pytestmark = pytest.mark.integration


def _wait_ready(api_url: str, seconds: float = 30) -> int:
    import httpx

    deadline = time.monotonic() + seconds
    status = 0
    while time.monotonic() < deadline:
        try:
            status = httpx.get(f"{api_url}/readyz", timeout=3).status_code
        except Exception:
            status = 0
        if status == 200:
            return status
        time.sleep(0.5)
    return status


def _login(api_url: str, password: str) -> str:
    import httpx

    response = httpx.post(
        f"{api_url}/api/v1/auth/login",
        json={"username": "admin", "password": password},
        timeout=10,
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _wait_incident_processed(api_url: str, token: str, incident_id: str) -> str:
    import httpx

    headers = {"Authorization": f"Bearer {token}"}
    state = "DETECTED"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        response = httpx.get(
            f"{api_url}/api/v1/incidents/{incident_id}",
            headers=headers,
            timeout=10,
        )
        assert response.status_code == 200, response.text
        state = response.json()["incident"]["state"]
        if state != "DETECTED":
            return state
        time.sleep(0.5)
    return state


def test_api_recovers_after_postgres_backends_are_terminated(targets):
    with postgres_connect(targets.app_url) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )

    assert _wait_ready(targets.api_url) == 200


def test_redis_restart_recovers_api_worker_and_queue(targets):
    import redis

    client = redis.Redis.from_url(targets.test_redis_url, decode_responses=True)
    try:
        try:
            client.shutdown(nosave=True)
        except redis.exceptions.RedisError:
            pass  # the connection is expected to drop
    finally:
        client.close()

    deadline = time.monotonic() + 60
    recovered = redis.Redis.from_url(targets.test_redis_url, decode_responses=True)
    try:
        while time.monotonic() < deadline:
            try:
                if recovered.ping():
                    break
            except redis.exceptions.RedisError:
                time.sleep(0.5)
        else:
            pytest.fail("Redis test service did not restart after SHUTDOWN NOSAVE")

        assert recovered.set("recovery:probe", "ok", ex=10) is True
        assert recovered.get("recovery:probe") == "ok"
    finally:
        recovered.close()

    assert _wait_ready(targets.api_url) == 200

    # Prove the worker recovered too, not just the API readiness probe.
    import httpx

    token = _login(targets.api_url, targets.admin_password)
    response = httpx.post(
        f"{targets.api_url}/api/v1/incidents",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "source": "payment-api",
            "event_type": "http_5xx_spike",
            "severity": "high",
            "metadata": {"after_redis_restart": True},
        },
        timeout=10,
    )
    assert response.status_code == 201, response.text
    incident_id = response.json()["incident_id"]
    assert _wait_incident_processed(targets.api_url, token, incident_id) != "DETECTED"
