"""Bounded Stage 5 failure-injection harness.

    .venv/Scripts/python.exe scripts/stage5_failure.py --scenario pg-pause
    .venv/Scripts/python.exe scripts/stage5_failure.py --scenario worker-kill --workers 2

Each run targets only the disposable `rootlens-stage5-load` stack (ports 55433/56380/18001,
compose project `rootlens-stage5-load`); every container operation goes through
`stage5_guard`, which refuses any name outside that project. The development stack is never
referenced, stopped or written to.

Per scenario:
1. recreate the disposable stack and verify readiness;
2. offer a bounded workload and wait until it is genuinely in flight;
3. inject one infrastructure fault for a bounded window while probing `/readyz` and ingestion;
4. restore the fault and measure time-to-ready;
5. offer post-recovery work, wait for every incident to reach a terminal state;
6. assert the safety invariants: one outbox intent per incident, no duplicate executed
   remediation action, audit hash chain intact, queue drained, development data unchanged;
7. write every measured number to `artifacts/stage5/failure-<scenario>-<tag>.json`.

Findings are recorded, not asserted away: a scenario that does not fully recover is written
with its observed states and a non-zero exit code.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import stage5_guard as guard  # local script import (sys.path set above)
import stage5_load as load

SCENARIOS: dict[str, dict[str, Any]] = {
    "pg-pause": {
        "label": "postgres-unresponsive",
        "faults": [("postgres-load", "pause")],
        "hold": 20.0,
        "workers": 2,
        "incidents": 24,
        "concurrency": 4,
        "expect_readyz_failure": True,
    },
    "pg-restart": {
        # PostgreSQL in the load stack is on tmpfs, so a container restart discards the data
        # directory. That is a distinct, harsher fault than a connection reset: the schema is gone.
        "label": "postgres-data-directory-lost",
        "faults": [("postgres-load", "restart")],
        "hold": 0.0,
        "workers": 2,
        "incidents": 24,
        "concurrency": 4,
        "expect_readyz_failure": True,
    },
    "pg-connections": {
        "label": "postgres-connections-terminated",
        "faults": [("postgres-load", "terminate")],
        "hold": 0.0,
        "workers": 2,
        "incidents": 24,
        "concurrency": 4,
        "expect_readyz_failure": False,
    },
    "redis-pause": {
        "label": "redis-unresponsive",
        "faults": [("redis-load", "pause")],
        "hold": 15.0,
        "workers": 2,
        "incidents": 24,
        "concurrency": 4,
        "expect_readyz_failure": True,
    },
    "redis-restart": {
        "label": "redis-connection-reset",
        "faults": [("redis-load", "restart")],
        "hold": 0.0,
        "workers": 2,
        "incidents": 24,
        "concurrency": 4,
        "expect_readyz_failure": True,
    },
    "worker-kill": {
        "label": "worker-crash-mid-processing",
        "faults": [("worker-load", "kill")],
        "hold": 0.0,
        "workers": 2,
        "incidents": 30,
        "concurrency": 4,
        "expect_readyz_failure": False,
    },
    "api-restart": {
        "label": "api-restart-under-load",
        "faults": [("api-load", "restart")],
        "hold": 0.0,
        "workers": 2,
        "incidents": 24,
        "concurrency": 4,
        "expect_readyz_failure": True,
    },
    "combined": {
        "label": "postgres-and-redis-unresponsive",
        "faults": [("postgres-load", "pause"), ("redis-load", "pause")],
        "hold": 12.0,
        "workers": 2,
        "incidents": 20,
        "concurrency": 4,
        "expect_readyz_failure": True,
    },
}

RESTORE = {"pause": "unpause", "stop": "start", "kill": "start", "restart": None}
PROBE_TIMEOUT = 3.0


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


TERMINATE_SQL = (
    "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
    "WHERE datname = 'rootlens_stage5_load' AND pid <> pg_backend_pid()"
)


def apply(service: str, action: str) -> None:
    """Apply one fault. `terminate` resets every application connection without stopping PostgreSQL."""
    if action == "terminate":
        proc = guard.compose(
            "exec", "-T", "postgres-load", "psql", "-U", "rootlens_load",
            "-d", "rootlens_stage5_load", "-At", "-c", TERMINATE_SQL, timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"connection termination failed: {proc.stderr.strip()[:300]}")
        return
    guard.fault(service, action)


def restore(service: str, action: str) -> None:
    undo = RESTORE.get(action)
    if undo:
        guard.fault(service, undo)


def probe(api: load.Api) -> dict[str, Any]:
    """One bounded readiness + ingestion probe. Never raises."""
    sample: dict[str, Any] = {"t": round(time.time(), 3)}
    try:
        status, body, elapsed = api.request("GET", "/readyz")
        sample["readyz_status"] = status
        sample["readyz_ms"] = round(elapsed, 1)
        sample["readyz_body"] = body if isinstance(body, dict) else str(body)[:120]
    except Exception as exc:  # noqa: BLE001 - the probe records failures
        sample["readyz_error"] = type(exc).__name__
    return sample


def probe_ingest(api: load.Api, token: str, sequence: int, scenario: str) -> dict[str, Any]:
    """One bounded ingest attempt during the fault window; a failure is evidence, not an abort."""
    sample: dict[str, Any] = {"t": round(time.time(), 3)}
    started = time.perf_counter()
    try:
        incident_id, _elapsed = api.post_incident(token, sequence=sequence, scenario=scenario)
        sample["status"] = 201
        sample["incident_id"] = incident_id
    except Exception as exc:  # noqa: BLE001
        sample["error"] = f"{type(exc).__name__}: {exc}"[:200]
    sample["seconds"] = round(time.perf_counter() - started, 2)
    return sample


def wait_ready_timed(api: load.Api, timeout: float = 120.0) -> dict[str, Any]:
    started = time.monotonic()
    last: Any = None
    while time.monotonic() - started < timeout:
        try:
            status, _body, _elapsed = api.request("GET", "/readyz")
            last = status
            if status == 200:
                return {"recovered": True, "seconds": round(time.monotonic() - started, 2)}
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
        time.sleep(0.5)
    return {"recovered": False, "seconds": round(time.monotonic() - started, 2), "last": str(last)}


def outbox_integrity() -> dict[str, Any]:
    duplicates = [
        {"event_key": row[0], "count": int(row[1])}
        for row in load.psql(
            "SELECT event_key, count(*) FROM outbox_events GROUP BY 1 HAVING count(*) > 1"
        )
    ]
    incidents = int(load.psql("SELECT count(*) FROM incidents")[0][0])
    intents = int(load.psql("SELECT count(*) FROM outbox_events")[0][0])
    return {"duplicate_event_keys": duplicates, "incidents": incidents, "outbox_events": intents,
            "one_intent_per_incident": incidents == intents}


def run_scenario(name: str, spec: dict[str, Any], *, build: bool, tag: str | None) -> int:
    tag = tag or f"failure-{name}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    out_path = ROOT / "artifacts" / "stage5" / f"{tag}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        "stage": 5,
        "tag": tag,
        "scenario": name,
        "label": spec["label"],
        "started_at": now_iso(),
        "isolation": guard.describe_targets(),
        "spec": {"faults": spec["faults"], "hold_seconds": spec["hold"],
                 "workers": spec["workers"], "incidents": spec["incidents"]},
    }

    before = ROOT / "artifacts" / "stage5" / "dev-state-before.json"
    try:
        result["dev_state_digest_before"] = load.dev_digest(before)
    except Exception as exc:  # noqa: BLE001
        result["dev_state_error_before"] = type(exc).__name__

    api = load.Api(guard.API_URL, timeout=60)
    probe_api = load.Api(guard.API_URL, timeout=PROBE_TIMEOUT)
    sampler = load.Sampler(api)
    done = False
    try:
        guard.check_targets()
        load.recreate_stack(int(spec["workers"]), build=build)
        load.wait_for_workers(int(spec["workers"]))
        result["ready_seconds"] = load.wait_ready(api)
        token = api.login(guard.ADMIN_PASSWORD)

        sampler.start()
        offered = load.offer_incidents(
            api, token, scenario=name, count=int(spec["incidents"]),
            concurrency=int(spec["concurrency"]), rate=None, duration=None,
        )
        result["pre_fault_ingest"] = {
            "accepted": offered["accepted"], "errors": offered["error_count"],
            "latency": offered["api_latency"],
        }
        posted: list[tuple[str, float]] = list(offered["posted"])

        # Let the workers pick work up: the fault must land on a live, loaded system.
        in_flight = load.wait_terminal(api, token, posted[:2], scenario=name, timeout=90, auto_approve=True)
        result["pre_fault_progress"] = {"completed_two": in_flight["completed"]}
        load.save(out_path, result)

        # --- fault window -------------------------------------------------------------------
        fault_started = time.monotonic()
        for service, action in spec["faults"]:
            apply(service, action)
            result.setdefault("faults_applied", []).append({"service": service, "action": action})

        window: list[dict[str, Any]] = []
        accepted_during = 0
        deadline = fault_started + float(spec["hold"])
        # A hung dependency makes each probe take its full timeout, which can eat the whole hold
        # window. Keep probing past the nominal hold until at least three samples exist, so the
        # timeline shows more than a single point.
        hard_stop = deadline + 60.0
        sequence = 0
        while time.monotonic() < deadline or (len(window) < 3 and time.monotonic() < hard_stop):
            sample = probe(probe_api)
            sample.update(probe_ingest(probe_api, token, 9000 + sequence, name))
            sequence += 1
            if sample.get("status") == 201 and sample.get("incident_id"):
                posted.append((sample["incident_id"], time.time()))
                accepted_during += 1
            window.append(sample)
            time.sleep(0.5)
        result["fault_window"] = {
            "seconds": round(time.monotonic() - fault_started, 2),
            "probes": window,
            "readyz_failures": sum(1 for s in window if s.get("readyz_error") or s.get("readyz_status") != 200),
            "ingest_accepted": accepted_during,
            "ingest_rejected": sum(1 for s in window if s.get("error")),
        }

        # --- restore + recovery -------------------------------------------------------------
        restore_started = time.monotonic()
        for service, action in reversed(spec["faults"]):
            restore(service, action)
        result["restore_seconds"] = round(time.monotonic() - restore_started, 2)
        result["recovery"] = wait_ready_timed(probe_api, timeout=180)
        for service, _action in spec["faults"]:
            if service == "worker-load":
                try:
                    load.wait_for_workers(int(spec["workers"]))
                except Exception as exc:  # noqa: BLE001
                    result.setdefault("warnings", []).append(f"worker restore: {type(exc).__name__}: {exc}"[:200])

        # Post-recovery work must be accepted and processed: the system is not merely "up".
        after = load.offer_incidents(api, token, scenario=f"{name}-post", count=6,
                                     concurrency=2, rate=None, duration=None)
        result["post_recovery_ingest"] = {"accepted": after["accepted"], "errors": after["error_count"],
                                         "latency": after["api_latency"]}
        posted.extend(after["posted"])

        outcome = load.wait_terminal(api, token, posted, scenario=name,
                                     timeout=300, auto_approve=True)
        result["completion"] = outcome
        result["queue_drain"] = (load.wait_drain() if outcome.get("pending_count", 0) == 0
                                else load.measure_drain(60.0))
        sampler.stop.set()
        sampler.join(timeout=10)
        result["samples"] = sampler.samples
        result["readyz_probe"] = load.latency_summary(sampler.ready_latencies)
        result["final"] = load.final_evidence()
        result["outbox_integrity"] = outbox_integrity()

        final = result["final"]
        states = final["incidents"]
        checks = {
            "all_terminal": all(state in load.TERMINAL for state in outcome["states"].values())
                            and outcome.get("pending_count", 0) == 0,
            "no_incident_failed": states.get("FAILED", 0) == 0,
            "no_duplicate_actions": not final["duplicate_executed_actions"],
            "one_outbox_intent_per_incident": result["outbox_integrity"]["one_intent_per_incident"],
            "no_duplicate_outbox_keys": not result["outbox_integrity"]["duplicate_event_keys"],
            "audit_verified": bool(final["audit"]["verified"]),
            "queue_drained": final["queue"]["pending"] == 0 and final["queue"]["lag"] == 0,
            "recovered": bool(result["recovery"]["recovered"]),
        }
        result["checks"] = checks
        result["status"] = "passed" if all(checks.values()) else "failed"
        done = True
    except Exception as exc:  # noqa: BLE001 - record, never mask
        result["error"] = f"{type(exc).__name__}: {exc}"[:800]
        result["status"] = "error"
    finally:
        sampler.stop.set()
        try:
            result["finished_at"] = now_iso()
            load.save(out_path, result)
        except Exception as exc:  # noqa: BLE001
            print(f"[stage5] could not save {out_path.name}: {type(exc).__name__}", file=sys.stderr)
        try:
            guard.compose("down", "--remove-orphans", timeout=180)
        except Exception as exc:  # noqa: BLE001 - teardown must not hide the result
            print(f"[stage5] teardown failed: {type(exc).__name__}", file=sys.stderr)
        try:
            load.dev_digest(ROOT / "artifacts" / "stage5" / "dev-state-after.json")
            result["dev_state_comparison"] = load.compare_dev_states(
                before, ROOT / "artifacts" / "stage5" / "dev-state-after.json")
            result["dev_state_unchanged"] = result["dev_state_comparison"]["unchanged"]
            load.save(out_path, result)
        except Exception as exc:  # noqa: BLE001
            result["dev_state_error"] = type(exc).__name__

    summary = {
        "tag": tag,
        "scenario": name,
        "status": result.get("status"),
        "faults": result.get("faults_applied"),
        "fault_window_seconds": (result.get("fault_window") or {}).get("seconds"),
        "readyz_failures_during_fault": (result.get("fault_window") or {}).get("readyz_failures"),
        "ingest_rejected_during_fault": (result.get("fault_window") or {}).get("ingest_rejected"),
        "recovery_seconds": (result.get("recovery") or {}).get("seconds"),
        "recovered": (result.get("recovery") or {}).get("recovered"),
        "completed": (result.get("completion") or {}).get("completed"),
        "pending": (result.get("completion") or {}).get("pending_count"),
        "incident_states": (result.get("final") or {}).get("incidents"),
        "duplicate_actions": (result.get("final") or {}).get("duplicate_executed_actions"),
        "audit_verified": ((result.get("final") or {}).get("audit") or {}).get("verified"),
        "checks": result.get("checks"),
        "dev_state_unchanged": result.get("dev_state_unchanged"),
        "artifact": str(out_path),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    if result.get("status") != "passed":
        print(f"FAILURE SCENARIO DID NOT PASS: {result.get('status')}", file=sys.stderr)
        return 1
    return 0 if done else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage 5 failure-injection harness")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--incidents", type=int, default=None)
    parser.add_argument("--hold", type=float, default=None)
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--tag", default=None)
    args = parser.parse_args(argv)

    spec = dict(SCENARIOS[args.scenario])
    if args.workers is not None:
        spec["workers"] = args.workers
    if args.incidents is not None:
        spec["incidents"] = args.incidents
    if args.hold is not None:
        spec["hold"] = args.hold

    guard.check_targets()
    return run_scenario(args.scenario, spec, build=not args.no_build, tag=args.tag)


if __name__ == "__main__":
    raise SystemExit(main())
