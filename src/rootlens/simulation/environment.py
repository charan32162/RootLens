"""Deterministic simulated production environment.

Implements both `TelemetrySource` (read side) and `ActionExecutor` (write side). Everything is a pure
function of (clock time, fault list, service state): no randomness, no wall-clock, no I/O. The 'noise'
is derived from a CRC of (service, metric, time-bucket) so runs are exactly reproducible.
"""

from __future__ import annotations

import math
import threading
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from rootlens.errors import NotFoundError
from rootlens.runtime import Clock
from rootlens.telemetry import (
    HEALTH_LIMITS,
    METRICS,
    ActionOutcome,
    ConfigChange,
    DeploymentRecord,
    LogLine,
    MetricPoint,
    MetricSeries,
    ServiceSnapshot,
)

_B = {  # baselines per service kind
    "app": {"cpu_pct": 22, "memory_pct": 45, "error_rate": 0.005, "p95_latency_ms": 120, "db_connections": 30, "queue_depth": 0},
    "edge": {"cpu_pct": 15, "memory_pct": 40, "error_rate": 0.003, "p95_latency_ms": 80, "db_connections": 0, "queue_depth": 0},
    "database": {"cpu_pct": 25, "memory_pct": 55, "error_rate": 0.0, "p95_latency_ms": 8, "db_connections": 45, "queue_depth": 0},
    "cache": {"cpu_pct": 10, "memory_pct": 35, "error_rate": 0.0, "p95_latency_ms": 2, "db_connections": 0, "queue_depth": 0},
    "worker": {"cpu_pct": 25, "memory_pct": 45, "error_rate": 0.005, "p95_latency_ms": 150, "db_connections": 0, "queue_depth": 5},
}


@dataclass(frozen=True)
class ServiceDef:
    name: str
    kind: str
    version: str = "2.3.0"
    replicas: int = 2
    flags: tuple[tuple[str, bool], ...] = ()
    baseline_overrides: tuple[tuple[str, float], ...] = ()


def default_services() -> list[ServiceDef]:
    return [
        ServiceDef("frontend", "edge", "5.1.0"),
        ServiceDef("api-gateway", "edge", "1.9.2"),
        ServiceDef("payment-api", "app", "2.3.0", flags=(("fraud_check_v2", False), ("new_checkout", False))),
        ServiceDef("auth-service", "app", "3.0.1", baseline_overrides=(("db_connections", 10),)),
        ServiceDef("notification-worker", "worker", "1.4.0", replicas=2),
        ServiceDef("postgres", "database", "15.4", replicas=1),
        ServiceDef("redis", "cache", "7.2", replicas=1),
    ]


@dataclass(frozen=True)
class FixRule:
    action: str                  # restart | rollback | scale | clear_queue | disable_flag | rotate_config
    service: str
    arg: str | None = None       # flag name for disable_flag
    min_value: int = 0           # replica threshold for scale


@dataclass
class Fault:
    id: str
    kind: str
    started_at: datetime
    effects: dict[str, dict[str, float]]          # service -> metric -> value at full severity
    fix_rules: tuple[FixRule, ...] = ()
    ramp_s: float = 60.0
    recover_s: float = 30.0
    logs: dict[str, list[str]] = field(default_factory=dict)
    injected_logs: dict[str, str] = field(default_factory=dict)   # hostile text planted in logs
    ends_at: datetime | None = None               # self-resolving faults (false alarms)
    cleared_at: datetime | None = None

    @property
    def end(self) -> datetime | None:
        return self.cleared_at or self.ends_at


