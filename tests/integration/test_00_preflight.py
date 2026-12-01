"""Mandatory preflight: prove the test targets are the disposable services.

Configuration validation alone is not enough. These tests connect to the exact
loopback services and verify both databases inside the disposable container.
"""

from __future__ import annotations

import pytest

from tests.adapters.test_optional_integrations import assert_safe_reset_target
from tests.integration.conftest import (
    EXPECTED_APP_DB,
    EXPECTED_CONTRACT_DB,
    EXPECTED_PG_HOST,
    EXPECTED_PG_PORT,
    postgres_connect,
)

pytestmark = pytest.mark.integration


def test_postgres_url_host_and_both_database_names(targets):
    assert targets.contract_url.host == EXPECTED_PG_HOST
    assert targets.contract_url.port == EXPECTED_PG_PORT
    assert targets.contract_url.database == EXPECTED_CONTRACT_DB
    assert targets.app_url.host == EXPECTED_PG_HOST
    assert targets.app_url.port == EXPECTED_PG_PORT
    assert targets.app_url.database == EXPECTED_APP_DB
    assert targets.contract_db != targets.app_db


def test_both_databases_are_initialized_inside_the_test_container(targets):
    for url, expected in (
        (targets.contract_url, EXPECTED_CONTRACT_DB),
        (targets.app_url, EXPECTED_APP_DB),
    ):
        with postgres_connect(url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_database(), current_user")
                database, user = cursor.fetchone()
                assert database == expected
                assert user == "rootlens_test"
                cursor.execute("SELECT 1")
                assert cursor.fetchone()[0] == 1

    with postgres_connect(targets.contract_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT datname FROM pg_database WHERE datname IN (%s, %s) ORDER BY datname",
                (EXPECTED_APP_DB, EXPECTED_CONTRACT_DB),
            )
            assert [row[0] for row in cursor.fetchall()] == [
                EXPECTED_APP_DB,
                EXPECTED_CONTRACT_DB,
            ]


def test_postgres_server_version_and_isolation_guard(targets):
    with postgres_connect(targets.contract_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SHOW server_version")
            version = cursor.fetchone()[0]
            assert version.startswith("16.")

    assert_safe_reset_target(
        targets.contract_url.render_as_string(hide_password=False),
        require_isolated_host=True,
    )

    lookalike = "postgresql+psycopg://rootlens_test@127.0.0.1:5432/rootlens_stage2_contract_test"
    with pytest.raises(RuntimeError, match="disposable test service|isolated"):
        assert_safe_reset_target(lookalike, require_isolated_host=True)


def test_redis_is_the_isolated_service(targets):
    import redis

    for raw_url, expected_db in ((targets.test_redis_url, 15), (targets.app_redis_url, 0)):
        client = redis.Redis.from_url(raw_url, decode_responses=True)
        try:
            assert client.ping() is True
            assert client.connection_pool.connection_kwargs["host"] == "127.0.0.1"
            assert client.connection_pool.connection_kwargs["port"] == 56379
            assert client.connection_pool.connection_kwargs["db"] == expected_db
        finally:
            client.close()


def test_live_api_is_ready_and_admin_can_sign_in(targets):
    import httpx

    with httpx.Client(base_url=targets.api_url, timeout=10) as client:
        response = client.get("/readyz")
        assert response.status_code == 200
        assert response.json()["status"] == "ready"

        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": targets.admin_password},
        )
        assert login.status_code == 200
        assert login.json()["access_token"]
