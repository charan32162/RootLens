"""Dependency-free metrics (Prometheus text format) and structured JSON logging with context ids.

OpenTelemetry export is an integration concern (see integrations/telemetry_otel.py); these
primitives are what the core records into.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
from collections import defaultdict
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Protocol

from rootlens.redaction import redact

_LabelKey = tuple[tuple[str, str], ...]
DEFAULT_BUCKETS = (0.005, 0.01, 0.05, 0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 300)


def _key(labels: dict[str, str] | None) -> _LabelKey:
    return tuple(sorted((labels or {}).items()))


def _fmt(name: str, key: _LabelKey, extra: dict[str, str] | None = None) -> str:
    items = list(key) + sorted((extra or {}).items())
    if not items:
        return name
    return name + "{" + ",".join(f'{k}="{str(v).replace(chr(34), chr(39))}"' for k, v in items) + "}"


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, dict[_LabelKey, float]] = defaultdict(lambda: defaultdict(float))
        self._gauges: dict[str, dict[_LabelKey, float]] = defaultdict(dict)
        self._hist: dict[str, dict[_LabelKey, dict[str, Any]]] = defaultdict(dict)
        self._help: dict[str, str] = {}

    def describe(self, name: str, text: str) -> None:
        self._help[name] = text

    def inc(self, name: str, amount: float = 1.0, **labels: str) -> None:
        with self._lock:
            self._counters[name][_key(labels)] += amount

    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            self._gauges[name][_key(labels)] = value

    def observe(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            h = self._hist[name].setdefault(
                _key(labels), {"count": 0, "sum": 0.0, "buckets": [0] * len(DEFAULT_BUCKETS)})
            h["count"] += 1
            h["sum"] += value
            for i, bound in enumerate(DEFAULT_BUCKETS):
                if value <= bound:
                    h["buckets"][i] += 1

    def counter_value(self, name: str, **labels: str) -> float:
        with self._lock:
            return self._counters[name].get(_key(labels), 0.0)

    def histogram_count(self, name: str, **labels: str) -> int:
        with self._lock:
            return int(self._hist[name].get(_key(labels), {}).get("count", 0))

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            for name in sorted(self._counters):
                lines += [f"# HELP {name} {self._help.get(name, name)}", f"# TYPE {name} counter"]
                lines += [f"{_fmt(name, k)} {v}" for k, v in sorted(self._counters[name].items())]
            for name in sorted(self._gauges):
                lines += [f"# HELP {name} {self._help.get(name, name)}", f"# TYPE {name} gauge"]
                lines += [f"{_fmt(name, k)} {v}" for k, v in sorted(self._gauges[name].items())]
            for name in sorted(self._hist):
                lines += [f"# HELP {name} {self._help.get(name, name)}", f"# TYPE {name} histogram"]
                for k, h in sorted(self._hist[name].items()):
                    for bound, n in zip(DEFAULT_BUCKETS, h["buckets"], strict=True):
                        lines.append(f"{_fmt(name + '_bucket', k, {'le': str(bound)})} {n}")
                    lines.append(f"{_fmt(name + '_bucket', k, {'le': '+Inf'})} {h['count']}")
                    lines.append(f"{_fmt(name + '_sum', k)} {h['sum']}")
                    lines.append(f"{_fmt(name + '_count', k)} {h['count']}")
        return "\n".join(lines) + "\n"


# ---- structured logging --------------------------------------------------------------------
_context: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar("rootlens_log_ctx", default={})


def bind_context(**values: str) -> contextvars.Token:
    return _context.set({**_context.get(), **{k: v for k, v in values.items() if v}})


def reset_context(token: contextvars.Token) -> None:
    _context.reset(token)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "event": record.getMessage(),
            "logger": record.name,
            **_context.get(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(redact(payload), default=str, sort_keys=True)


def get_logger(name: str = "rootlens") -> logging.Logger:
    return logging.getLogger(name)


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    logger.log(level, event, extra={"fields": fields})


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("rootlens")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False


# ---- tracing port ----------------------------------------------------------------------------------
class Tracer(Protocol):
    def span(self, name: str, **attributes: Any) -> AbstractContextManager[Any]: ...


class NoopTracer:
    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[None]:
        yield None


class RecordingTracer:
    """Test double that records span names/attributes (the OpenTelemetry adapter implements the same port)."""

    def __init__(self) -> None:
        self.spans: list[tuple[str, dict[str, Any]]] = []

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[None]:
        self.spans.append((name, attributes))
        yield None
