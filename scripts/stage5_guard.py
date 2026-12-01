"""Fail-closed isolation gate for Stage 5 load and failure-injection experiments.

Every Stage 5 run calls this module before it sends a request or stops a container. It answers one
question: "is the target provably the disposable load-test stack, and not the development stack?"

The check is a fixed tuple, not a heuristic:

    API    http://127.0.0.1:18001
    PG     postgresql+psycopg://...@127.0.0.1:55433/rootlens_stage5_load
    Redis  redis://:<stage5 load password>@127.0.0.1:56380/0
    Docker compose project = rootlens-stage5-load (labels on every container this module touches)

Anything else aborts with exit code 2 before any side effect. Values are never printed: only the
host/port/database/project identity is reported.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

PROJECT = "rootlens-stage5-load"
COMPOSE_FILE = "infra/docker/docker-compose.loadtest.yml"

EXPECTED_API_HOST = "127.0.0.1"
EXPECTED_API_PORT = 18001
EXPECTED_PG_HOST = "127.0.0.1"
EXPECTED_PG_PORT = 55433
EXPECTED_PG_DATABASE = "rootlens_stage5_load"
EXPECTED_PG_USER = "rootlens_load"
EXPECTED_REDIS_HOST = "127.0.0.1"
EXPECTED_REDIS_PORT = 56380
EXPECTED_REDIS_DB = 0
EXPECTED_REDIS_PASSWORD = "stage5-load-only-redis"

LOAD_SERVICES = ("postgres-load", "redis-load", "api-load", "worker-load")

API_URL = os.environ.get("ROOTLENS_STAGE5_API_URL", f"http://{EXPECTED_API_HOST}:{EXPECTED_API_PORT}")
DATABASE_URL = os.environ.get(
    "ROOTLENS_STAGE5_DATABASE_URL",
    "postgresql+psycopg://rootlens_load:stage5-load-only-postgres"
    f"@{EXPECTED_PG_HOST}:{EXPECTED_PG_PORT}/{EXPECTED_PG_DATABASE}",
)
REDIS_URL = os.environ.get(
    "ROOTLENS_STAGE5_REDIS_URL",
    f"redis://:{EXPECTED_REDIS_PASSWORD}@{EXPECTED_REDIS_HOST}:{EXPECTED_REDIS_PORT}/{EXPECTED_REDIS_DB}",
)
ADMIN_PASSWORD = os.environ.get("ROOTLENS_STAGE5_ADMIN_PASSWORD", "stage5-load-only-admin")


class IsolationError(RuntimeError):
    """The requested target is not the disposable Stage 5 load-test stack."""


def describe_targets() -> str:
    """Identifiers only, never credentials."""
    return (
        f"project={PROJECT} api={API_URL} pg={EXPECTED_PG_HOST}:{EXPECTED_PG_PORT}/{EXPECTED_PG_DATABASE} "
        f"redis={EXPECTED_REDIS_HOST}:{EXPECTED_REDIS_PORT}/{EXPECTED_REDIS_DB}"
    )


def check_targets() -> None:
    api = urlsplit(API_URL)
    if api.scheme != "http" or api.hostname != EXPECTED_API_HOST or api.port != EXPECTED_API_PORT:
        raise IsolationError(
            f"API target must be http://{EXPECTED_API_HOST}:{EXPECTED_API_PORT}; refusing {api.scheme}://{api.hostname}:{api.port}"
        )

    url = urlsplit(DATABASE_URL.replace("postgresql+psycopg", "postgresql", 1))
    database = url.path.lstrip("/")
    if url.scheme not in {"postgresql"}:
        raise IsolationError("database target must use PostgreSQL")
    if url.hostname != EXPECTED_PG_HOST or url.port != EXPECTED_PG_PORT:
        raise IsolationError(
            f"database target must be {EXPECTED_PG_HOST}:{EXPECTED_PG_PORT}; refusing {url.hostname}:{url.port}"
        )
    if database != EXPECTED_PG_DATABASE:
        raise IsolationError(f"database name must be {EXPECTED_PG_DATABASE!r}; refusing {database!r}")
    if url.username != EXPECTED_PG_USER:
        raise IsolationError(f"database user must be {EXPECTED_PG_USER!r}")

    redis = urlsplit(REDIS_URL)
    if redis.scheme != "redis":
        raise IsolationError("Redis target must use redis://")
    if redis.hostname != EXPECTED_REDIS_HOST or redis.port != EXPECTED_REDIS_PORT:
        raise IsolationError(
            f"Redis target must be {EXPECTED_REDIS_HOST}:{EXPECTED_REDIS_PORT}; refusing {redis.hostname}:{redis.port}"
        )
    if (redis.path or "/0").lstrip("/") != str(EXPECTED_REDIS_DB):
        raise IsolationError(f"Redis target must use database {EXPECTED_REDIS_DB}")
    if not redis.password:
        raise IsolationError("Redis target must carry the load-test password (no unauthenticated Redis)")


# Docker CLI calls during a long run can hit a sleeping host or a restarting Docker Desktop. A
# transient transport failure is retried for this long before the run is abandoned, so an
# infrastructure blip does not silently truncate a measurement.
RETRY_SECONDS = float(os.environ.get("ROOTLENS_STAGE5_DOCKER_RETRY_SECONDS", "600"))
_RETRY_MARKERS = (
    "error during connect", "cannot connect", "connection refused", "context deadline exceeded",
    "the system cannot find the file specified", "is not running", "request returned 500",
    "unexpected eof", "i/o timeout", "no such host", "docker daemon",
)


def _transient(stderr: str) -> bool:
    text = stderr.lower()
    return not text or any(marker in text for marker in _RETRY_MARKERS)


def _run(args: list[str], *, timeout: int = 60, retry: bool = True) -> subprocess.CompletedProcess[str]:
    deadline = time.monotonic() + RETRY_SECONDS
    attempts = 0
    while True:
        attempts += 1
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            message = f"timed out after {timeout}s"
        else:
            if proc.returncode == 0:
                return proc
            message = proc.stderr.strip()[:200]
            if not retry or not _transient(proc.stderr):
                return proc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise IsolationError(
                f"docker unavailable after {attempts} attempts ({message or 'no diagnostic'}); "
                "start Docker Desktop and re-run"
            )
        print(f"[stage5] docker transient failure ({message or 'no diagnostic'}); retrying", file=sys.stderr)
        time.sleep(min(5.0, remaining))


def project_containers(*, retry: bool = True) -> dict[str, str]:
    """service -> container name for this chat's disposable load project only."""
    result = _run(
        [
            "docker", "ps", "-a",
            "--filter", f"label=com.docker.compose.project={PROJECT}",
            "--format", '{{.Names}}\t{{.Label "com.docker.compose.service"}}',
        ],
        timeout=15,
        retry=retry,
    )
    if result.returncode != 0:
        raise IsolationError(f"docker ps failed: {result.stderr.strip()[:300]}")
    found: dict[str, str] = {}
    for line in result.stdout.splitlines():
        name, _tab, service = line.partition("\t")
        if not service:
            raise IsolationError("docker ps returned a container without a compose service label")
        found[service] = name
    return found