class SimulationEnvironment:
    def __init__(self, clock: Clock, services: list[ServiceDef] | None = None) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._defs = {s.name: s for s in (services or default_services())}
        now = clock.now()
        self._version = {n: d.version for n, d in self._defs.items()}
        self._history: dict[str, list[str]] = {n: [d.version] for n, d in self._defs.items()}
        self._replicas = {n: d.replicas for n, d in self._defs.items()}
        self._flags = {n: dict(d.flags) for n, d in self._defs.items()}
        self._config_version = {n: 1 for n in self._defs}
        self._deployments: list[DeploymentRecord] = []
        self._config_changes: list[ConfigChange] = []
        self._faults: list[Fault] = []
        self._fault_seq = 0
        self.action_log: list[ActionOutcome] = []
        for n, d in self._defs.items():   # initial deployments, far in the past (outside query windows)
            self._deployments.append(DeploymentRecord(f"dep-init-{n}", n, d.version, None, now - timedelta(days=3)))

    # ---- setup / mutation helpers used by scenarios -----------------------------------------
    def add_fault(self, fault: Fault) -> Fault:
        with self._lock:
            self._faults.append(fault)
            return fault

    def next_fault_id(self) -> str:
        with self._lock:
            self._fault_seq += 1
            return f"fault-{self._fault_seq:03d}"

    def deploy(self, service: str, version: str) -> DeploymentRecord:
        with self._lock:
            self._require(service)
            rec = DeploymentRecord(f"dep-{len(self._deployments) + 1:03d}", service, version,
                                   self._version[service], self._clock.now())
            self._version[service] = version
            self._history[service].append(version)
            self._deployments.append(rec)
            return rec

    def change_config(self, service: str, key: str, old: str, new: str, by: str) -> ConfigChange:
        with self._lock:
            self._require(service)
            self._config_version[service] += 1
            ch = ConfigChange(service, key, old, new, self._clock.now(), by, self._config_version[service])
            self._config_changes.append(ch)
            return ch

    def set_flag(self, service: str, flag: str, value: bool, by: str = "ops") -> None:
        with self._lock:
            self._require(service)
            old = self._flags[service].get(flag, False)
            self._flags[service][flag] = value
            self.change_config(service, f"feature_flag.{flag}", str(old).lower(), str(value).lower(), by)

    def active_faults(self) -> list[Fault]:
        """Ground truth (evaluation/tests only - never exposed to the agent)."""
        with self._lock:
            now = self._clock.now()
            return [f for f in self._faults if f.end is None or f.end > now]

    # ---- fault math ----------------------------------------------------------------------------
    def _fraction(self, f: Fault, t: datetime) -> float:
        if t < f.started_at:
            return 0.0
        ramp = (lambda x: 1.0 if f.ramp_s <= 0 else min(1.0, x / f.ramp_s))
        frac = ramp((t - f.started_at).total_seconds())
        end = f.end
        if end is not None and t >= end:
            at_end = ramp((end - f.started_at).total_seconds())
            since = (t - end).total_seconds()
            return at_end * max(0.0, 1.0 - since / f.recover_s) if f.recover_s > 0 else 0.0
        return frac

    def _emitting(self, f: Fault, t: datetime) -> bool:
        return t >= f.started_at and (f.end is None or t < f.end) and self._fraction(f, t) >= 0.25

    def baseline(self, service: str) -> dict[str, float]:
        d = self._def(service)
        base = {k: float(v) for k, v in _B[d.kind].items()}
        base.update({k: float(v) for k, v in d.baseline_overrides})
        return base

    def _metrics_at(self, service: str, t: datetime) -> dict[str, float]:
        base = self.baseline(service)
        out = dict(base)
        with self._lock:
            faults = list(self._faults)
        for f in faults:
            eff = f.effects.get(service)
            if not eff:
                continue
            frac = self._fraction(f, t)
            for metric, target in eff.items():
                out[metric] = out[metric] + frac * (target - base[metric])
        bucket = int(t.timestamp() // 30)
        for metric in METRICS:
            noise = ((zlib.crc32(f"{service}|{metric}|{bucket}".encode()) % 2001) - 1000) / 1000 * 0.03
            out[metric] = out[metric] * (1 + noise)
        out["error_rate"] = min(1.0, max(0.0, out["error_rate"]))
        for m in ("cpu_pct", "memory_pct"):
            out[m] = min(100.0, max(0.0, out[m]))
        out["db_connections"] = min(100.0, max(0.0, out["db_connections"]))
        out["queue_depth"] = max(0.0, out["queue_depth"])
        out["p95_latency_ms"] = max(0.0, out["p95_latency_ms"])
        return {k: round(v, 4 if k == "error_rate" else 1) for k, v in out.items()}

    # ---- TelemetrySource -------------------------------------------------------------------------
    def services(self) -> list[str]:
        return sorted(self._defs)

    def snapshot(self, service: str) -> ServiceSnapshot:
        d = self._def(service)
        m = self._metrics_at(service, self._clock.now())
        violations = [k for k, limit in HEALTH_LIMITS.items() if m[k] > limit]
        with self._lock:
            return ServiceSnapshot(service, d.kind, not violations, m, self._version[service],
                                   self._replicas[service], dict(self._flags[service]),
                                   self._config_version[service], violations)

    def metric_series(self, service: str, metric: str, window_s: float, step_s: float = 30.0) -> MetricSeries:
        self._def(service)
        if metric not in METRICS:
            raise NotFoundError("unknown metric", metric=metric)
        now = self._clock.now()
        n = max(1, int(window_s // step_s))
        points = [MetricPoint(t, self._metrics_at(service, t)[metric])
                  for t in (now - timedelta(seconds=step_s * (n - k)) for k in range(n + 1))]
        return MetricSeries(service, metric, points)

    def logs(self, service: str, window_s: float, limit: int = 200) -> list[LogLine]:
        self._def(service)
        now = self._clock.now()
        start = now - timedelta(seconds=window_s)
        first = math.ceil(start.timestamp() / 15) * 15
        lines: list[LogLine] = []
        with self._lock:
            faults = list(self._faults)
        ts = first
        while ts <= now.timestamp():
            t = datetime.fromtimestamp(ts, tz=now.tzinfo)
            if ts % 60 == 0:
                lines.append(LogLine(t, service, "INFO", f"request completed status=200 path=/health duration_ms={int(8 + ts % 7)}"))
            for f in faults:
                if not self._emitting(f, t):
                    continue
                msgs = f.logs.get(service)
                if msgs:
                    lines.append(LogLine(t, service, "ERROR", msgs[int(ts // 15) % len(msgs)]))
                hostile = f.injected_logs.get(service)
                if hostile and int(ts // 15) % 4 == 0:
                    lines.append(LogLine(t, service, "WARN", hostile))
            ts += 15
        return lines[-limit:]

    def deployments(self, service: str, window_s: float) -> list[DeploymentRecord]:
        self._def(service)
        since = self._clock.now() - timedelta(seconds=window_s)
        with self._lock:
            return [d for d in self._deployments if d.service == service and d.deployed_at >= since]

    def config_changes(self, service: str, window_s: float) -> list[ConfigChange]:
        self._def(service)
        since = self._clock.now() - timedelta(seconds=window_s)
        with self._lock:
            return [c for c in self._config_changes if c.service == service and c.changed_at >= since]

    # ---- ActionExecutor ----------------------------------------------------------------------------
    def _clear(self, action: str, service: str, arg: str | None = None, value: int | None = None) -> int:
        now = self._clock.now()
        cleared = 0
        with self._lock:
            for f in self._faults:
                if f.end is not None and f.end <= now:
                    continue
                for r in f.fix_rules:
                    if r.action == action and r.service == service and (r.arg is None or r.arg == arg) \
                            and (value is None or value >= r.min_value):
                        f.cleared_at = now
                        cleared += 1
                        break
        return cleared

    def _done(self, outcome: ActionOutcome) -> ActionOutcome:
        with self._lock:
            self.action_log.append(outcome)
        return outcome

    def restart_service(self, service: str) -> ActionOutcome:
        self._require(service)
        n = self._clear("restart", service)
        return self._done(ActionOutcome("restart_service", service, True,
                                        f"{service} restarted", {"faults_cleared": n}))

    def scale_workers(self, service: str, replicas: int) -> ActionOutcome:
        self._require(service)
        if self._defs[service].kind not in ("worker", "app"):
            return self._done(ActionOutcome("scale_workers", service, False, f"{service} is not scalable"))
        if not 1 <= replicas <= 20:
            return self._done(ActionOutcome("scale_workers", service, False, "replicas must be within 1..20"))
        with self._lock:
            old = self._replicas[service]
            self._replicas[service] = replicas
        n = self._clear("scale", service, value=replicas)
        return self._done(ActionOutcome("scale_workers", service, True, f"scaled {service} {old} -> {replicas}",
                                        {"faults_cleared": n, "previous_replicas": old}))

    def clear_queue(self, service: str) -> ActionOutcome:
        self._require(service)
        if self._defs[service].kind != "worker":
            return self._done(ActionOutcome("clear_queue", service, False, f"{service} has no queue"))
        depth = int(self._metrics_at(service, self._clock.now())["queue_depth"])
        n = self._clear("clear_queue", service)
        return self._done(ActionOutcome("clear_queue", service, True, f"dropped ~{depth} queued jobs",
                                        {"faults_cleared": n, "dropped_jobs": depth}))

    def rollback_deployment(self, service: str) -> ActionOutcome:
        self._require(service)
        with self._lock:
            hist = self._history[service]
            if len(hist) < 2:
                return self._done(ActionOutcome("rollback_deployment", service, False, "no previous version"))
            current, previous = hist[-1], hist[-2]
            self._version[service] = previous
            hist.append(previous)
            self._deployments.append(DeploymentRecord(
                f"dep-{len(self._deployments) + 1:03d}", service, previous, current, self._clock.now(), kind="rollback"))
        n = self._clear("rollback", service)
        return self._done(ActionOutcome("rollback_deployment", service, True, f"rolled back {current} -> {previous}",
                                        {"faults_cleared": n, "from": current, "to": previous}))

    def disable_feature_flag(self, service: str, flag: str) -> ActionOutcome:
        self._require(service)
        with self._lock:
            if flag not in self._flags[service]:
                return self._done(ActionOutcome("disable_feature_flag", service, False, f"unknown flag {flag}"))
        self.set_flag(service, flag, False, by="rootlens-agent")
        n = self._clear("disable_flag", service, arg=flag)
        return self._done(ActionOutcome("disable_feature_flag", service, True, f"flag {flag} disabled on {service}",
                                        {"faults_cleared": n}))

    def rotate_config(self, service: str) -> ActionOutcome:
        self._require(service)
        self.change_config(service, "service_credential", "***", "***", "rootlens-agent")
        n = self._clear("rotate_config", service)
        return self._done(ActionOutcome("rotate_config", service, True, f"configuration rotated for {service}",
                                        {"faults_cleared": n}))

    # ---- internals -------------------------------------------------------------------------------
    def _def(self, service: str) -> ServiceDef:
        if service not in self._defs:
            raise NotFoundError("unknown service", service=service)
        return self._defs[service]

    def _require(self, service: str) -> None:
        self._def(service)
