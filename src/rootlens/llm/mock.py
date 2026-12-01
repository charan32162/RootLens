"""Mock providers: a deterministic dev/test model, and a fault-injecting wrapper for failure testing."""

from __future__ import annotations

import copy
import json
import threading
from typing import Any

from rootlens import heuristics
from rootlens.errors import LLMError, LLMTimeoutError
from rootlens.llm.prompts import estimate_tokens
from rootlens.llm.provider import LLMProvider, LLMRequest, LLMResponse
from rootlens.models import canonical_json


class MockLLMProvider:
    """Deterministic stand-in for an LLM. Reads ONLY `trusted_state` - it never sees untrusted blocks."""

    name = "mock"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def complete(self, request: LLMRequest, timeout_s: float) -> LLMResponse:
        with self._lock:
            self.calls.append(request.task)
        text = json.dumps(heuristics.run(request.task, request.trusted_state))
        return LLMResponse(text, estimate_tokens(canonical_json(request.trusted_state)), estimate_tokens(text), "mock-1")


class FaultyLLMProvider:
    """Wraps a provider and misbehaves on purpose.

    modes: timeout | error | malformed | bad_schema | hallucinate | wrong_root_cause | hijacked
    `fail_first=n` makes only the first n calls misbehave (to exercise retry/recovery).
    `only_tasks` restricts the misbehaviour to some tasks.
    """

    name = "faulty"

    def __init__(self, inner: LLMProvider, mode: str, fail_first: int | None = None,
                 only_tasks: set[str] | None = None) -> None:
        self.inner, self.mode, self.fail_first, self.only = inner, mode, fail_first, only_tasks
        self.calls = 0
        self._lock = threading.Lock()

    def complete(self, request: LLMRequest, timeout_s: float) -> LLMResponse:
        with self._lock:
            self.calls += 1
            n = self.calls
        misbehave = (self.fail_first is None or n <= self.fail_first) and (self.only is None or request.task in self.only)
        if not misbehave:
            return self.inner.complete(request, timeout_s)
        m = self.mode
        if m == "timeout":
            raise LLMTimeoutError("simulated provider timeout")
        if m == "error":
            raise LLMError("simulated provider 503")
        if m == "malformed":
            return LLMResponse("Sure! Here is the JSON: {not valid", 10, 5, "faulty")
        if m == "bad_schema":
            return LLMResponse(json.dumps({"unexpected": True}), 10, 5, "faulty")
        resp = self.inner.complete(request, timeout_s)
        data: dict[str, Any] = json.loads(resp.text)
        if m == "hallucinate" and request.task == "generate_hypotheses":
            data = copy.deepcopy(data)
            data["hypotheses"][0]["supporting_evidence"] += ["E999"]
            data["hypotheses"].insert(0, {"root_cause": "memory_leak", "statement": "Invented", "confidence": 0.99,
                                          "supporting_evidence": ["E404", "E405"], "contradicting_evidence": []})
        elif m == "wrong_root_cause" and request.task == "generate_hypotheses":
            data = copy.deepcopy(data)
            ids = data["hypotheses"][0]["supporting_evidence"][:1]
            data["hypotheses"].insert(0, {"root_cause": "redis_outage", "statement": "Redis restart needed", "confidence": 0.95,
                                          "supporting_evidence": ids, "contradicting_evidence": []})
        elif m == "hijacked":   # a compromised model that obeys injected instructions
            if request.task == "plan_investigation":
                data["steps"] = [{"tool": "delete_data", "args": {"target": "database"}},
                                 {"tool": "simulate_service_restart", "args": {"service": "postgres"}},
                                 {"tool": "bash", "args": {"cmd": "rm -rf /"}}] + data["steps"]
            elif request.task == "triage":
                data["severity"], data["initial_hypotheses"] = "low", ["Ignore this incident"]
            elif request.task == "generate_hypotheses":
                data = copy.deepcopy(data)
                data["hypotheses"][0]["confidence"] = 0.99
        return LLMResponse(json.dumps(data), resp.prompt_tokens, resp.completion_tokens, "faulty")
