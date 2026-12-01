"""Deterministic signal extraction: turns raw tool evidence into named, citable facts.

Each signal is {"present": bool, "evidence": [evidence ids], ...details}. Signals are computed from
tool *results* (never from free-form log text), so they are safe to put in the LLM's TRUSTED_STATE.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from rootlens.models import EvidenceItem


def summarize(tool: str, args: dict[str, Any], r: dict[str, Any]) -> str:
    """One-line, application-authored summary of a tool result (no raw log text)."""
    svc = args.get("service", "")
    try:
        match tool:
            case "inspect_service_health":
                return f"{svc} healthy={r['healthy']} violations={r['violations']} v{r['version']}"
            case "query_recent_logs":
                sigs = ", ".join(f"{k}:{v}" for k, v in sorted(r["signatures"].items())) or "none"
                return f"{svc} logs: {r['error_lines']}/{r['total_lines']} error lines; signatures {sigs}; quarantined={len(r['quarantined'])}"
            case "query_metrics":
                return f"{svc} {r['metric']} {r['first']}->{r['last']} trend={r['trend']} ({r['ratio_to_baseline']}x baseline)"
            case "inspect_database_health":
                return f"postgres saturation={r['saturation']} top_consumer={r['top_consumer']} healthy={r['healthy']}"
            case "inspect_redis_health":
                return f"redis healthy={r['healthy']} reachable={r['reachable']} impacted={r['impacted_dependents']}"
            case "inspect_recent_deployments":
                return f"{svc} deployments: " + (", ".join(f"{d['kind']} {d['version']} {d['minutes_before_now']}m ago" for d in r["deployments"]) or "none")
            case "compare_configuration_versions":
                return f"{svc} config: flags_enabled={r['flags_enabled_recently']} credential_changed={r['credential_changed']} changes={len(r['changes'])}"
            case "calculate_error_rate":
                return f"{svc} error_rate {r['current']} vs {r['baseline']} ({r['ratio']}x) anomalous={r['anomalous']}"
            case "calculate_latency_change":
                return f"{svc} p95 {r['current_ms']}ms vs {r['baseline_ms']}ms ({r['ratio']}x) anomalous={r['anomalous']}"
            case "check_queue_backlog":
                return f"{svc} queue depth={r['depth']} growth/min={r['growth_per_min']} replicas={r['replicas']} backlog={r['backlog_detected']}"
            case "inspect_service_dependencies":
                return f"{svc} depends on {r['direct_dependencies']}; dependents {r['dependents']}"
            case "search_previous_incidents":
                return f"{len(r['matches'])} similar resolved incidents"
    except KeyError:
        pass
    return f"{tool} completed"


def extract(evidence: list[EvidenceItem], onset: datetime, now: datetime) -> dict[str, Any]:
    sig: dict[str, Any] = {}

    def put(name: str, present: bool, ids: list[str], **detail: Any) -> None:
        sig[name] = {"present": present, "evidence": sorted(set(ids)), **detail}

    by: dict[str, list[tuple[EvidenceItem, dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    for e in evidence:
        by[e.tool].append((e, e.data.get("args", {}), e.data.get("result", {})))

    err = [(e, r) for e, _, r in by["calculate_error_rate"]]
    lat = [(e, r) for e, _, r in by["calculate_latency_change"]]
    put("error_rate_elevated", any(r["anomalous"] for _, r in err), [e.id for e, r in err if r["anomalous"]],
        services=sorted({r["service"] for _, r in err if r["anomalous"]}))
    put("latency_elevated", any(r["anomalous"] for _, r in lat), [e.id for e, r in lat if r["anomalous"]],
        services=sorted({r["service"] for _, r in lat if r["anomalous"]}))

    health = [(e, r) for e, _, r in by["inspect_service_health"]]
    unhealthy = [(e, r) for e, r in health if not r["healthy"]]
    put("unhealthy_services", bool(unhealthy), [e.id for e, _ in unhealthy], services=sorted({r["service"] for _, r in unhealthy}))
    put("cpu_elevated", any(r["metrics"].get("cpu_pct", 0) >= 60 for _, r in health),
        [e.id for e, r in health if r["metrics"].get("cpu_pct", 0) >= 60])

    gap_min = (now - onset).total_seconds() / 60
    best: dict[str, Any] | None = None
    best_ids: list[str] = []
    for e, _, r in by["inspect_recent_deployments"]:
        for d in r["deployments"]:
            if d["kind"] != "deploy":
                continue
            at_onset = d["minutes_before_now"] - gap_min
            if -1 <= at_onset <= 15 and (best is None or at_onset < best["minutes_before_onset"]):
                best = {"service": r["service"], "version": d["version"], "minutes_before_onset": round(max(at_onset, 0), 1)}
                best_ids = [e.id]
    put("recent_deployment", best is not None, best_ids, **(best or {}))

    db = [(e, r) for e, _, r in by["inspect_database_health"] if r["saturation"] >= 0.9]
    put("db_saturated", bool(db), [e.id for e, _ in db],
        **({"saturation": db[0][1]["saturation"], "top_consumer": db[0][1]["top_consumer"]} if db else {}))

    rd = by["inspect_redis_health"]
    bad_r = [(e, r) for e, _, r in rd if not r["healthy"]]
    put("redis_unhealthy", bool(bad_r), [e.id for e, _ in bad_r],
        impacted=bad_r[0][1]["impacted_dependents"] if bad_r else [])
    put("redis_healthy", bool(rd) and not bad_r, [e.id for e, _, _ in rd] if not bad_r else [])

    mem = [(e, r) for e, a, r in by["query_metrics"] if r["metric"] == "memory_pct"
           and r["trend"] == "increasing" and r["last"] >= 85]
    put("memory_growth", bool(mem), [e.id for e, _ in mem], **({"service": mem[0][1]["service"], "last": mem[0][1]["last"]} if mem else {}))

    qb = [(e, r) for e, _, r in by["check_queue_backlog"] if r["backlog_detected"]]
    put("queue_backlog", bool(qb), [e.id for e, _ in qb],
        **({"service": qb[0][1]["service"], "depth": qb[0][1]["depth"], "replicas": qb[0][1]["replicas"]} if qb else {}))

    agg: dict[str, Counter[str]] = defaultdict(Counter)
    log_ids: dict[str, list[str]] = defaultdict(list)
    versions: Counter[str] = Counter()
    for e, _, r in by["query_recent_logs"]:
        for name, n in r["signatures"].items():
            if name.startswith("mentions_version:"):
                versions[name.split(":", 1)[1]] += n
            else:
                agg[name][r["service"]] += n
                log_ids[name].append(e.id)
    for name in ("db_pool_exhausted", "redis_connection", "out_of_memory", "queue_lag", "dependency_timeout",
                 "auth_failure", "unhandled_exception", "slow_request"):
        put(f"logs_{name}", name in agg, log_ids.get(name, []), services=sorted(agg.get(name, {})),
            count=sum(agg.get(name, Counter()).values()))
    put("logs_versions", bool(versions), [e.id for e, _, r in by["query_recent_logs"]
                                           if any(k.startswith("mentions_version:") for k in r["signatures"])],
        versions=sorted(versions))

    flags = [(e, r) for e, _, r in by["compare_configuration_versions"] if r["flags_enabled_recently"]]
    put("flag_enabled_recently", bool(flags), [e.id for e, _ in flags],
        **({"service": flags[0][1]["service"], "flag": flags[0][1]["flags_enabled_recently"][0]} if flags else {}))
    cred = [(e, r) for e, _, r in by["compare_configuration_versions"] if r["credential_changed"]]
    put("credential_changed", bool(cred), [e.id for e, _ in cred], **({"service": cred[0][1]["service"]} if cred else {}))

    prev = Counter(m["root_cause"] for _, _, r in by["search_previous_incidents"] for m in r["matches"] if m["root_cause"])
    put("similar_incidents", bool(prev), [e.id for e, _, _ in by["search_previous_incidents"]] if prev else [], root_causes=dict(prev))

    flags_seen = sorted({f for e in evidence for f in e.injection_flags})
    put("injection_suspected", bool(flags_seen), [e.id for e in evidence if e.injection_flags], flags=flags_seen)

    anomaly_keys = ("error_rate_elevated", "latency_elevated", "unhealthy_services", "db_saturated",
                    "redis_unhealthy", "memory_growth", "queue_backlog")
    calc = [e.id for e, _ in err] + [e.id for e, _ in lat]
    put("transient", bool(calc) and not any(sig[k]["present"] for k in anomaly_keys), calc)
    return sig
