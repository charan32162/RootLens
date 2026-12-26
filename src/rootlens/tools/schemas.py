"""Tool specification types, execution context and typed tool responses."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from rootlens.enums import RiskLevel, ToolCallStatus
from rootlens.errors import ToolValidationError
from rootlens.models import Approval, Principal, serialize

SERVICE_ARG_RE = r"^[a-z][a-z0-9-]{1,40}$"


@dataclass(frozen=True)
class ArgSpec:
    name: str
    type: str                                   # string | integer | number | boolean
    description: str = ""
    required: bool = True
    enum: tuple[Any, ...] | None = None
    minimum: float | None = None
    maximum: float | None = None
    max_length: int = 64
    pattern: str | None = None
    default: Any = None

    def json_schema(self) -> dict[str, Any]:
        s: dict[str, Any] = {"type": self.type, "description": self.description}
        for key, val in (("enum", self.enum), ("minimum", self.minimum), ("maximum", self.maximum),
                         ("pattern", self.pattern)):
            if val is None:
                continue
            if key == "enum" and isinstance(val, (list, tuple, set, frozenset)):
                s[key] = list(val)
            else:
                s[key] = val
        return s


@dataclass
class ToolContext:
    """Who is calling, for which incident, and what the policy engine needs to know."""
    principal: Principal
    incident_id: str | None = None
    agent_run_id: str | None = None
    confidence: float = 0.0
    tainted: bool = False
    degraded: bool = False
    remediation_attempts: int = 0
    approval: Approval | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    risk: RiskLevel
    args: tuple[ArgSpec, ...]
    handler: Callable[[dict[str, Any]], Any]
    timeout_s: float = 5.0
    returns_untrusted: bool = False             # output derived from logs/telemetry text
    service_arg: str | None = "service"         # which argument names the target service (policy)
    idempotent: bool = False                    # safe to repeat after an unknown outcome; opt in only when true

    @property
    def mutating(self) -> bool:
        return self.risk > RiskLevel.READ_ONLY

    def catalog_entry(self) -> dict[str, Any]:
        """What the LLM is allowed to know about the tool."""
        return {"name": self.name, "description": self.description, "risk": self.risk.name,
                "parameters": {a.name: a.json_schema() for a in self.args},
                "required": [a.name for a in self.args if a.required]}

    def validate(self, raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ToolValidationError("arguments must be an object")
        errors: list[str] = []
        known = {a.name for a in self.args}
        errors += [f"unexpected argument '{k}'" for k in raw if k not in known]
        out: dict[str, Any] = {}
        for a in self.args:
            if a.name not in raw:
                if a.required:
                    errors.append(f"missing required argument '{a.name}'")
                elif a.default is not None:
                    out[a.name] = a.default
                continue
            v = raw[a.name]
            ok = {"string": isinstance(v, str), "boolean": isinstance(v, bool),
                  "integer": isinstance(v, int) and not isinstance(v, bool),
                  "number": isinstance(v, (int, float)) and not isinstance(v, bool)}[a.type]
            if not ok:
                errors.append(f"'{a.name}' must be of type {a.type}")
                continue
            if a.type == "string":
                if len(v) > a.max_length:
                    errors.append(f"'{a.name}' longer than {a.max_length} chars")
                if a.pattern and not re.match(a.pattern, v):
                    errors.append(f"'{a.name}' has an invalid format")
            if a.enum is not None and v not in a.enum:
                errors.append(f"'{a.name}' must be one of {list(a.enum)}")
            if a.minimum is not None and a.type in ("integer", "number") and v < a.minimum:
                errors.append(f"'{a.name}' must be >= {a.minimum}")
            if a.maximum is not None and a.type in ("integer", "number") and v > a.maximum:
                errors.append(f"'{a.name}' must be <= {a.maximum}")
            out[a.name] = v
        if errors:
            raise ToolValidationError(f"invalid arguments for {self.name}", errors=errors)
        return out


@dataclass
class ToolResult:
    tool_call_id: str
    tool: str
    status: ToolCallStatus
    duration_ms: float
    data: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    untrusted: bool = False
    injection_flags: list[str] = field(default_factory=list)
    summary: str = ""

    @property
    def ok(self) -> bool:
        return self.status == ToolCallStatus.SUCCESS

    @property
    def requires_approval(self) -> bool:
        return self.status == ToolCallStatus.REQUIRES_APPROVAL


# ---- typed responses ---------------------------------------------------------------------------
class _Result:
    def to_dict(self) -> dict[str, Any]:
        return serialize(self)


@dataclass
class ServiceHealthResult(_Result):
    service: str
    healthy: bool
    kind: str
    version: str
    replicas: int
    metrics: dict[str, float]
    violations: list[str]
    dependencies: list[str]
    dependents: list[str]


@dataclass
class LogQueryResult(_Result):
    service: str
    window_minutes: int
    total_lines: int
    error_lines: int
    signatures: dict[str, int]
    top_messages: list[dict[str, Any]]
    quarantined: list[dict[str, Any]]
    injection_flags: list[str]


@dataclass
class MetricQueryResult(_Result):
    service: str
    metric: str
    window_minutes: int
    first: float
    last: float
    minimum: float
    maximum: float
    mean: float
    slope_per_min: float
    trend: str                                  # increasing | decreasing | flat
    baseline: float
    ratio_to_baseline: float


@dataclass
class DatabaseHealthResult(_Result):
    healthy: bool
    connections_used: float
    max_connections: int
    saturation: float
    cpu_pct: float
    connections_by_service: dict[str, float]
    top_consumer: str | None


@dataclass
class RedisHealthResult(_Result):
    healthy: bool
    reachable: bool
    error_rate: float
    latency_ms: float
    impacted_dependents: list[str]


@dataclass
class DeploymentsResult(_Result):
    service: str
    deployments: list[dict[str, Any]]
    latest_change_age_minutes: float | None


@dataclass
class DependenciesResult(_Result):
    service: str
    direct_dependencies: list[str]
    all_dependencies: list[str]
    dependents: list[str]


@dataclass
class ConfigDiffResult(_Result):
    service: str
    config_version: int
    changes: list[dict[str, Any]]
    feature_flags: dict[str, bool]
    credential_changed: bool
    flags_enabled_recently: list[str]


@dataclass
class PreviousIncidentsResult(_Result):
    matches: list[dict[str, Any]]


@dataclass
class TimelineResult(_Result):
    incident_id: str
    count: int
    entries: list[dict[str, Any]]


@dataclass
class ErrorRateResult(_Result):
    service: str
    current: float
    baseline: float
    ratio: float
    anomalous: bool


@dataclass
class LatencyChangeResult(_Result):
    service: str
    current_ms: float
    baseline_ms: float
    ratio: float
    anomalous: bool


@dataclass
class QueueBacklogResult(_Result):
    service: str
    depth: float
    baseline: float
    growth_per_min: float
    replicas: int
    backlog_detected: bool


@dataclass
class ActionResult(_Result):
    action: str
    service: str
    success: bool
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerificationResult(_Result):
    service: str
    healthy: bool
    within_baseline: bool
    violations: list[str]
    metrics: dict[str, float]
    ratios_to_baseline: dict[str, float]
