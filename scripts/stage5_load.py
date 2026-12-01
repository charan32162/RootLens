"""Bounded Stage 5 load runner.

    .venv/Scripts/python.exe scripts/stage5_load.py --scenario a
    .venv/Scripts/python.exe scripts/stage5_load.py --scenario c --workers 3
    .venv/Scripts/python.exe scripts/stage5_load.py --scenario e --duration 480 --rate 2

Every run:
1. passes the isolation gate (`stage5_guard`), which refuses any target that is not the
   disposable `rootlens-stage5-load` stack;
2. recreates only that project's containers (no `-v`), flushes its disposable Redis, and waits
   for `/readyz`;
3. offers a bounded, configurable workload of independent incidents via `POST /api/v1/incidents`;
4. samples API readiness latency, queue backlog, outbox backlog, container CPU/memory and
   incident states while polling for terminal states;
5. asserts the safety invariants (audit chain, no duplicate executed action per incident) and
   writes every raw number to `artifacts/stage5/<tag>.json`.

No command in this file references the development Compose project, its database or its volumes.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import stage5_guard as guard  # local script import (sys.path set above)

QUEUE = "incidents"
STREAM_KEY = f"rootlens:q:{QUEUE}"
TERMINAL = {"RECOVERED", "ESCALATED", "FAILED"}

SCENARIOS: dict[str, dict[str, Any]] = {
    "a": {"incidents": 10, "workers": 1, "concurrency": 1, "timeout": 120, "label": "baseline-sequential"},
    "b": {"incidents": 50, "workers": 2, "concurrency": 5, "timeout": 300, "label": "moderate"},
    "c": {"incidents": 100, "workers": 3, "concurrency": 10, "timeout": 480, "label": "higher-bounded"},
    "d": {"incidents": 50, "workers": 2, "concurrency": 20, "timeout": 240, "label": "burst"},
    "e": {"incidents": 960, "workers": 3, "concurrency": 5, "timeout": 300, "rate": 2.0,
          "duration": 480, "label": "sustained"},
}


# ---------------------------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def save(path: Path, result: dict[str, Any]) -> None:
    """Write the artifact at every phase boundary, so an interrupted run still leaves evidence."""
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(pct / 100 * len(ordered)) - 1))
    return round(ordered[index], 3)


def latency_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "min_ms": round(min(values), 1),
        "p50_ms": percentile(values, 50),
        "p95_ms": percentile(values, 95),
        "p99_ms": percentile(values, 99),
        "max_ms": round(max(values), 1),
        "mean_ms": round(sum(values) / len(values), 1),
    }


def run(args: list[str], *, timeout: int = 600, check: bool = False) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:4])} failed: {proc.stderr.strip()[:400]}")
    return proc


def psql(sql: str) -> list[list[str]]:
    proc = guard.compose(
        "exec", "-T", "postgres-load", "psql", "-U", "rootlens_load", "-d", "rootlens_stage5_load",
        "-At", "-F", "|", "-c", sql, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed: {proc.stderr.strip()[:300]}")
    return [line.split("|") for line in proc.stdout.strip().splitlines() if line]


def redis_raw(*args: str) -> list[str]:
    # REDISCLI_AUTH keeps the password out of argv in every process that redis-cli starts.
    script = 'exec redis-cli --no-auth-warning --raw "$@"'
    proc = run(
        ["docker", "exec", "-e", "REDISCLI_AUTH=stage5-load-only-redis", guard.container("redis-load"),
         "sh", "-c", script, "sh", *args],
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"redis-cli failed: {proc.stderr.strip()[:300]}")
    return [line for line in proc.stdout.splitlines() if line != ""]


def redis_counts() -> dict[str, int]:
    try:
        xlen = int(redis_raw("XLEN", STREAM_KEY)[0])
    except (IndexError, ValueError):
        xlen = 0
    pending = lag = 0
    try:
        tokens = redis_raw("XINFO", "GROUPS", STREAM_KEY)
        for i in range(0, len(tokens) - 1, 2):
            if tokens[i] == "pending":
                pending = int(tokens[i + 1])
            elif tokens[i] == "lag" and tokens[i + 1] not in ("nil", ""):
                lag = int(tokens[i + 1])
    except (RuntimeError, ValueError):
        pass
    return {"xlen": xlen, "pending": pending, "lag": lag}


def container_map(*, retry: bool = True) -> dict[str, str]:
    """container name -> compose service, resolved once so sampling stays cheap.

    The sampler passes retry=False: a sampling thread must never block on the load runner's long
    Docker retry budget, or it silently records nothing for the whole run.
    """
    return {name: service for service in guard.project_containers(retry=retry)
            for name in guard.replicas(service, retry=retry)}


def container_stats(by_name: dict[str, str]) -> dict[str, dict[str, Any]]:
    proc = run(["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}"], timeout=20)
    if proc.returncode != 0:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        fields = line.split("|")
        if len(fields) != 3:
            continue
        name, cpu, mem = fields
        service = by_name.get(name)
        if service is None:
            continue
        used_mb = None
        try:
            used = mem.split("/")[0].strip()
            scale = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}.get(used[-3:], 1)
            used_mb = round(float(used[:-3]) * scale, 2)
        except (AttributeError, ValueError):
            pass
        out[service] = {"cpu_pct": float(cpu.rstrip("%")) if cpu else None, "mem_mb": used_mb,
                        "mem_usage": mem.strip() if mem else None}
    return out


def db_counts() -> dict[str, Any]:
    incidents = {state: int(count) for state, count in psql("SELECT state, count(*) FROM incidents GROUP BY state")}
    outbox = {status: int(count) for status, count in psql("SELECT status, count(*) FROM outbox_events GROUP BY status")}
    return {"incidents": incidents, "outbox": outbox}


# ---------------------------------------------------------------------------------------------
# HTTP client (stdlib; thread-local keep-alive, bounded retry on 429)
# ---------------------------------------------------------------------------------------------
class Api:
    def __init__(self, base_url: str, *, timeout: float = 30.0) -> None:
        parts = urlsplit(base_url)
        self.host, self.port = parts.hostname or "127.0.0.1", parts.port or 80
        self.timeout = timeout
        self._local = threading.local()
        self._lock = threading.Lock()
        self.status_counts: dict[int, int] = {}
        self.rate_limited = 0
        self.reauths = 0
        self._password: str | None = None
        self._token: str | None = None

    def _connection(self) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            self._local.conn = conn
        return conn

    def _drop(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        self._local.conn = None

    def request(self, method: str, path: str, body: dict[str, Any] | None = None,
                token: str | None = None) -> tuple[int, Any, float]:
        """Send one request, re-authenticating once on 401.

        The load profile runs a 20x simulated clock, so the 1 h token TTL is 3 real minutes and
        a long run must refresh its own credential rather than fail every poll after that.
        """
        token = self._token or token
        status, payload, elapsed = self._request_once(method, path, body, token)
        if status == 401 and self._password and path != "/api/v1/auth/login":
            self._token = self._login(self._password)
            self.reauths += 1
            status, payload, elapsed = self._request_once(method, path, body, self._token)
        return status, payload, elapsed

    def _request_once(self, method: str, path: str, body: dict[str, Any] | None,
                      token: str | None) -> tuple[int, Any, float]:
        payload = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        started = time.perf_counter()
        for attempt in range(2):
            conn = self._connection()
            try:
                conn.request(method, path, body=payload, headers=headers)
                response = conn.getresponse()
                raw = response.read()
                elapsed = (time.perf_counter() - started) * 1000
                try:
                    parsed = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    parsed = raw.decode(errors="replace")
                with self._lock:
                    self.status_counts[response.status] = self.status_counts.get(response.status, 0) + 1
                return response.status, parsed, elapsed
            except (ConnectionError, OSError, http.client.HTTPException):
                self._drop()
                if attempt == 1:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def login(self, password: str) -> str:
        self._password = password
        self._token = self._login(password)
        return self._token

    def _login(self, password: str) -> str:
        status, body, _ = self._request_once("POST", "/api/v1/auth/login",
                                             {"username": "admin", "password": password}, None)
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"login failed with HTTP {status}")
        return str(body["access_token"])

    def post_incident(self, token: str, *, sequence: int, scenario: str) -> tuple[str, float]:
        body = {
            "source": "payment-api",
            "event_type": "http_5xx_spike",
            "severity": "high",
            "metadata": {"load_scenario": scenario, "sequence": sequence},
        }
        for attempt in range(8):
            status, payload, elapsed = self.request("POST", "/api/v1/incidents", body, token)
            if status == 201 and isinstance(payload, dict):
                return str(payload["incident_id"]), elapsed
            if status == 429:
                with self._lock:
                    self.rate_limited += 1
                time.sleep(0.25 * (attempt + 1))
                continue
            raise RuntimeError(f"incident creation failed with HTTP {status}: {str(payload)[:200]}")
        raise RuntimeError("incident creation kept being rate-limited")


# ---------------------------------------------------------------------------------------------
# sampling
# ---------------------------------------------------------------------------------------------
class Sampler(threading.Thread):
    def __init__(self, api: Api, *, interval: float = 2.0) -> None:
        super().__init__(name="stage5-sampler", daemon=True)
        self.api = api
        self.interval = interval
        self.stop = threading.Event()
        self.samples: list[dict[str, Any]] = []
        self.ready_latencies: list[float] = []
        self._db_tick = 0
        self._names: dict[str, str] = {}

    def run(self) -> None:
        while not self.stop.wait(self.interval):
            sample: dict[str, Any] = {"t": round(time.time(), 3)}
            try:
                status, _body, elapsed = self.api.request("GET", "/readyz")
                sample["readyz_status"] = status
                sample["readyz_ms"] = round(elapsed, 1)
                self.ready_latencies.append(elapsed)
            except Exception as exc:  # noqa: BLE001 - sampling must never kill the run
                sample["readyz_error"] = type(exc).__name__
            try:
                if not self._names:
                    self._names = container_map(retry=False)
                sample["containers"] = container_stats(self._names)
            except Exception as exc:  # noqa: BLE001
                sample["stats_error"] = type(exc).__name__
            try:
                sample["queue"] = redis_counts()
            except Exception as exc:  # noqa: BLE001
                sample["queue_error"] = type(exc).__name__
            self._db_tick += 1
            if self._db_tick % 2 == 0:
                try:
                    sample["db"] = db_counts()
                except Exception as exc:  # noqa: BLE001
                    sample["db_error"] = type(exc).__name__
            self.samples.append(sample)


# ---------------------------------------------------------------------------------------------
# stack lifecycle
# ---------------------------------------------------------------------------------------------
def recreate_stack(workers: int, *, build: bool) -> None:
    """Recreate only the disposable project. PostgreSQL is tmpfs, so this resets it."""
    guard.verify_ready_to_run(require=())
    guard.compose("down", "--remove-orphans", timeout=180)
    if build:
        proc = guard.compose("build", "api-load", "worker-load", timeout=900)
        if proc.returncode != 0:
            raise RuntimeError(f"load image build failed: {proc.stderr.strip()[:600]}")
    proc = guard.compose("up", "-d", "--wait", "postgres-load", "redis-load", timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(f"load stack infrastructure failed to start: {proc.stderr.strip()[:600]}")
    guard.compose("exec", "-T", "redis-load", "sh", "-c",
                  'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli FLUSHALL', timeout=60)
    proc = guard.compose("up", "-d", "--wait", "--scale", f"worker-load={workers}",
                         "api-load", "worker-load", timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(f"load stack application failed to start: {proc.stderr.strip()[:600]}")
    guard.check_project(("postgres-load", "redis-load", "api-load", "worker-load"))


def wait_ready(api: Api, timeout: float = 120.0) -> float:
    started = time.monotonic()
    deadline = started + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            status, body, _ = api.request("GET", "/readyz")
            last = (status, body)
            if status == 200:
                return round(time.monotonic() - started, 2)
        except (ConnectionError, OSError, http.client.HTTPException) as exc:
            last = type(exc).__name__
        time.sleep(1.0)
    raise RuntimeError(f"load API did not become ready in {timeout}s (last={last})")


def wait_drain(timeout: float = 30.0) -> dict[str, Any]:
    """After every incident is terminal, wait until the stream has no undelivered/pending work."""
    started = time.monotonic()
    counts = redis_counts()
    while time.monotonic() - started < timeout:
        counts = redis_counts()
        if counts["pending"] == 0 and counts["lag"] == 0:
            break
        time.sleep(0.5)
    return {"seconds": round(time.monotonic() - started, 2), **counts}


def measure_drain(seconds: float = 60.0) -> dict[str, Any]:
    """Backlog clearance rate over a bounded window when the run ended with work still queued."""
    started_at = time.monotonic()
    start = redis_counts()
    backlog_start = start["pending"] + start["lag"]
    time.sleep(seconds)
    end = redis_counts()
    backlog_end = end["pending"] + end["lag"]
    elapsed = time.monotonic() - started_at
    return {
        "window_seconds": round(elapsed, 1),
        "backlog_start": backlog_start,
        "backlog_end": backlog_end,
        "cleared": max(0, backlog_start - backlog_end),
        "clear_rate_per_s": round(max(0, backlog_start - backlog_end) / elapsed, 2) if elapsed else None,
    }


def wait_for_workers(workers: int, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = guard.replicas("worker-load")
        if len(running) >= workers:
            return
        time.sleep(1.5)
    raise RuntimeError(f"expected {workers} worker containers, found {len(guard.replicas('worker-load'))}")


# ---------------------------------------------------------------------------------------------
# workload
# ---------------------------------------------------------------------------------------------
def offer_incidents(api: Api, token: str, *, scenario: str, count: int, concurrency: int,
                    rate: float | None, duration: float | None) -> dict[str, Any]:
    latencies: list[float] = []
    posted: list[tuple[str, float]] = []
    errors: list[str] = []
    lock = threading.Lock()

    def offer(sequence: int) -> None:
        try:
            incident_id, elapsed = api.post_incident(token, sequence=sequence, scenario=scenario)
        except Exception as exc:  # noqa: BLE001 - recorded as an error, the run continues
            with lock:
                errors.append(f"{type(exc).__name__}: {exc}"[:200])
            return
        with lock:
            latencies.append(elapsed)
            posted.append((incident_id, time.time()))

    if rate is None:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            list(pool.map(offer, range(count)))
    else:
        started = time.monotonic()
        sequence = 0
        next_at = started
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            while sequence < count:
                if duration is not None and time.monotonic() - started >= duration:
                    break
                delay = next_at - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                pool.submit(offer, sequence)
                sequence += 1
                next_at += 1.0 / rate
            pool.shutdown(wait=True)
    return {
        "requested": count if rate is None else None,
        "attempted": count,
        "accepted": len(posted),
        "errors": errors[:20],
        "error_count": len(errors),
        "api_latency": latency_summary(latencies),
        "posted": posted,
    }


def wait_terminal(api: Api, token: str, posted: list[tuple[str, float]], *, scenario: str,
                  timeout: float, auto_approve: bool) -> dict[str, Any]:
    if not posted:
        return {"completed": 0, "states": {}, "e2e": latency_summary([]), "pending_ids": []}
    posted_at = dict(posted)
    pending = set(posted_at)
    completed_at: dict[str, float] = {}
    states: dict[str, str] = {}
    approvals_decided = 0
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        status, body, _ = api.request("GET", "/api/v1/incidents", token=token)
        if status != 200 or not isinstance(body, list):
            time.sleep(1.0)
            continue
        seen = {item["id"]: item["state"] for item in body if item.get("id")}
        for incident_id in list(pending):
            state = seen.get(incident_id)
            if state is None:
                continue
            states[incident_id] = state
            if state in TERMINAL:
                completed_at[incident_id] = time.time()
                pending.discard(incident_id)
        if auto_approve and pending:
            for incident_id in list(pending):
                if states.get(incident_id) != "WAITING_FOR_APPROVAL":
                    continue
                approvals_decided += _decide_pending(api, token, incident_id)
        time.sleep(1.0)
    e2e = [round((completed_at[i] - posted_at[i]) * 1000, 1) for i in completed_at]
    return {
        "completed": len(completed_at),
        "states": states,
        "e2e": latency_summary(e2e),
        "pending_ids": sorted(pending)[:20],
        "pending_count": len(pending),
        "approvals_decided": approvals_decided,
    }


def _decide_pending(api: Api, token: str, incident_id: str) -> int:
    status, detail, _ = api.request("GET", f"/api/v1/incidents/{incident_id}", token=token)
    if status != 200 or not isinstance(detail, dict):
        return 0
    decided = 0
    for approval in detail.get("approvals") or []:
        if approval.get("status") != "PENDING":
            continue
        code, _body, _elapsed = api.request(
            "POST", f"/api/v1/incidents/{incident_id}/approve",
            {"approval_id": approval["id"], "approve": True, "comment": "stage5 load test"}, token,
        )
        if code == 200:
            decided += 1
    return decided


# ---------------------------------------------------------------------------------------------
# assertions / final evidence
# ---------------------------------------------------------------------------------------------
def audit_chain_ok() -> dict[str, Any]:
    import psycopg

    from rootlens.audit import verify_chain

    parts = urlsplit(guard.DATABASE_URL.replace("postgresql+psycopg", "postgresql", 1))
    conn = psycopg.connect(host=parts.hostname, port=parts.port, user=parts.username,
                           password=parts.password, dbname=parts.path.lstrip("/"), connect_timeout=5)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, timestamp, actor, action, outcome, resource_type, resource_id, "
                "incident_id, details, prev_hash, hash FROM audit_logs ORDER BY seq"
            )
            rows = [
                {"id": r[0], "timestamp": r[1], "actor": r[2], "action": r[3], "outcome": r[4],
                 "resource_type": r[5], "resource_id": r[6], "incident_id": r[7],
                 "details": dict(r[8] or {}), "prev_hash": r[9], "hash": r[10]}
                for r in cur.fetchall()
            ]
    finally:
        conn.close()
    return {"records": len(rows), "verified": verify_chain(rows)}


def final_evidence() -> dict[str, Any]:
    incidents = {state: int(count) for state, count in psql("SELECT state, count(*) FROM incidents GROUP BY state")}
    outbox = {status: int(count) for status, count in psql("SELECT status, count(*) FROM outbox_events GROUP BY status")}
    actions = int(psql("SELECT count(*) FROM remediation_actions")[0][0])
    executed = int(psql("SELECT count(*) FROM remediation_actions WHERE status IN ('SUCCEEDED','FAILED')")[0][0])
    duplicate_actions = [
        {"incident_id": row[0], "fingerprint": row[1], "count": int(row[2])}
        for row in psql(
            "SELECT p.incident_id, a.fingerprint, count(*) FROM remediation_actions a "
            "JOIN remediation_plans p ON p.id = a.plan_id "
            "WHERE a.status IN ('SUCCEEDED','FAILED') GROUP BY 1,2 HAVING count(*) > 1"
        )
    ]
    orphan_incidents = [
        row[0] for row in psql(
            "SELECT i.id FROM incidents i LEFT JOIN outbox_events o "
            "ON o.event_key = 'incident:' || i.id || ':queued' WHERE o.seq IS NULL"
        )
    ]
    dispatch_lag = psql(
        "SELECT coalesce(round(extract(epoch FROM percentile_cont(0.5) WITHIN GROUP "
        "(ORDER BY dispatched_at - created_at) * 1000)::numeric, 1), -1) "
        "FROM outbox_events WHERE dispatched_at IS NOT NULL AND created_at IS NOT NULL"
    )[0][0]
    dead_letters = len(redis_raw("LRANGE", "rootlens:q:dead-letter", "0", "-1"))
    # Server-side processing time only (terminal - created), converted from the 20x simulated clock.
    processing = [float(row[0]) for row in psql(
        "SELECT round(extract(epoch FROM (resolved_at - created_at)) * 1000 / 20) "
        "FROM incidents WHERE resolved_at IS NOT NULL"
    ) if row and row[0]]
    return {
        "incidents": incidents,
        "outbox": outbox,
        "incident_processing_ms": latency_summary(processing),
        "remediation_actions": actions,
        "remediation_settled": executed,
        "duplicate_executed_actions": duplicate_actions,
        "incidents_without_outbox_intent": orphan_incidents,
        "outbox_dispatch_lag_p50_ms": float(dispatch_lag),
        "dead_letters": dead_letters,
        "queue": redis_counts(),
        "audit": audit_chain_ok(),
    }


def dev_digest(path: Path) -> str:
    """Development-state digest, read-only. Never used to write anything."""
    proc = run([sys.executable, str(ROOT / "scripts" / "dev_state.py"), "snapshot", str(path)], timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"development snapshot failed: {proc.stderr.strip()[:300]}")
    data = json.loads(path.read_text(encoding="utf-8"))
    return str(data["combined_digest"])


# Keys the running development worker legitimately creates, renews or trims. A change here is
# operational churn, not a change to development data.
TRANSPORT_PREFIXES = ("rootlens:q:", "rootlens:lock:", "rootlens:lockseq:", "rootlens:retries:",
                      "rootlens:event:")


def compare_dev_states(before_path: Path, after_path: Path) -> dict[str, Any]:
    """PostgreSQL is the source of truth and must be byte-identical; Redis transport may churn."""
    before = json.loads(before_path.read_text(encoding="utf-8"))
    after = json.loads(after_path.read_text(encoding="utf-8"))
    postgres_same = before["postgres"] == after["postgres"]
    bkeys = {item["key"]: item["digest"] for item in before["redis"]["keys"]}
    akeys = {item["key"]: item["digest"] for item in after["redis"]["keys"]}
    changed = sorted(k for k in set(bkeys) & set(akeys) if bkeys[k] != akeys[k])
    added = sorted(set(akeys) - set(bkeys))
    removed = sorted(set(bkeys) - set(akeys))
    unexpected = [k for k in changed + added + removed if not k.startswith(TRANSPORT_PREFIXES)]
    return {
        "postgres_unchanged": postgres_same,
        "redis_transport_changed": [k for k in changed + added + removed if k.startswith(TRANSPORT_PREFIXES)],
        "redis_unexpected_changes": unexpected,
        "unchanged": postgres_same and not unexpected,
        "before_digest": before["combined_digest"],
        "after_digest": after["combined_digest"],
    }


# ---------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage 5 bounded load runner")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="a")
    parser.add_argument("--incidents", type=int, default=None)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--rate", type=float, default=None, help="incidents/second (scenario E)")
    parser.add_argument("--duration", type=float, default=None, help="seconds of generation (scenario E)")
    parser.add_argument("--no-auto-approve", action="store_true")
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--keep-stack", action="store_true")
    parser.add_argument("--seed-stack", action="store_true", help="start the stack and exit")
    parser.add_argument("--out", default=None)
    parser.add_argument("--tag", default=None)
    args = parser.parse_args(argv)

    spec = dict(SCENARIOS[args.scenario])
    for key in ("incidents", "workers", "concurrency", "timeout", "rate", "duration"):
        value = getattr(args, key)
        if value is not None:
            spec[key] = int(value) if key == "incidents" or key == "workers" or key == "concurrency" else value

    tag = args.tag or f"scenario-{args.scenario}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    out_path = Path(args.out) if args.out else ROOT / "artifacts" / "stage5" / f"{tag}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {
        "stage": 5,
        "tag": tag,
        "scenario": args.scenario,
        "label": spec.get("label"),
        "started_at": now_iso(),
        "spec": {k: v for k, v in spec.items() if k != "label"},
        "isolation": guard.describe_targets(),
    }

    digest_before = dev_digest(ROOT / "artifacts" / "stage5" / "dev-state-before.json")
    result["dev_state_digest_before"] = digest_before

    api = Api(guard.API_URL, timeout=60)
    try:
        guard.check_targets()
        recreate_stack(int(spec["workers"]), build=not args.no_build)
        wait_for_workers(int(spec["workers"]))
        result["ready_seconds"] = wait_ready(api)
        if args.seed_stack:
            result["status"] = "seeded"
            result["finished_at"] = now_iso()
            save(out_path, result)
            print(f"stack seeded in {result['ready_seconds']}s: {out_path}")
            return 0

        token = api.login(guard.ADMIN_PASSWORD)
        sampler = Sampler(api)
        sampler.start()

        generation_started = time.monotonic()
        offered = offer_incidents(
            api, token, scenario=args.scenario, count=int(spec["incidents"]),
            concurrency=int(spec["concurrency"]), rate=spec.get("rate"), duration=spec.get("duration"),
        )
        generation_seconds = round(time.monotonic() - generation_started, 2)
        result["generation_seconds"] = generation_seconds
        result["generation_incidents_per_s"] = round(offered["accepted"] / generation_seconds, 2) if generation_seconds else None
        result["api_ingest"] = {"latency": offered["api_latency"], "accepted": offered["accepted"],
                                "errors": offered["errors"], "error_count": offered["error_count"],
                                "http_status_counts": dict(api.status_counts),
                                "rate_limited_retries": api.rate_limited}
        result["generation_seconds"] = generation_seconds
        result["status"] = "generated"
        save(out_path, result)

        outcome = wait_terminal(api, token, offered["posted"], scenario=args.scenario,
                                timeout=float(spec["timeout"]), auto_approve=not args.no_auto_approve)
        result["completion"] = outcome
        if outcome.get("pending_count", 0) == 0:
            result["queue_drain"] = wait_drain()
        else:
            # The offered load outlived its processing budget: measure how fast the backlog clears.
            result["queue_drain"] = measure_drain(60.0)

        sampler.stop.set()
        sampler.join(timeout=10)
        result["samples"] = sampler.samples
        result["readyz_probe"] = latency_summary(sampler.ready_latencies)
        result["final"] = final_evidence()
        result["status"] = "complete"
        save(out_path, result)
    except Exception as exc:  # noqa: BLE001 - record the failure, never mask it
        result["error"] = f"{type(exc).__name__}: {exc}"[:800]
        result["status"] = "failed"
        result["finished_at"] = now_iso()
        save(out_path, result)
        print(f"LOAD RUN FAILED: {result['error']}\nartifact: {out_path}", file=sys.stderr)
        if not args.keep_stack:
            guard.compose("down", "--remove-orphans", timeout=180)
        return 1
    finally:
        if not args.keep_stack:
            try:
                guard.compose("down", "--remove-orphans", timeout=180)
            except Exception as exc:  # noqa: BLE001 - teardown must not hide the run's own result
                print(f"[stage5] teardown failed: {type(exc).__name__}", file=sys.stderr)
        try:
            digest_after = dev_digest(ROOT / "artifacts" / "stage5" / "dev-state-after.json")
            result["dev_state_digest_after"] = digest_after
            result["dev_state_comparison"] = compare_dev_states(
                ROOT / "artifacts" / "stage5" / "dev-state-before.json",
                ROOT / "artifacts" / "stage5" / "dev-state-after.json",
            )
            result["dev_state_unchanged"] = result["dev_state_comparison"]["unchanged"]
        except Exception as exc:  # noqa: BLE001
            result["dev_state_error"] = type(exc).__name__
        result["finished_at"] = now_iso()
        save(out_path, result)

    final = result.get("final", {})
    summary = {
        "tag": tag,
        "accepted": result.get("api_ingest", {}).get("accepted"),
        "ingest_p50_ms": result.get("api_ingest", {}).get("latency", {}).get("p50_ms"),
        "ingest_p95_ms": result.get("api_ingest", {}).get("latency", {}).get("p95_ms"),
        "ingest_p99_ms": result.get("api_ingest", {}).get("latency", {}).get("p99_ms"),
        "e2e_p50_ms": result.get("completion", {}).get("e2e", {}).get("p50_ms"),
        "e2e_p95_ms": result.get("completion", {}).get("e2e", {}).get("p95_ms"),
        "e2e_p99_ms": result.get("completion", {}).get("e2e", {}).get("p99_ms"),
        "completed": result.get("completion", {}).get("completed"),
        "pending": result.get("completion", {}).get("pending_count"),
        "incident_states": final.get("incidents"),
        "outbox": final.get("outbox"),
        "audit_verified": final.get("audit", {}).get("verified"),
        "duplicate_actions": final.get("duplicate_executed_actions"),
        "orphan_incidents": len(final.get("incidents_without_outbox_intent") or []),
        "dev_state_unchanged": result.get("dev_state_unchanged"),
        "dev_state_comparison": result.get("dev_state_comparison"),
        "queue_drain": result.get("queue_drain"),
        "artifact": str(out_path),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
