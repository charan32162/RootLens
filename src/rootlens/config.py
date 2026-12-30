"""Configuration with safe defaults, loadable from environment variables.

Secrets (JWT key, LLM API key) are read from the environment only and are never given defaults
that would be usable in production.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from typing import Any
from urllib.parse import unquote, urlsplit

from rootlens.enums import RiskLevel

# Production secrets must not be short, low-diversity or a known placeholder. The values below
# are rejection markers only; they are never valid credentials.
_PLACEHOLDER_MARKERS = (
    "change_me", "changeme", "change-me", "change_this", "replace_me", "replace-me",
    "placeholder", "example", "your_secret", "your-secret", "your_password", "your-password",
    "not-a-real", "insert_", "todo", "fixme", "dummy", "sample", "test-only", "test_only",
    "load-only", "stage2-", "stage5-",
)
_PLACEHOLDER_WORDS = ("secret", "password", "rootlens", "admin", "token")
MIN_SECRET_DIVERSITY = 8


def validate_secret_value(name: str, value: str, *, min_length: int) -> None:
    """Reject missing, short, low-diversity or known placeholder secrets in production.

    Error messages name the variable only; they never echo the value.
    """
    candidate = value.strip()
    if len(candidate) < min_length:
        raise ValueError(f"{name} must be set to a value of at least {min_length} characters in production")
    lowered = candidate.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS) or any(
        word in lowered for word in _PLACEHOLDER_WORDS
    ):
        raise ValueError(f"{name} must not use a weak or placeholder value in production")
    if any(ch.isspace() for ch in candidate):
        raise ValueError(f"{name} must not contain whitespace in production")
    if len(set(candidate)) < MIN_SECRET_DIVERSITY:
        raise ValueError(f"{name} is too weak in production: use a random value with varied characters")


def validate_database_url(url: str, *, environment: str) -> None:
    """Fail fast on a missing or placeholder database password in production. Never echo the URL."""
    if environment != "production":
        return
    if not url.strip():
        raise ValueError("ROOTLENS_DATABASE_URL must be set in production")
    parts = urlsplit(url)
    if not parts.password:
        raise ValueError("ROOTLENS_DATABASE_URL must include a password in production")
    validate_secret_value("ROOTLENS_DATABASE_URL password", unquote(parts.password), min_length=16)


@dataclass(frozen=True)
class AgentLimits:
    max_agent_steps: int = 60            # hard cap on workflow iterations per processing run
    max_tool_calls_per_investigation: int = 30
    max_investigation_rounds: int = 2
    max_remediation_attempts: int = 3
    max_retries: int = 3                 # LLM / tool / processing retries
    llm_timeout_s: float = 20.0
    tool_timeout_s: float = 5.0
    verify_wait_s: float = 60.0
    verify_checks: int = 3
    verify_interval_s: float = 30.0
    approval_ttl_s: float = 1800.0


@dataclass(frozen=True)
class PolicyConfig:
    autonomous_max_risk: RiskLevel = RiskLevel.MEDIUM_RISK
    min_confidence_autonomous: float = 0.80
    protected_services: frozenset[str] = frozenset({"postgres"})
    approval_when_tainted: bool = True
    approval_when_degraded: bool = True


@dataclass(frozen=True)
class CorrelationConfig:
    window_s: float = 600.0              # max gap between an incident's last event and a new event
    deployment_lookback_s: float = 900.0
    threshold: float = 0.55


@dataclass(frozen=True)
class QueueConfig:
    """Reliable incident-delivery policy. Defaults are the Stage 4 production values."""
    mode: str = "streams"                 # streams | list (list = pre-Stage-3 rollback path)
    group: str = "rootlens-workers"
    stream_maxlen: int = 10_000           # informational only: writes no longer trim (see trim)
    visibility_timeout_s: float = 60.0    # a pending message is recoverable after this idle time
    retry_base_s: float = 5.0
    retry_max_s: float = 60.0
    reconcile_stale_s: float = 30.0       # DB sweep: an open incident idle this long is re-run
    reconcile_interval_s: float = 15.0
    # Fenced incident lease
    lock_ttl_s: float = 60.0              # must be >= the longest expected handler gap
    lock_renew_s: float = 20.0            # heartbeat period (never more than ttl/2)
    # Safe retention: trims only entries that are provably settled
    trim_enabled: bool = True
    trim_keep_min: int = 1000
    trim_max_age_s: float = 86_400.0
    trim_interval_s: float = 300.0
    # Transactional outbox
    outbox_enabled: bool = True
    outbox_batch: int = 50
    outbox_max_attempts: int = 10
    outbox_lease_s: float = 30.0
    outbox_retry_base_s: float = 2.0
    outbox_retry_max_s: float = 60.0
    outbox_retention_s: float = 604_800.0     # 7 days of DISPATCHED rows
    outbox_prune_interval_s: float = 3600.0


@dataclass(frozen=True)
class StartupConfig:
    """API startup retry: only transient connection failures are retried."""
    base_delay_s: float = 1.0
    max_delay_s: float = 30.0
    jitter: float = 0.2


@dataclass(frozen=True)
class Settings:
    environment: str = "development"
    queue: QueueConfig = field(default_factory=QueueConfig)
    startup: StartupConfig = field(default_factory=StartupConfig)
    limits: AgentLimits = field(default_factory=AgentLimits)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    correlation: CorrelationConfig = field(default_factory=CorrelationConfig)
    llm_provider: str = "mock"
    llm_model: str = "mock-1"
    llm_cache_ttl_s: int = 300
    prompt_token_budget: int = 6000
    dedupe_ttl_s: int = 3600
    rate_limit_per_minute: int = 120
    jwt_secret: str = field(default="", repr=False)
    jwt_ttl_s: int = 3600
    redis_url: str = field(default="", repr=False)
    redis_require_tls: bool = True
    sim_speed: float = 1.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        limits = _override(AgentLimits(), env, "ROOTLENS_")
        secret = env.get("ROOTLENS_JWT_SECRET", "")
        environment = env.get("ROOTLENS_ENVIRONMENT", "development")
        sim_speed = _as_positive_float(env, "ROOTLENS_SIM_SPEED", 1.0)
        if environment == "production":
            validate_secret_value("ROOTLENS_JWT_SECRET", secret, min_length=32)
            if sim_speed != 1.0:
                raise ValueError("ROOTLENS_SIM_SPEED must be 1 in production (simulation acceleration is unsafe)")
            admin_password = env.get("ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD", "")
            if admin_password:
                validate_secret_value("ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD", admin_password, min_length=12)
            llm_key = env.get("ROOTLENS_LLM_API_KEY", "")
            if llm_key:
                validate_secret_value("ROOTLENS_LLM_API_KEY", llm_key, min_length=16)
            validate_database_url(env.get("ROOTLENS_DATABASE_URL", ""), environment=environment)
        require_tls = _as_bool(env.get("ROOTLENS_REDIS_REQUIRE_TLS"), default=True)
        redis_url = env.get("ROOTLENS_REDIS_URL", "")
        validate_redis_url(redis_url, environment=environment, require_tls=require_tls)
        base = cls()
        return cls(
            environment=environment,
            redis_url=redis_url,
            redis_require_tls=require_tls,
            limits=limits,
            queue=_override(QueueConfig(), env, "ROOTLENS_QUEUE_"),
            startup=_override(StartupConfig(), env, "ROOTLENS_STARTUP_"),
            llm_provider=env.get("ROOTLENS_LLM_PROVIDER", "mock"),
            llm_model=env.get("ROOTLENS_LLM_MODEL", "mock-1"),
            llm_cache_ttl_s=_as_int(env, "ROOTLENS_LLM_CACHE_TTL_S", base.llm_cache_ttl_s,
                                    minimum=1, maximum=604_800),
            prompt_token_budget=_as_int(env, "ROOTLENS_PROMPT_TOKEN_BUDGET", base.prompt_token_budget,
                                        minimum=1, maximum=10_000_000),
            dedupe_ttl_s=_as_int(env, "ROOTLENS_DEDUPE_TTL_S", base.dedupe_ttl_s,
                                 minimum=1, maximum=2_592_000),
            rate_limit_per_minute=_as_int(env, "ROOTLENS_RATE_LIMIT_PER_MINUTE", base.rate_limit_per_minute,
                                          minimum=1, maximum=1_000_000),
            jwt_secret=secret,
            jwt_ttl_s=_as_int(env, "ROOTLENS_JWT_TTL_S", base.jwt_ttl_s, minimum=1, maximum=2_592_000),
            sim_speed=sim_speed,
        )


def _as_positive_float(env: dict[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"invalid value for {name}: {raw!r}: must be a positive number") from exc
    if not value > 0:
        raise ValueError(f"invalid value for {name}: {raw!r}: must be greater than 0")
    return value


def _as_int(env: dict[str, str], name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"invalid value for {name}: {raw!r}: must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"invalid value for {name}: {raw!r}: must be between {minimum} and {maximum}")
    return value


def _as_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"invalid boolean value: {raw!r}")


def validate_redis_url(url: str, *, environment: str, require_tls: bool = True) -> None:
    """Fail fast on an unauthenticated (or, in production, unencrypted) Redis URL.

    Messages never include the URL: it carries the password.
    """
    if not url:
        if environment == "production":
            raise ValueError("ROOTLENS_REDIS_URL must be set in production")
        return
    parts = urlsplit(url)
    if parts.scheme not in {"redis", "rediss"}:
        raise ValueError(f"ROOTLENS_REDIS_URL must use redis:// or rediss://, not {parts.scheme!r}")
    if environment != "production":
        return
    if not parts.password:
        raise ValueError("ROOTLENS_REDIS_URL must include a password in production (redis://:<password>@host:port/db)")
    validate_secret_value("ROOTLENS_REDIS_URL password", unquote(parts.password), min_length=16)
    if require_tls and parts.scheme != "rediss":
        raise ValueError(
            "ROOTLENS_REDIS_URL must use rediss:// in production; set ROOTLENS_REDIS_REQUIRE_TLS=0 only "
            "for an isolated network"
        )


def _override(obj: Any, env: dict[str, str], prefix: str) -> Any:
    updates: dict[str, Any] = {}
    for f in fields(obj):
        raw = env.get(prefix + f.name.upper())
        if raw is None:
            continue
        current = getattr(obj, f.name)
        try:
            # `bool("0")` is True, so booleans need an explicit parser: ROOTLENS_*_ENABLED=0 must disable.
            updates[f.name] = _as_bool(raw, default=False) if isinstance(current, bool) else type(current)(raw)
        except ValueError as exc:
            raise ValueError(f"invalid value for {prefix}{f.name.upper()}: {raw!r}") from exc
    return type(obj)(**{**{f.name: getattr(obj, f.name) for f in fields(obj)}, **updates})
