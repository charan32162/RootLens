"""Telemetry & action ports plus the plain data types that cross them.

Production adapters (Prometheus, Loki, Kubernetes API, ...) implement `TelemetrySource` and
`ActionExecutor`; the simulator implements both for local, deterministic runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

METRICS = ("cpu_pct", "memory_pct", "error_rate", "p95_latency_ms", "db_connections", "queue_depth")

# SLO-style limits: a service is unhealthy if any metric exceeds its limit.
HEALTH_LIMITS: dict[str, float] = {
    "cpu_pct": 90.0,
    "memory_pct": 90.0,
    "error_rate": 0.05,
    "p95_latency_ms": 1000.0,
    "db_connections": 90.0,
    "queue_depth": 500.0,
}


@dataclass(frozen=True)
class MetricPoint:
    timestamp: datetime
    value: float


@dataclass
class MetricSeries:
    service: str
    metric: str
    points: list[MetricPoint]


@dataclass(frozen=True)
class LogLine:
    timestamp: datetime
    service: str
    level: str
    message: str


@dataclass
class ServiceSnapshot:
    service: str
    kind: str
    healthy: bool
    metrics: dict[str, float]
    version: str
    replicas: int
    feature_flags: dict[str, bool]
    config_version: int
    violations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DeploymentRecord:
    id: str
    service: str
    version: str
    previous_version: str | None
    deployed_at: datetime
    kind: str = "deploy"        # deploy | rollback
    status: str = "succeeded"


@dataclass(frozen=True)
class ConfigChange:
    service: str
    key: str
    old: str
    new: str
    changed_at: datetime
    changed_by: str
    config_version: int


@dataclass
class ActionOutcome:
    action: str
    service: str
    success: bool
    message: str
    details: dict[str, object] = field(default_factory=dict)


class TelemetrySource(Protocol):
    def services(self) -> list[str]: ...
    def snapshot(self, service: str) -> ServiceSnapshot: ...
    def baseline(self, service: str) -> dict[str, float]: ...
    def metric_series(self, service: str, metric: str, window_s: float, step_s: float = 30.0) -> MetricSeries: ...
    def logs(self, service: str, window_s: float, limit: int = 200) -> list[LogLine]: ...
    def deployments(self, service: str, window_s: float) -> list[DeploymentRecord]: ...
    def config_changes(self, service: str, window_s: float) -> list[ConfigChange]: ...


class ActionExecutor(Protocol):
    def restart_service(self, service: str) -> ActionOutcome: ...
    def scale_workers(self, service: str, replicas: int) -> ActionOutcome: ...
    def clear_queue(self, service: str) -> ActionOutcome: ...
    def rollback_deployment(self, service: str) -> ActionOutcome: ...
    def disable_feature_flag(self, service: str, flag: str) -> ActionOutcome: ...
    def rotate_config(self, service: str) -> ActionOutcome: ...