def replicas(service: str, *, retry: bool = True) -> list[str]:
    """Every running container of one load service (a scaled worker has several)."""
    if service not in LOAD_SERVICES:
        raise IsolationError(f"{service!r} is not a Stage 5 load service")
    result = _run(
        ["docker", "ps",
         "--filter", f"label=com.docker.compose.project={PROJECT}",
         "--filter", f"label=com.docker.compose.service={service}",
         "--format", "{{.Names}}"],
        timeout=15,
        retry=retry,
    )
    if result.returncode != 0:
        raise IsolationError(f"docker ps failed: {result.stderr.strip()[:300]}")
    return [name for name in result.stdout.splitlines() if name]


def container(service: str) -> str:
    """Resolve one load-test container by service label; refuses any other project."""
    found = replicas(service)
    if not found:
        raise IsolationError(f"service {service!r} is not running in project {PROJECT}")
    return found[0]


FAULT_ACTIONS = ("pause", "unpause", "stop", "start", "kill", "restart")


def fault(service: str, action: str, *, timeout: int = 120) -> None:
    """Apply one lifecycle fault to a load container by name. Never touches the development stack."""
    if action not in FAULT_ACTIONS:
        raise IsolationError(f"unsupported fault action {action!r}")
    name = container(service)  # refuses any container outside project rootlens-stage5-load
    proc = _run(["docker", action, name], timeout=timeout)
    if proc.returncode != 0:
        raise IsolationError(f"docker {action} on {service} failed: {proc.stderr.strip()[:300]}")


def check_project(require: tuple[str, ...] = ()) -> dict[str, str]:
    found = project_containers()
    missing = [service for service in require if service not in found]
    if missing:
        raise IsolationError(f"load stack is missing services: {', '.join(missing)}")
    return found


def verify_ready_to_run(require: tuple[str, ...] = ("postgres-load", "redis-load", "api-load")) -> dict[str, str]:
    check_targets()
    return check_project(require)


def compose(*args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    """Compose command pinned to the disposable project; never the development project."""
    check_targets()
    return _run(
        ["docker", "compose", "-f", COMPOSE_FILE, "-p", PROJECT, *args],
        timeout=timeout,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage 5 isolation gate")
    parser.add_argument("command", choices=("check", "container", "containers"))
    parser.add_argument("service", nargs="?")
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            verify_ready_to_run()
            print(f"isolation verified: {describe_targets()}")
            return 0
        if args.command == "container":
            if not args.service:
                parser.error("container requires a service name")
            print(container(args.service))
            return 0
        print(json.dumps(project_containers(), sort_keys=True))
        return 0
    except IsolationError as exc:
        print(f"ISOLATION REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
