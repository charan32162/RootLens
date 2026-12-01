"""Domain enumerations. Pure data, no imports from other rootlens modules."""

from __future__ import annotations

from enum import Enum, IntEnum


class Severity(IntEnum):
    INFO = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    CRITICAL = 4

    @classmethod
    def parse(cls, value: object) -> "Severity":
        if isinstance(value, Severity):
            return value
        if isinstance(value, str) and value.upper() in cls.__members__:
            return cls[value.upper()]
        raise ValueError(f"unknown severity: {value!r}")

    @property
    def label(self) -> str:
        return self.name.lower()


class IncidentState(str, Enum):
    DETECTED = "DETECTED"
    TRIAGING = "TRIAGING"
    INVESTIGATING = "INVESTIGATING"
    HYPOTHESIS_GENERATED = "HYPOTHESIS_GENERATED"
    ROOT_CAUSE_IDENTIFIED = "ROOT_CAUSE_IDENTIFIED"
    REMEDIATION_PLANNED = "REMEDIATION_PLANNED"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    REMEDIATING = "REMEDIATING"
    VERIFYING = "VERIFYING"
    RECOVERED = "RECOVERED"
    ESCALATED = "ESCALATED"
    FAILED = "FAILED"


class Category(str, Enum):
    DATABASE = "database"
    DEPLOYMENT = "deployment"
    CACHE = "cache"
    RESOURCE = "resource"
    QUEUE = "queue"
    DEPENDENCY = "dependency"
    AUTHENTICATION = "authentication"
    PERFORMANCE = "performance"
    UNKNOWN = "unknown"


class RootCause(str, Enum):
    BAD_DEPLOYMENT = "bad_deployment"
    DB_CONNECTION_EXHAUSTION = "db_connection_exhaustion"
    REDIS_OUTAGE = "redis_outage"
    MEMORY_LEAK = "memory_leak"
    QUEUE_BACKLOG = "queue_backlog"
    DEPENDENCY_TIMEOUT = "dependency_timeout"
    AUTH_CONFIG_FAILURE = "auth_config_failure"
    FALSE_ALARM = "false_alarm"
    UNKNOWN = "unknown"


class RiskLevel(IntEnum):
    READ_ONLY = 0
    LOW_RISK = 1
    MEDIUM_RISK = 2
    HIGH_RISK = 3
    FORBIDDEN = 4


class Role(IntEnum):
    VIEWER = 1
    OPERATOR = 2
    ADMIN = 3
    AGENT = 10  # the autonomous system principal; never obtainable via login

    @classmethod
    def parse(cls, value: object) -> "Role":
        if isinstance(value, Role):
            return value
        if isinstance(value, str) and value.upper() in cls.__members__:
            return cls[value.upper()]
        raise ValueError(f"unknown role: {value!r}")


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CONSUMED = "CONSUMED"


class ActionStatus(str, Enum):
    PLANNED = "PLANNED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    DENIED = "DENIED"


class ToolCallStatus(str, Enum):
    SUCCESS = "SUCCESS"
    DENIED = "DENIED"
    REQUIRES_APPROVAL = "REQUIRES_APPROVAL"
    INVALID = "INVALID"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"


class PolicyEffect(str, Enum):
    ALLOW = "ALLOW"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    DENY = "DENY"


class EventType(str, Enum):
    HTTP_5XX_SPIKE = "http_5xx_spike"
    LATENCY_SPIKE = "latency_spike"
    DB_CONNECTION_SATURATION = "db_connection_saturation"
    DB_CONNECTION_FAILURE = "db_connection_failure"
    REDIS_FAILURE = "redis_failure"
    MEMORY_PRESSURE = "memory_pressure"
    CPU_SPIKE = "cpu_spike"
    QUEUE_BACKLOG = "queue_backlog"
    DEPLOYMENT_COMPLETED = "deployment_completed"
    DEPLOYMENT_FAILED = "failed_deployment"
    AUTH_FAILURE = "auth_failure"
    DEPENDENCY_FAILURE = "dependency_failure"
    WORKER_CRASH = "worker_crash"
