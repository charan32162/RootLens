"""Rule-based reasoner. It plays two roles:

  1. the brain of MockLLMProvider (deterministic dev/test model that consumes the same trusted_state a real
     LLM would see, and returns the same JSON schemas), and
  2. the DEGRADED-MODE fallback when the real LLM is down/invalid (the workflow then forces human approval).

Hypotheses are scored from signals; every hypothesis lists the evidence ids that support or contradict it.
"""

from __future__ import annotations

from typing import Any

from rootlens.enums import Category, EventType as ET, RootCause as RC, Severity

# ---- triage ----------------------------------------------------------------------------------------
_CATEGORY_BY_EVENT: list[tuple[Category, set[str]]] = [
    (Category.DEPLOYMENT, {ET.DEPLOYMENT_COMPLETED.value, ET.DEPLOYMENT_FAILED.value}),
    (Category.DATABASE, {ET.DB_CONNECTION_SATURATION.value, ET.DB_CONNECTION_FAILURE.value}),
    (Category.CACHE, {ET.REDIS_FAILURE.value}),
    (Category.AUTHENTICATION, {ET.AUTH_FAILURE.value}),
    (Category.DEPENDENCY, {ET.DEPENDENCY_FAILURE.value}),
    (Category.RESOURCE, {ET.MEMORY_PRESSURE.value, ET.CPU_SPIKE.value, ET.WORKER_CRASH.value}),
    (Category.QUEUE, {ET.QUEUE_BACKLOG.value}),
    (Category.PERFORMANCE, {ET.HTTP_5XX_SPIKE.value, ET.LATENCY_SPIKE.value}),
]
_INITIAL = {
    Category.DEPLOYMENT: ["A recent deployment introduced a regression", "A configuration change shipped with the release"],
    Category.DATABASE: ["Database connection pool exhausted by a leaking client", "Database capacity or slow queries"],
    Category.CACHE: ["Redis is down or unreachable", "Redis memory pressure caused evictions or crash"],
    Category.AUTHENTICATION: ["A credential or auth configuration change broke logins", "Identity provider unavailable"],
    Category.DEPENDENCY: ["An external dependency is timing out", "A recently enabled feature calls a slow dependency"],
    Category.RESOURCE: ["Memory leak in a worker process", "CPU saturation from a runaway job"],
    Category.QUEUE: ["Consumers are too slow for the incoming rate", "A downstream outage is stalling consumers"],
    Category.PERFORMANCE: ["Transient latency spike", "Resource contention or a dependency degradation"],
    Category.UNKNOWN: ["Insufficient information"],
}


def triage(state: dict[str, Any]) -> dict[str, Any]:
    inc, events = state["incident"], state["events"]
    types = {e["type"] for e in events}
    category = Category.UNKNOWN
    for cat, members in _CATEGORY_BY_EVENT:
        if types & members:
            category = cat
            break
    sev = Severity.parse(inc["severity"])
    sev = Severity.LOW if sev == Severity.INFO else sev
    services = list(inc["services"])
    impacted = sorted({d for s in services for d in state.get("dependents", {}).get(s, [])} - set(services))
    impact = f"{', '.join(services)} degraded" + (f"; potentially impacted: {', '.join(impacted)}" if impacted else "")
    urgency = {Severity.CRITICAL: "immediate", Severity.HIGH: "high", Severity.MEDIUM: "normal"}.get(sev, "low")
    return {"severity": sev.label, "category": category.value, "affected_services": services, "impact": impact,
            "urgency": urgency, "initial_hypotheses": _INITIAL[category],
            "confidence": round(min(0.9, 0.55 + 0.1 * len(types)), 2)}


