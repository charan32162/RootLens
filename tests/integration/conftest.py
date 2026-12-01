"""Shared fixtures for the mandatory Stage 2 integration profile.

These tests require the disposable services defined in
infra/docker/docker-compose.integration.yml. Missing variables or an unreachable
service are failures, never skips.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import pytest
from sqlalchemy.engine import URL, make_url

from tests.adapters.test_optional_integrations import assert_safe_reset_target

EXPECTED_CONTRACT_DB = "rootlens_stage2_contract_test"
EXPECTED_APP_DB = "rootlens_stage2_app_test"
EXPECTED_PG_HOST = "127.0.0.1"
EXPECTED_PG_PORT = 55432
EXPECTED_REDIS_HOST = "127.0.0.1"
EXPECTED_REDIS_PORT = 56379
EXPECTED_REDIS_PASSWORD = "stage2-test-only-redis"
EXPECTED_API_HOST = "127.0.0.1"
EXPECTED_API_PORT = 18000


@dataclass(frozen=True)
class TestTargets:
    contract_url: URL
    app_url: URL
    test_redis_url: str
    app_redis_url: str
    api_url: str
    admin_password: str
    contract_db: str
    app_db: str


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"integration profile requires {name}; run scripts/run_integration_tests.cmd"
        )
    return value


def validate_postgres_url(name: str, expected_db: str) -> URL:
    url = make_url(require_env(name))
    if url.get_backend_name() != "postgresql":
        raise AssertionError(f"{name} must use the PostgreSQL backend")
    if url.host != EXPECTED_PG_HOST or url.port != EXPECTED_PG_PORT:
        raise AssertionError(
            f"{name} must target the disposable test service "
            f"{EXPECTED_PG_HOST}:{EXPECTED_PG_PORT}, not {url.host}:{url.port}"
        )
    if url.database != expected_db:
        raise AssertionError(f"{name} must target database {expected_db!r}")
    if not url.username:
        raise AssertionError(f"{name} must include a PostgreSQL user")
    return url


def validate_redis_url(name: str, expected_db: int) -> str:
    raw = require_env(name)
    parts = urlsplit(raw)
    if parts.scheme != "redis":
        raise AssertionError(f"{name} must use redis://")
    if parts.hostname != EXPECTED_REDIS_HOST or parts.port != EXPECTED_REDIS_PORT:
        raise AssertionError(
            f"{name} must target the disposable test service "
            f"{EXPECTED_REDIS_HOST}:{EXPECTED_REDIS_PORT}"
        )
    if parts.path not in ("", f"/{expected_db}"):
        raise AssertionError(f"{name} must target Redis database {expected_db}")
    if not parts.password:
        raise AssertionError(f"{name} must include the disposable Redis password (AUTH is mandatory)")
    if parts.password != EXPECTED_REDIS_PASSWORD:
        raise AssertionError(f"{name} must use the integration stack's Redis password")
    return raw


def postgres_connect(url: URL, *, database: str | None = None):
    import psycopg

    kwargs: dict[str, object] = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "dbname": database or url.database,
        "connect_timeout": 5,
    }
    if url.password:
        kwargs["password"] = url.password
    return psycopg.connect(**kwargs)


def reset_contract_schema(url: URL) -> None:
    """Drop/recreate only the explicitly isolated contract database."""
    from rootlens.integrations import sqlalchemy_models as models
    from rootlens.integrations.sqlalchemy_repository import make_session_factory

    assert_safe_reset_target(
        url.render_as_string(hide_password=False),
        require_isolated_host=True,
    )
    session_factory = make_session_factory(
        url.render_as_string(hide_password=False),
        create_schema=False,
    )
    engine = session_factory.kw["bind"]
    models.Base.metadata.drop_all(engine)
    models.Base.metadata.create_all(engine)


def flush_test_redis(url: str) -> None:
    import redis

    client = redis.Redis.from_url(url, decode_responses=True)
    client.flushdb()
    client.close()


@pytest.fixture(scope="session")
def targets() -> TestTargets:
    contract_url = validate_postgres_url(
        "ROOTLENS_TEST_DATABASE_URL",
        EXPECTED_CONTRACT_DB,
    )
    app_url = validate_postgres_url(
        "ROOTLENS_TEST_APP_DATABASE_URL",
        EXPECTED_APP_DB,
    )
    test_redis_url = validate_redis_url("ROOTLENS_TEST_REDIS_URL", 15)
    app_redis_url = validate_redis_url("ROOTLENS_TEST_APP_REDIS_URL", 0)
    api_url = require_env("ROOTLENS_TEST_API_URL").rstrip("/")
    api_parts = urlsplit(api_url)
    if (
        api_parts.scheme != "http"
        or api_parts.hostname != EXPECTED_API_HOST
        or api_parts.port != EXPECTED_API_PORT
    ):
        raise AssertionError(
            f"ROOTLENS_TEST_API_URL must be "
            f"http://{EXPECTED_API_HOST}:{EXPECTED_API_PORT}"
        )

    admin_password = require_env("ROOTLENS_TEST_ADMIN_PASSWORD")
    assert_safe_reset_target(
        contract_url.render_as_string(hide_password=False),
        require_isolated_host=True,
    )

    # Both databases must be reachable and report the expected names. This is
    # checked here as well as in test_00 so every test starts with the same
    # isolation guarantee.
    for url, expected in ((contract_url, EXPECTED_CONTRACT_DB), (app_url, EXPECTED_APP_DB)):
        with postgres_connect(url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_database(), current_user")
                database, _user = cursor.fetchone()
                assert database == expected

    import redis

    for raw_url, expected_db in ((test_redis_url, 15), (app_redis_url, 0)):
        client = redis.Redis.from_url(raw_url, decode_responses=True)
        try:
            assert client.ping() is True
            assert client.connection_pool.connection_kwargs["db"] == expected_db
            # Disposable services only: start every session from an empty queue, even though the
            # Redis AOF volume now survives between runs.
            client.flushdb()
        finally:
            client.close()

    import httpx

    response = httpx.get(f"{api_url}/readyz", timeout=10)
    assert response.status_code == 200, response.text

    return TestTargets(
        contract_url=contract_url,
        app_url=app_url,
        test_redis_url=test_redis_url,
        app_redis_url=app_redis_url,
        api_url=api_url,
        admin_password=admin_password,
        contract_db=EXPECTED_CONTRACT_DB,
        app_db=EXPECTED_APP_DB,
    )


@pytest.fixture
def clean_contract_schema(targets: TestTargets) -> None:
    reset_contract_schema(targets.contract_url)


def build_test_core(targets: TestTargets, *, database_url=None, redis_url: str | None = None,
                    visibility_timeout_s: float | None = None, create_schema: bool = False):
    """A real core against the disposable services; no development service or credential is involved."""
    from rootlens.integrations.bootstrap import build_core_from_env

    env = {
        "ROOTLENS_DATABASE_URL": (database_url or targets.contract_url).render_as_string(
            hide_password=False
        ),
        "ROOTLENS_REDIS_URL": redis_url or targets.test_redis_url,
        "ROOTLENS_LLM_PROVIDER": "mock",
        "ROOTLENS_LLM_MODEL": "mock-1",
        "ROOTLENS_CLOCK_EPOCH": "2026-01-01T00:00:00+00:00",
        "ROOTLENS_SIM_SPEED": "20",
        "ROOTLENS_JWT_SECRET": "integration-test-only-secret-0123456789",
    }
    if visibility_timeout_s is not None:
        env["ROOTLENS_QUEUE_VISIBILITY_TIMEOUT_S"] = str(visibility_timeout_s)
    core, _settings = build_core_from_env(env, create_schema=create_schema)
    return core


COMPOSE_PROJECT = "rootlens-stage2-it"


def docker(*args: str) -> str:
    """Run a docker CLI command; every caller targets a container of the disposable test project."""
    import subprocess

    proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {proc.stderr.strip()}")
    # Container stdout and stderr are separate streams. Log assertions need both: uvicorn writes
    # access lines to stdout while the structured application logs go to stderr.
    return "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)


def compose_container(service: str) -> str:
    names = docker(
        "ps", "-a",
        "--filter", f"label=com.docker.compose.project={COMPOSE_PROJECT}",
        "--filter", f"label=com.docker.compose.service={service}",
        "--format", "{{.Names}}",
    )
    if not names:
        raise AssertionError(f"no container found for test service {service!r}")
    return names.splitlines()[0]


def restart_count(container: str) -> int:
    return int(docker("inspect", "--format", "{{.RestartCount}}", container))


@pytest.fixture
def api_client(targets: TestTargets):
    import httpx

    with httpx.Client(base_url=targets.api_url, timeout=15) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": targets.admin_password},
        )
        assert login.status_code == 200, login.text
        client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        yield client
