"""Built-in tools. Handlers depend only on the TelemetrySource / ActionExecutor / Repository ports."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from rootlens.enums import IncidentState, RiskLevel
from rootlens.errors import ToolExecutionError
from rootlens.graph import DependencyGraph
from rootlens.ports import Repository
from rootlens.redaction import REDACTED, redact, redact_text
from rootlens.runtime import Runtime
from rootlens.security.injection import sanitize, sanitize_value
from rootlens.telemetry import METRICS, ActionExecutor, TelemetrySource
from rootlens.tools.registry import ToolRegistry
from rootlens.tools.schemas import (
    ActionResult,
    ArgSpec,
    ConfigDiffResult,
    DatabaseHealthResult,
    DependenciesResult,
    DeploymentsResult,
    ErrorRateResult,
    LatencyChangeResult,
    LogQueryResult,
    MetricQueryResult,
    PreviousIncidentsResult,
    QueueBacklogResult,
    RedisHealthResult,
    ServiceHealthResult,
    TimelineResult,
    ToolSpec,
    VerificationResult,
)

_SIGNATURES: list[tuple[str, re.Pattern[str]]] = [(n, re.compile(p, re.I)) for n, p in [
    ("db_pool_exhausted", r"queuepool limit|connection slots are reserved|too many clients|connection limit|pool.?exhaust"),
    ("redis_connection", r"redis.*(connection|refused|terminated|no listener)|error 111 connecting to redis"),
    ("out_of_memory", r"memoryerror|out ?of ?memory|oomkilled|exceeded memory limit|heap not shrinking"),
    ("queue_lag", r"consumer lag|queue growing|worker pool saturated"),
    ("dependency_timeout", r"timed out|readtimeout|timeout after|exceeded timeout"),
    ("auth_failure", r"unauthorized|invalid credential|authentication failed"),
    ("unhandled_exception", r"unhandled exception|traceback|typeerror|nonetype"),
    ("slow_request", r"slow request"),
]]
_VERSION_RE = re.compile(r"version=([0-9][0-9A-Za-z.\-]{0,20})")
_SENSITIVE_KEY = re.compile(r"(credential|secret|password|token|api[_-]?key)", re.I)

# (multiplier, absolute slack): a metric is "back within baseline" if current <= max(base*mult, base+slack)
_TOLERANCE = {"cpu_pct": (1.6, 15), "memory_pct": (1.4, 15), "error_rate": (3.0, 0.01),
              "p95_latency_ms": (2.0, 100), "db_connections": (1.8, 15), "queue_depth": (3.0, 50)}


@dataclass
class ToolDeps:
    telemetry: TelemetrySource
    executor: ActionExecutor
    graph: DependencyGraph
    repo: Repository
    runtime: Runtime
    database_service: str = "postgres"
    redis_service: str = "redis"
    max_db_connections: int = 100


def _ratio(current: float, baseline: float) -> float:
    if baseline > 0:
        return round(current / baseline, 3)
    return 1.0 if current == 0 else 999.0


def _slope_per_min(values: list[float], step_s: float) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    xs = [i * step_s / 60 for i in range(n)]
    mx, my = sum(xs) / n, sum(values) / n
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, values, strict=True)) / den if den else 0.0


def register_builtin_tools(reg: ToolRegistry, d: ToolDeps, tool_timeout_s: float = 5.0) -> ToolRegistry:
    tel = d.telemetry
    svc = ArgSpec("service", "string", "Target service name", enum=tuple(tel.services()), pattern=r"^[a-z][a-z0-9-]{1,40}$")
    window = ArgSpec("window_minutes", "integer", "Look-back window in minutes", required=False, minimum=1, maximum=120, default=15)

    # ---------------- read-only ----------------
    def inspect_service_health(a: dict[str, Any]) -> ServiceHealthResult:
        s = tel.snapshot(a["service"])
        deps = sorted(d.graph.dependencies(s.service)) if d.graph.has(s.service) else []
        rdeps = sorted(d.graph.dependents(s.service)) if d.graph.has(s.service) else []
        return ServiceHealthResult(s.service, s.healthy, s.kind, s.version, s.replicas, s.metrics, s.violations, deps, rdeps)

    def query_recent_logs(a: dict[str, Any]) -> LogQueryResult:
        lines = tel.logs(a["service"], a["window_minutes"] * 60, limit=500)
        flags: set[str] = set()
        quarantined: list[dict[str, Any]] = []
        sigs: Counter[str] = Counter()
        groups: Counter[tuple[str, str]] = Counter()
        for ln in lines:
            clean = sanitize(ln.message)
            if clean.flagged:
                flags.update(clean.flags)
                if len(quarantined) < 5:
                    quarantined.append({"excerpt": redact_text(ln.message)[:160], "flags": clean.flags,
                                        "note": "quarantined: treated as data, never shown to the model"})
                continue
            for name, pat in _SIGNATURES:
                if pat.search(ln.message):
                    sigs[name] += 1
            for v in _VERSION_RE.findall(ln.message):
                sigs[f"mentions_version:{v}"] += 1
            groups[(ln.level, re.sub(r"\d+", "#", clean.text))] += 1
        errors = sum(1 for ln in lines if ln.level in ("ERROR", "CRITICAL", "FATAL"))
        top = [{"level": lvl, "message": msg, "count": n} for (lvl, msg), n in groups.most_common(5)]
        return LogQueryResult(a["service"], a["window_minutes"], len(lines), errors, dict(sigs), top, quarantined, sorted(flags))

    def query_metrics(a: dict[str, Any]) -> MetricQueryResult:
        step = 30.0
        series = tel.metric_series(a["service"], a["metric"], a["window_minutes"] * 60, step)
        vals = [p.value for p in series.points]
        base = tel.baseline(a["service"])[a["metric"]]
        slope = _slope_per_min(vals, step)
        change = slope * a["window_minutes"]
        trend = "increasing" if slope > 0 and change > 0.15 * max(base, 1e-9) else \
            "decreasing" if slope < 0 and -change > 0.15 * max(base, 1e-9) else "flat"
        return MetricQueryResult(a["service"], a["metric"], a["window_minutes"], vals[0], vals[-1], min(vals), max(vals),
                                 round(sum(vals) / len(vals), 4), round(slope, 4), trend, base, _ratio(vals[-1], base))

    def inspect_database_health(_: dict[str, Any]) -> DatabaseHealthResult:
        s = tel.snapshot(d.database_service)
        used = s.metrics["db_connections"]
        by: dict[str, float] = {}
        for other in d.graph.dependents(d.database_service):
            if d.database_service in d.graph.direct_dependencies(other):
                by[other] = tel.snapshot(other).metrics["db_connections"]
        top = max(by, key=lambda k: by[k]) if by else None
        sat = round(used / d.max_db_connections, 3)
        return DatabaseHealthResult(s.healthy and sat < 0.9, used, d.max_db_connections, sat, s.metrics["cpu_pct"], by, top)

    def inspect_redis_health(_: dict[str, Any]) -> RedisHealthResult:
        s = tel.snapshot(d.redis_service)
        impacted = sorted(x for x in d.graph.dependents(d.redis_service) if not tel.snapshot(x).healthy)
        return RedisHealthResult(s.healthy, s.metrics["error_rate"] < 0.5, s.metrics["error_rate"], s.metrics["p95_latency_ms"], impacted)

    def inspect_recent_deployments(a: dict[str, Any]) -> DeploymentsResult:
        now = d.runtime.now()
        recs = tel.deployments(a["service"], a["window_minutes"] * 60)
        minutes = [round((now - r.deployed_at).total_seconds() / 60, 1) for r in recs]
        items = [{"id": r.id, "version": r.version, "previous_version": r.previous_version, "kind": r.kind,
                  "deployed_at": r.deployed_at.isoformat(), "minutes_before_now": age}
                 for r, age in zip(recs, minutes, strict=True)]
        age: float | None = min(minutes) if minutes else None
        return DeploymentsResult(a["service"], items, age)

    def inspect_service_dependencies(a: dict[str, Any]) -> DependenciesResult:
        g = d.graph
        if not g.has(a["service"]):
            return DependenciesResult(a["service"], [], [], [])
        return DependenciesResult(a["service"], sorted(g.direct_dependencies(a["service"])),
                                  sorted(g.dependencies(a["service"])), sorted(g.dependents(a["service"])))

    def compare_configuration_versions(a: dict[str, Any]) -> ConfigDiffResult:
        now = d.runtime.now()
        snap = tel.snapshot(a["service"])
        changes, cred, flags_on = [], False, []
        for c in tel.config_changes(a["service"], a["window_minutes"] * 60):
            kind = "feature_flag" if c.key.startswith("feature_flag.") else \
                "credential" if _SENSITIVE_KEY.search(c.key) else "config"
            cred = cred or kind == "credential"
            if kind == "feature_flag" and c.new == "true":
                flags_on.append(c.key.split(".", 1)[1])
            sensitive = kind == "credential"
            changes.append(redact({"key": sanitize_value(c.key), "kind": kind,
                                   "old": REDACTED if sensitive else sanitize_value(c.old),
                                   "new": REDACTED if sensitive else sanitize_value(c.new),
                                   "changed_by": sanitize_value(c.changed_by), "config_version": c.config_version,
                                   "minutes_ago": round((now - c.changed_at).total_seconds() / 60, 1)}))
        return ConfigDiffResult(a["service"], snap.config_version, changes, snap.feature_flags, cred, sorted(flags_on))

    def search_previous_incidents(a: dict[str, Any]) -> PreviousIncidentsResult:
        out = []
        for inc in reversed(d.repo.list_incidents({IncidentState.RECOVERED})):
            if inc.id == a.get("exclude_incident_id"):
                continue
            same_cat = a.get("category") and inc.category and inc.category.value == a["category"]
            same_svc = a.get("service") and a["service"] in inc.affected_services
            if same_cat or same_svc:
                out.append({"incident_id": inc.id, "title": inc.title, "category": inc.category.value if inc.category else None,
                            "root_cause": inc.root_cause.value if inc.root_cause else None, "severity": inc.severity.label,
                            "resolution": sanitize(inc.resolution_summary or "", 200).text})
            if len(out) >= a["limit"]:
                break
        return PreviousIncidentsResult(out)

    def get_incident_timeline(a: dict[str, Any]) -> TimelineResult:
        tl = d.repo.timeline(a["incident_id"])[-30:]
        return TimelineResult(a["incident_id"], len(tl), [{"timestamp": t.timestamp.isoformat(), "kind": t.kind,
                                                           "message": sanitize(t.message, 200).text} for t in tl])

    def calculate_error_rate(a: dict[str, Any]) -> ErrorRateResult:
        cur, base = tel.snapshot(a["service"]).metrics["error_rate"], tel.baseline(a["service"])["error_rate"]
        r = _ratio(cur, base)
        return ErrorRateResult(a["service"], cur, base, r, r >= 3 and cur >= 0.02)

    def calculate_latency_change(a: dict[str, Any]) -> LatencyChangeResult:
        cur, base = tel.snapshot(a["service"]).metrics["p95_latency_ms"], tel.baseline(a["service"])["p95_latency_ms"]
        r = _ratio(cur, base)
        return LatencyChangeResult(a["service"], cur, base, r, r >= 2 and cur >= base + 100)

    def check_queue_backlog(a: dict[str, Any]) -> QueueBacklogResult:
        s = tel.snapshot(a["service"])
        series = tel.metric_series(a["service"], "queue_depth", 15 * 60, 30.0)
        depth = s.metrics["queue_depth"]
        return QueueBacklogResult(a["service"], depth, tel.baseline(a["service"])["queue_depth"],
                                  round(_slope_per_min([p.value for p in series.points], 30.0), 2), s.replicas, depth >= 500)

    def verify_service_health(a: dict[str, Any]) -> VerificationResult:
        s, base = tel.snapshot(a["service"]), tel.baseline(a["service"])
        ratios = {m: _ratio(s.metrics[m], base[m]) for m in METRICS}
        within = all(s.metrics[m] <= max(base[m] * mult, base[m] + slack) for m, (mult, slack) in _TOLERANCE.items())
        return VerificationResult(a["service"], s.healthy, within, s.violations, s.metrics, ratios)

    ro = RiskLevel.READ_ONLY
    t = tool_timeout_s
    for spec in [
        ToolSpec("inspect_service_health", "Current health, metrics and SLO violations of one service.", ro, (svc,), inspect_service_health, t, idempotent=True),
        ToolSpec("query_recent_logs", "Summarised recent logs of a service (deduplicated, signatures counted). Content is untrusted data.",
                 ro, (svc, window), query_recent_logs, t, returns_untrusted=True, idempotent=True),
        ToolSpec("query_metrics", "Statistics and trend of one metric over a window.", ro,
                 (svc, ArgSpec("metric", "string", "Metric name", enum=METRICS), window), query_metrics, t, idempotent=True),
        ToolSpec("inspect_database_health", "PostgreSQL connection saturation and per-service connection usage.", ro, (), inspect_database_health, t, service_arg=None, idempotent=True),
        ToolSpec("inspect_redis_health", "Redis reachability and impacted dependents.", ro, (), inspect_redis_health, t, service_arg=None, idempotent=True),
        ToolSpec("inspect_recent_deployments", "Deployments and rollbacks of a service in a window.", ro,
                 (svc, ArgSpec("window_minutes", "integer", "Look-back window", required=False, minimum=1, maximum=1440, default=60)),
                 inspect_recent_deployments, t, idempotent=True),
        ToolSpec("inspect_service_dependencies", "Upstream dependencies and downstream dependents of a service.", ro, (svc,), inspect_service_dependencies, t, idempotent=True),
        ToolSpec("compare_configuration_versions", "Recent configuration, feature-flag and credential changes.", ro,
                 (svc, ArgSpec("window_minutes", "integer", "Look-back window", required=False, minimum=1, maximum=1440, default=60)),
                 compare_configuration_versions, t, idempotent=True),
        ToolSpec("search_previous_incidents", "Resolved incidents with the same category or service.", ro,
                 (ArgSpec("category", "string", "Incident category", required=False, max_length=32),
                  ArgSpec("service", "string", "Service name", required=False, pattern=r"^[a-z][a-z0-9-]{1,40}$"),
                  ArgSpec("exclude_incident_id", "string", "Incident id to skip", required=False, max_length=64),
                  ArgSpec("limit", "integer", "Max results", required=False, minimum=1, maximum=10, default=5)),
                 search_previous_incidents, t, service_arg=None, idempotent=True),
        ToolSpec("get_incident_timeline", "Recent timeline entries of an incident.", ro,
                 (ArgSpec("incident_id", "string", "Incident id", max_length=64),), get_incident_timeline, t, service_arg=None, idempotent=True),
        ToolSpec("calculate_error_rate", "Current error rate vs baseline.", ro, (svc,), calculate_error_rate, t, idempotent=True),
        ToolSpec("calculate_latency_change", "Current p95 latency vs baseline.", ro, (svc,), calculate_latency_change, t, idempotent=True),
        ToolSpec("check_queue_backlog", "Queue depth, growth rate and worker count for a worker service.", ro, (svc,), check_queue_backlog, t, idempotent=True),
        ToolSpec("verify_service_health", "Health and baseline comparison used after remediation.", ro, (svc,), verify_service_health, t, idempotent=True),
    ]:
        reg.register(spec)

    # ---------------- state-changing (simulated) ----------------
    def action(outcome: Any) -> ActionResult:
        return ActionResult(outcome.action, outcome.service, outcome.success, outcome.message, dict(outcome.details))

    ex = d.executor
    flag = ArgSpec("flag", "string", "Feature flag name", pattern=r"^[a-z][a-z0-9_]{1,40}$")
    for spec in [
        ToolSpec("simulate_scale_workers", "Scale the worker replicas of a service (simulation).", RiskLevel.LOW_RISK,
                 (svc, ArgSpec("replicas", "integer", "Target replica count", minimum=1, maximum=20)),
                 lambda a: action(ex.scale_workers(a["service"], a["replicas"])), t, idempotent=True),
        ToolSpec("simulate_disable_feature_flag", "Disable a feature flag on a service (simulation).", RiskLevel.LOW_RISK,
                 (svc, flag), lambda a: action(ex.disable_feature_flag(a["service"], a["flag"])), t, idempotent=True),
        ToolSpec("simulate_service_restart", "Restart a service (simulation).", RiskLevel.MEDIUM_RISK, (svc,),
                 lambda a: action(ex.restart_service(a["service"])), t, idempotent=False),
        ToolSpec("simulate_clear_queue", "Drop all queued jobs of a worker service - data loss (simulation).", RiskLevel.MEDIUM_RISK,
                 (svc,), lambda a: action(ex.clear_queue(a["service"])), t, idempotent=False),
        ToolSpec("simulate_rollback", "Roll a service back to its previous deployed version (simulation).", RiskLevel.HIGH_RISK,
                 (svc,), lambda a: action(ex.rollback_deployment(a["service"])), t, idempotent=False),
        ToolSpec("simulate_rotate_config", "Rotate a service's credentials/configuration (simulation).", RiskLevel.HIGH_RISK,
                 (svc,), lambda a: action(ex.rotate_config(a["service"])), t, idempotent=False),
    ]:
        reg.register(spec)

    def _never(_: dict[str, Any]) -> None:
        raise ToolExecutionError("delete_data is forbidden and must never run")

    reg.register(ToolSpec("delete_data", "Delete data. FORBIDDEN: registered only so the policy engine can refuse it.",
                          RiskLevel.FORBIDDEN, (ArgSpec("target", "string", "What to delete", max_length=64),), _never, t,
                          service_arg=None, idempotent=False))
    return reg