# ---- investigation planning -------------------------------------------------------------------------
def plan_investigation(state: dict[str, Any]) -> dict[str, Any]:
    services = state["services"][:3]
    category, rnd, max_steps = state["category"], state["round"], state["max_steps"]
    steps: list[dict[str, Any]] = []

    def add(tool: str, reason: str, **args: Any) -> None:
        step = {"tool": tool, "args": args, "reason": reason}
        if all((s["tool"], s["args"]) != (tool, args) for s in steps):
            steps.append(step)

    for s in services:
        n = s["name"]
        add("inspect_service_health", "current health", service=n)
        add("query_recent_logs", "error signatures", service=n, window_minutes=15)
        add("inspect_recent_deployments", "recent changes", service=n, window_minutes=60)
        add("calculate_error_rate", "error-rate anomaly", service=n)
        add("calculate_latency_change", "latency anomaly", service=n)
        add("compare_configuration_versions", "config/flag/credential changes", service=n, window_minutes=60)
    add("inspect_database_health", "rule database in/out")
    add("inspect_redis_health", "rule cache in/out")
    add("search_previous_incidents", "similar history", category=category, service=services[0]["name"],
        exclude_incident_id=state["incident"]["id"])
    for s in services:
        if s["kind"] == "worker":
            add("check_queue_backlog", "worker queue", service=s["name"])
            add("query_metrics", "memory trend", service=s["name"], metric="memory_pct", window_minutes=30)
        elif category == Category.RESOURCE.value and s["kind"] == "app":
            add("query_metrics", "memory trend", service=s["name"], metric="memory_pct", window_minutes=30)
    if rnd >= 2:   # widen the search on a repeat investigation
        primary = services[0]
        for m in ("cpu_pct", "memory_pct", "error_rate", "p95_latency_ms", "db_connections", "queue_depth"):
            add("query_metrics", "round 2: full metric sweep", service=primary["name"], metric=m, window_minutes=30)
        for dep in primary.get("dependencies", [])[:3]:
            add("inspect_service_health", "round 2: dependency health", service=dep)
        add("inspect_service_dependencies", "round 2: topology", service=primary["name"])
    return {"steps": steps[:max_steps]}


# ---- hypothesis scoring -----------------------------------------------------------------------------
def _clamp(x: float) -> float:
    return round(max(0.01, min(0.97, x)), 2)


