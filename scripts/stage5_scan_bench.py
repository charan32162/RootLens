"""Read-only A/B micro-benchmark of the correlation read path changed in Stage 5.

For one ingest, the correlation step needs every non-terminal incident plus the event types
already linked to it. Two implementations exist:

    OLD  list_incidents()               (every incident, terminal ones filtered in Python)
         + events_for_incident(id)      one query per non-terminal incident

    NEW  list_incidents(states=open)    (non-terminal filter pushed into SQL)
         + event_types_by_incident(ids) one query for all of them

Both run under the Redis correlation lock, so their cost is the serial part of ingest.

    .venv/Scripts/python.exe scripts/stage5_scan_bench.py --iterations 25

Targets only the disposable `rootlens-stage5-load` database through `stage5_guard`; it issues
SELECTs only and never writes.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import stage5_guard as guard  # local script import (sys.path set above)

from rootlens.enums import IncidentState
from rootlens.integrations.sqlalchemy_repository import (
    SqlAlchemyRepository,
    make_session_factory,
)
from rootlens.state_machine import TERMINAL


def build_repository() -> tuple[SqlAlchemyRepository, Any]:
    url = guard.DATABASE_URL
    try:
        factory = make_session_factory(url, create_schema=False)
    except TypeError:  # pragma: no cover - older signature
        factory = make_session_factory(url)
    return SqlAlchemyRepository(factory), factory


def old_path(repo: SqlAlchemyRepository) -> tuple[int, int]:
    open_incidents = []
    for inc in repo.list_incidents():
        if inc.state in TERMINAL:
            continue
        types = sorted({e.event_type for e in repo.events_for_incident(inc.id)})
        open_incidents.append((inc, types))
    return len(open_incidents), sum(len(t) for _, t in open_incidents)


def new_path(repo: SqlAlchemyRepository) -> tuple[int, int]:
    open_states = {state for state in IncidentState if state not in TERMINAL}
    live = repo.list_incidents(states=open_states)
    types_by_incident = repo.event_types_by_incident([inc.id for inc in live])
    open_incidents = [(inc, sorted(types_by_incident.get(inc.id, set()))) for inc in live]
    return len(open_incidents), sum(len(t) for _, t in open_incidents)


def summarise(samples: list[float]) -> dict[str, Any]:
    ordered = sorted(samples)

    def pick(pct: float) -> float:
        index = min(len(ordered) - 1, max(0, round(pct * len(ordered)) - 1))
        return round(ordered[index], 2)

    return {"count": len(samples), "p50_ms": pick(0.50), "p95_ms": pick(0.95),
            "mean_ms": round(statistics.fmean(samples), 2), "min_ms": round(ordered[0], 2),
            "max_ms": round(ordered[-1], 2)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage 5 correlation read-path A/B")
    parser.add_argument("--iterations", type=int, default=25)
    args = parser.parse_args(argv)

    guard.check_targets()
    repo, _ = build_repository()
    incidents = repo.list_incidents()
    open_count = sum(1 for inc in incidents if inc.state not in TERMINAL)

    for _ in range(3):  # warm the pool and the plan cache
        old_path(repo)
        new_path(repo)

    timings: dict[str, list[float]] = {"old": [], "new": []}
    shapes: dict[str, tuple[int, int]] = {}
    for _ in range(args.iterations):
        for name, fn in (("old", old_path), ("new", new_path)):
            started = time.perf_counter()
            shapes[name] = fn(repo)
            timings[name].append((time.perf_counter() - started) * 1000)

    result = {
        "target": guard.describe_targets(),
        "incidents_total": len(incidents),
        "incidents_open_at_measurement": open_count,
        "iterations": args.iterations,
        "queries_equivalent": {"old": "1 + open incidents", "new": "2"},
        "old_ms": summarise(timings["old"]),
        "new_ms": summarise(timings["new"]),
        "shapes_agree": shapes["old"] == shapes["new"],
        "shape": {"open": shapes["new"][0], "distinct_types": shapes["new"][1]},
    }
    result["speedup_p50"] = round(result["old_ms"]["p50_ms"] / result["new_ms"]["p50_ms"], 1) if result["new_ms"]["p50_ms"] else None
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["shapes_agree"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
