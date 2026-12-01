"""API startup with PostgreSQL unavailable: no crash loop, meaningful readiness, automatic recovery."""

from __future__ import annotations

import socket
import time

import pytest

from tests.integration.conftest import compose_container, docker, restart_count

pytestmark = pytest.mark.integration


def _status(url: str) -> int:
    import httpx

    try:
        return httpx.get(url, timeout=3).status_code
    except Exception:
        return 0


def _wait_status(url: str, expected: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _status(url) == expected:
            return True
        time.sleep(0.5)
    return _status(url) == expected


def _wait_postgres_down(seconds: float = 30) -> bool:
    """Wait until the port really refuses connections; a graceful stop is not instant."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", 55432), timeout=1).close()
        except OSError:
            return True
        time.sleep(0.2)
    return False


def test_api_retries_when_postgres_is_unavailable_at_startup(targets) -> None:
    postgres = compose_container("postgres-test")
    api = compose_container("api-test")
    before = restart_count(api)

    docker("stop", "-t", "5", postgres)
    recovered = False
    try:
        assert _wait_postgres_down(), "PostgreSQL was still accepting connections"
        docker("restart", api)

        assert _wait_status(f"{targets.api_url}/healthz", 200, 60), (
            "the API did not serve liveness while PostgreSQL was down"
        )
        time.sleep(6)                                   # long enough for a crash-loop to show up
        assert restart_count(api) == before, "the API restarted instead of retrying startup"
        assert _status(f"{targets.api_url}/readyz") == 503, "readiness must be false without PostgreSQL"

        logs = docker("logs", "--tail", "200", api)
        assert "api_startup_retry" in logs, logs[-2000:]
    finally:
        # Always restore the disposable stack, even when an assertion above failed.
        docker("start", postgres)
        recovered = _wait_status(f"{targets.api_url}/readyz", 200, 180)

    assert recovered, "the API did not become ready after PostgreSQL returned"
    assert restart_count(api) == before