def hypotheses(state: dict[str, Any]) -> dict[str, Any]:
    sig: dict[str, Any] = state["signals"]
    has = lambda k: bool(sig.get(k, {}).get("present"))               # noqa: E731
    ev = lambda *ks: sorted({i for k in ks for i in sig.get(k, {}).get("evidence", [])})  # noqa: E731
    transient = has("transient")
    out: list[dict[str, Any]] = []

    def hyp(rc: RC, statement: str, score: float, sup: list[str], con: list[str], rationale: str, comps: list[str]) -> None:
        if transient and rc != RC.FALSE_ALARM:
            score *= 0.2
        out.append({"root_cause": rc.value, "statement": statement, "confidence": _clamp(score),
                    "supporting_evidence": sup, "contradicting_evidence": con, "rationale": rationale,
                    "affected_components": comps})

    # bad deployment
    d = sig.get("recent_deployment", {})
    if has("recent_deployment"):
        s, sup = 0.50, ev("recent_deployment")
        if has("error_rate_elevated") or has("latency_elevated"):
            s += 0.15; sup += ev("error_rate_elevated", "latency_elevated")
        if has("logs_unhandled_exception"):
            s += 0.10; sup += ev("logs_unhandled_exception")
        if d.get("version") in sig.get("logs_versions", {}).get("versions", []):
            s += 0.05; sup += ev("logs_versions")
        if has("db_saturated"):
            s += 0.10; sup += ev("db_saturated")
        con = ev("flag_enabled_recently", "credential_changed")
        s -= 0.10 * (has("flag_enabled_recently") + has("credential_changed"))
        hyp(RC.BAD_DEPLOYMENT, f"Deployment of {d['service']} {d['version']} ({d['minutes_before_onset']} min before onset) introduced a regression",
            s, sorted(set(sup)), con, "A deployment immediately preceded the anomaly and errors reference the new version.", [d["service"]])
    else:
        hyp(RC.BAD_DEPLOYMENT, "A recent deployment caused the incident", 0.02, [], [], "No deployment found before onset.", [])

    # database connection exhaustion
    if has("db_saturated"):
        s, sup = 0.60, ev("db_saturated")
        if has("logs_db_pool_exhausted"):
            s += 0.15; sup += ev("logs_db_pool_exhausted")
        if has("error_rate_elevated"):
            s += 0.10; sup += ev("error_rate_elevated")
        con = ev("recent_deployment")
        s -= 0.25 * has("recent_deployment")
        top = sig["db_saturated"].get("top_consumer")
        hyp(RC.DB_CONNECTION_EXHAUSTION, f"{top or 'A client'} exhausted PostgreSQL connections (connection leak / pool misconfiguration)",
            s, sorted(set(sup)), con, "Database connection saturation with pool-exhaustion errors and no deployment that explains it better.",
            [c for c in (top, "postgres") if c])
    else:
        hyp(RC.DB_CONNECTION_EXHAUSTION, "Database connection exhaustion", 0.02, [], [], "Database connections are not saturated.", [])

    # redis
    if has("redis_unhealthy"):
        s, sup = 0.75, ev("redis_unhealthy")
        if has("logs_redis_connection"):
            s += 0.15; sup += ev("logs_redis_connection")
        if sig["redis_unhealthy"].get("impacted"):
            s += 0.05
        hyp(RC.REDIS_OUTAGE, "Redis is down; dependents fail on cache/queue access", s, sorted(set(sup)), [],
            "Redis health check fails and dependents log connection-refused errors.", ["redis"] + sig["redis_unhealthy"].get("impacted", []))
    else:
        hyp(RC.REDIS_OUTAGE, "Redis outage", 0.01, [], ev("redis_healthy"), "Redis is healthy.", [])

    # memory leak
    if has("memory_growth"):
        s, sup = 0.65, ev("memory_growth")
        if has("logs_out_of_memory"):
            s += 0.15; sup += ev("logs_out_of_memory")
        if has("cpu_elevated"):
            s += 0.05; sup += ev("cpu_elevated")
        s -= 0.10 * has("recent_deployment")
        svc = sig["memory_growth"]["service"]
        hyp(RC.MEMORY_LEAK, f"{svc} is leaking memory (steady growth, OOM kills)", s, sorted(set(sup)), ev("recent_deployment"),
            "Memory rises monotonically toward the limit with out-of-memory log signatures.", [svc])
    else:
        hyp(RC.MEMORY_LEAK, "Memory leak", 0.02, [], [], "No sustained memory growth.", [])

    # queue backlog
    if has("queue_backlog"):
        s, sup = 0.60, ev("queue_backlog")
        if has("logs_queue_lag"):
            s += 0.15; sup += ev("logs_queue_lag")
        if has("redis_healthy"):
            s += 0.10; sup += ev("redis_healthy")
        s -= 0.40 * has("redis_unhealthy")
        svc = sig["queue_backlog"]["service"]
        hyp(RC.QUEUE_BACKLOG, f"{svc} cannot drain its queue (insufficient consumer capacity)", s, sorted(set(sup)),
            ev("redis_unhealthy"), "Queue depth far above baseline and growing while the broker is healthy.", [svc])
    else:
        hyp(RC.QUEUE_BACKLOG, "Queue backlog", 0.02, [], [], "No queue backlog.", [])

    # dependency timeout
    if has("logs_dependency_timeout"):
        s, sup = 0.45, ev("logs_dependency_timeout")
        if has("flag_enabled_recently"):
            s += 0.35; sup += ev("flag_enabled_recently")
        if has("latency_elevated"):
            s += 0.10; sup += ev("latency_elevated")
        s -= 0.15 * has("db_saturated")
        f = sig.get("flag_enabled_recently", {})
        hyp(RC.DEPENDENCY_TIMEOUT,
            f"A recently enabled feature ({f.get('flag')}) calls a dependency that times out" if f.get("flag") else "An external dependency is timing out",
            s, sorted(set(sup)), ev("db_saturated"), "Timeouts in logs coincide with a feature-flag change and elevated latency.",
            [f["service"]] if f.get("service") else [])
    else:
        hyp(RC.DEPENDENCY_TIMEOUT, "Dependency timeout", 0.02, [], [], "No dependency timeouts in logs.", [])

    # auth config failure
    if has("logs_auth_failure"):
        s, sup = 0.45, ev("logs_auth_failure")
        if has("credential_changed"):
            s += 0.40; sup += ev("credential_changed")
        if has("error_rate_elevated"):
            s += 0.10; sup += ev("error_rate_elevated")
        svc = sig.get("credential_changed", {}).get("service")
        hyp(RC.AUTH_CONFIG_FAILURE, "A credential/config change broke authentication", s, sorted(set(sup)), [],
            "Authentication failures follow a credential change.", [svc] if svc else [])
    else:
        hyp(RC.AUTH_CONFIG_FAILURE, "Authentication configuration failure", 0.02, [], [], "No authentication errors.", [])

    # false alarm
    if transient:
        hyp(RC.FALSE_ALARM, "The anomaly was transient and has already resolved", 0.85 + 0.05 * (not has("similar_incidents")),
            ev("transient"), [], "Error rate and latency are back at baseline and all inspected services are healthy.", [])
    else:
        hyp(RC.FALSE_ALARM, "False alarm", 0.01, [], ev("unhealthy_services", "error_rate_elevated"), "Sustained anomalies are present.", [])

    out.sort(key=lambda h: -h["confidence"])
    return {"hypotheses": out}


def run(task: str, state: dict[str, Any]) -> dict[str, Any]:
    if task == "triage":
        return triage(state)
    if task == "plan_investigation":
        return plan_investigation(state)
    if task == "generate_hypotheses":
        return hypotheses(state)
    raise ValueError(f"unknown task {task}")
