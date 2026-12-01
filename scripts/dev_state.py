"""Record and compare development PostgreSQL/Redis state without exposing values.

This helper is intentionally separate from the integration stack. It talks only
to the running development Compose containers (project label `rootlens`) and
records counts plus deterministic content digests. It never prints credentials
or row data.

    python scripts/dev_state.py snapshot artifacts/integration/dev-state-before.json
    python scripts/dev_state.py compare artifacts/integration/dev-state-before.json artifacts/integration/dev-state-after.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT = "rootlens"
TABLES = (
    "incidents",
    "telemetry_events",
    "incident_events",
    "incident_timeline",
    "investigations",
    "evidence_items",
    "hypotheses",
    "remediation_plans",
    "remediation_actions",
    "approvals",
    "agent_runs",
    "tool_calls",
    "audit_logs",
    "users",
)


def _run(args: list[str], *, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=text,
        check=False,
    )


def _docker_text(args: list[str]) -> str:
    result = _run(args)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"docker {' '.join(args)} failed")
    return result.stdout


def _find_container(service: str) -> str:
    raw = _docker_text(
        [
            "ps",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            "--format",
            '{{.Names}}\t{{.Label "com.docker.compose.service"}}',
        ]
    )
    for line in raw.splitlines():
        name, _tab, found = line.partition("\t")
        if found == service:
            return name
    raise RuntimeError(f"development Compose service {service!r} is not running")


def _container_env(container: str) -> dict[str, str]:
    raw = _docker_text(["inspect", container, "--format", "{{json .Config.Env}}"])
    values: dict[str, str] = {}
    for item in json.loads(raw):
        key, _sep, value = item.partition("=")
        values[key] = value
    return values


def _redis_cli(container: str, *args: str) -> list[str]:
    """redis-cli argv that authenticates with the container's own REDIS_PASSWORD.

The password is expanded inside the container's shell, so this script never puts the secret in
this process's command line, its output, or an exception message.
"""
    script = (
        'exec redis-cli --no-auth-warning ${REDIS_PASSWORD:+-a "$REDIS_PASSWORD"} "$@"'
    )
    return ["exec", container, "sh", "-c", script, "sh", *args]


def _psql(container: str, user: str, database: str, sql: str) -> str:
    return _docker_text(
        [
            "exec",
            container,
            "psql",
            "-U",
            user,
            "-d",
            database,
            "-At",
            "-F",
            "\t",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ]
    ).strip()


def _postgres_snapshot() -> dict[str, Any]:
    container = _find_container("postgres")
    env = _container_env(container)
    user = env.get("POSTGRES_USER", "rootlens")
    database = env.get("POSTGRES_DB", "rootlens")
    version = _psql(container, user, database, "SHOW server_version").splitlines()[0]
    tables: dict[str, dict[str, Any]] = {}
    for table in TABLES:
        value = _psql(
            container,
            user,
            database,
            f"SELECT count(*), coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') "
            f"FROM {table} t",
        )
        count, _tab, digest = value.partition("\t")
        tables[table] = {"rows": int(count), "digest": digest}
    digest_input = json.dumps(
        {"database": database, "version": version, "tables": tables},
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "container": container,
        "database": database,
        "version": version,
        "tables": tables,
        "digest": hashlib.sha256(digest_input.encode()).hexdigest(),
    }


def _redis_snapshot() -> dict[str, Any]:
    container = _find_container("redis")
    info = _docker_text(_redis_cli(container, "INFO", "server"))
    version = "unknown"
    for line in info.splitlines():
        if line.startswith("redis_version:"):
            version = line.split(":", 1)[1].strip()
            break
    keys_raw = _docker_text(_redis_cli(container, "--scan"))
    keys = sorted(key for key in keys_raw.splitlines() if key)
    key_entries = []
    for key in keys:
        dump = _run(_redis_cli(container, "--raw", "DUMP", key), text=False)
        if dump.returncode != 0:
            raise RuntimeError(f"redis DUMP failed for a key in {container}")
        key_entries.append(
            {
                "key": key,
                "digest": hashlib.sha256(key.encode() + b"\0" + dump.stdout).hexdigest(),
            }
        )
    dbsize = int(_docker_text(_redis_cli(container, "DBSIZE")).strip())
    keyspace = _docker_text(_redis_cli(container, "INFO", "keyspace")).strip()
    digest_input = json.dumps(
        {"version": version, "dbsize": dbsize, "keys": key_entries},
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "container": container,
        "version": version,
        "dbsize": dbsize,
        "keys": key_entries,
        "keyspace": keyspace,
        "digest": hashlib.sha256(digest_input.encode()).hexdigest(),
    }


def snapshot() -> dict[str, Any]:
    postgres = _postgres_snapshot()
    redis = _redis_snapshot()
    combined = hashlib.sha256(
        json.dumps(
            {"postgres": postgres["digest"], "redis": redis["digest"]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return {
        "captured_at": datetime.now(UTC).isoformat(),
        "postgres": postgres,
        "redis": redis,
        "combined_digest": combined,
    }


def _without_time(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != "captured_at"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("snapshot", "compare"))
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()

    if args.command == "snapshot":
        if len(args.paths) != 1:
            parser.error("snapshot requires exactly one output path")
        state = snapshot()
        path = Path(args.paths[0])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        print(
            "development state: "
            f"postgres={state['postgres']['digest'][:12]} "
            f"redis={state['redis']['digest'][:12]} "
            f"combined={state['combined_digest'][:12]}"
        )
        return 0

    if len(args.paths) != 2:
        parser.error("compare requires before and after paths")
    before = json.loads(Path(args.paths[0]).read_text(encoding="utf-8"))
    after = json.loads(Path(args.paths[1]).read_text(encoding="utf-8"))
    if _without_time(before) == _without_time(after):
        print(
            "development PostgreSQL/Redis state unchanged: "
            f"combined={after['combined_digest']}"
        )
        return 0

    print("DEVELOPMENT STATE CHANGED", file=sys.stderr)
    if before.get("postgres") != after.get("postgres"):
        print("  PostgreSQL counts/content digest differs", file=sys.stderr)
    if before.get("redis") != after.get("redis"):
        print("  Redis keyspace/content digest differs", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
