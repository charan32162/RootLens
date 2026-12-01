"""Structured-output client: strict JSON + schema validation, retries with backoff, circuit breaker,
response cache and token/latency accounting. Raises LLMError subclasses; the workflow degrades gracefully."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any

from rootlens.audit import AuditLogger
from rootlens.errors import LLMError, LLMOutputError
from rootlens.llm.provider import LLMProvider, LLMRequest
from rootlens.llm.schema import validate
from rootlens.models import canonical_json
from rootlens.observability import MetricsRegistry, NoopTracer, Tracer
from rootlens.ports import KeyValueStore
from rootlens.resilience import CircuitBreaker, retry
from rootlens.runtime import Runtime

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


class UsageTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = self.cache_hits = self.failures = self.prompt_tokens = self.completion_tokens = 0

    def add(self, prompt: int, completion: int) -> None:
        with self._lock:
            self.calls += 1
            self.prompt_tokens += prompt
            self.completion_tokens += completion


def parse_json_object(text: str) -> dict[str, Any]:
    cleaned = _FENCE.sub("", text.strip())
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LLMOutputError("model output is not valid JSON", error=str(exc)) from exc
    if not isinstance(obj, dict):
        raise LLMOutputError("model output must be a JSON object")
    return obj


class StructuredLLMClient:
    def __init__(self, provider: LLMProvider, runtime: Runtime, audit: AuditLogger, *,
                 breaker: CircuitBreaker, retries: int = 3, timeout_s: float = 20.0,
                 metrics: MetricsRegistry | None = None, cache: KeyValueStore | None = None,
                 cache_ttl_s: int = 300, usage: UsageTracker | None = None, model: str | None = None,
                 tracer: Tracer | None = None) -> None:
        self._tracer: Tracer = tracer or NoopTracer()
        self._p, self._rt, self._audit, self._breaker = provider, runtime, audit, breaker
        self._retries, self._timeout, self._metrics = retries, timeout_s, metrics
        self._cache, self._ttl, self.usage, self._model = cache, cache_ttl_s, usage or UsageTracker(), model

    def call(self, request: LLMRequest, *, incident_id: str | None = None, agent_run_id: str | None = None) -> dict[str, Any]:
        if self._model and request.model is None:
            request = LLMRequest(**{**request.__dict__, "model": self._model})
        key = "llm:" + hashlib.sha256(canonical_json(
            {"t": request.task, "s": request.trusted_state, "u": [(b.label, b.text) for b in request.untrusted],
             "m": request.model}).encode()).hexdigest()
        if self._cache is not None and (hit := self._cache.get(key)) is not None:
            self.usage.cache_hits += 1
            self._count("llm_cache_hits_total", task=request.task)
            return json.loads(hit)

        def attempt() -> dict[str, Any]:
            t0 = time.perf_counter()
            resp = self._p.complete(request, self._timeout)
            elapsed = time.perf_counter() - t0
            self.usage.add(resp.prompt_tokens, resp.completion_tokens)
            if self._metrics:
                self._metrics.observe("llm_request_duration_seconds", elapsed, task=request.task)
                self._metrics.inc("llm_token_usage_total", resp.prompt_tokens, kind="prompt")
                self._metrics.inc("llm_token_usage_total", resp.completion_tokens, kind="completion")
            obj = parse_json_object(resp.text)
            errors = validate(obj, request.output_schema)
            if errors:
                raise LLMOutputError("model output violates the schema", errors=errors[:8])
            return obj

        def note(n: int, exc: BaseException, wait: float) -> None:
            self._count("llm_retries_total", task=request.task)
            self._audit.record(actor="llm", action="llm_retry", outcome="retrying", incident_id=incident_id,
                               details={"task": request.task, "attempt": n, "error": str(exc)[:200], "wait_s": wait})

        try:
            with self._tracer.span(f"llm.{request.task}", incident_id=incident_id, provider=self._p.name):
                result = self._breaker.call(lambda: retry(attempt, attempts=self._retries, sleep=self._rt.clock.sleep,
                                                          base_delay_s=1.0, on_retry=note))
        except Exception as exc:
            self.usage.failures += 1
            self._count("llm_failures_total", task=request.task, reason=type(exc).__name__)
            self._audit.record(actor="llm", action="llm_call", outcome="failed", incident_id=incident_id,
                               details={"task": request.task, "error": f"{type(exc).__name__}: {exc}"[:300],
                                        "agent_run_id": agent_run_id})
            raise
        if self._cache is not None:
            self._cache.set(key, json.dumps(result), self._ttl)
        self._audit.record(actor="llm", action="llm_call", outcome="success", incident_id=incident_id,
                           details={"task": request.task, "agent_run_id": agent_run_id, "provider": self._p.name})
        return result

    def _count(self, name: str, **labels: str) -> None:
        if self._metrics:
            self._metrics.inc(name, 1.0, **labels)


__all__ = ["StructuredLLMClient", "UsageTracker", "parse_json_object", "LLMError"]
