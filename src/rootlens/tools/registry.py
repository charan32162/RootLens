"""Tool registry & executor: validation -> authorisation -> timeout-bounded execution -> audit."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from rootlens.agent.fencing import guard as fence_guard
from rootlens.approvals import ApprovalService
from rootlens.audit import AuditLogger
from rootlens.enums import PolicyEffect, RiskLevel, ToolCallStatus
from rootlens.errors import (
    RootLensError,
    ToolExecutionError,
    ToolNotFoundError,
    ToolTimeoutError,
    ToolValidationError,
)
from rootlens.models import ToolCallRecord, action_fingerprint, serialize
from rootlens.observability import MetricsRegistry, NoopTracer, Tracer, bind_context, reset_context
from rootlens.ports import Repository
from rootlens.runtime import Runtime
from rootlens.tools.policy import ActionPolicy
from rootlens.tools.schemas import ToolContext, ToolResult, ToolSpec


class ToolRegistry:
    def __init__(self, repo: Repository, runtime: Runtime, audit: AuditLogger, policy: ActionPolicy,
                 approvals: ApprovalService, metrics: MetricsRegistry | None = None, max_workers: int = 8,
                 tracer: Tracer | None = None) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._repo, self._rt, self._audit = repo, runtime, audit
        self.policy, self._approvals, self._metrics = policy, approvals, metrics
        self._tracer: Tracer = tracer or NoopTracer()
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="tool")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    # registration ------------------------------------------------------------------------------
    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        spec = self._tools.get(name)
        if spec is None:
            raise ToolNotFoundError(f"unknown tool: {name!r}", tool=name)
        return spec

    def has(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return sorted(self._tools)

    def catalog(self, *, max_risk: int | None = None, include_forbidden: bool = False) -> list[dict[str, Any]]:
        """Tool descriptions safe to show to the LLM (never includes handlers or forbidden tools by default)."""
        out = []
        for spec in self._tools.values():
            if spec.risk.name == "FORBIDDEN" and not include_forbidden:
                continue
            if max_risk is not None and spec.risk > max_risk:
                continue
            out.append(spec.catalog_entry())
        return sorted(out, key=lambda e: e["name"])

    # execution -----------------------------------------------------------------------------------
    def execute(self, name: str, raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        call_id = self._rt.new_id("tc")
        token = bind_context(incident_id=ctx.incident_id or "", agent_run_id=ctx.agent_run_id or "", tool_call_id=call_id)
        try:
            with self._tracer.span(f"tool.{name}", incident_id=ctx.incident_id, agent_run_id=ctx.agent_run_id, tool_call_id=call_id):
                return self._execute(name, raw_args, ctx, call_id)
        finally:
            reset_context(token)

    def _execute(self, name: str, raw_args: dict[str, Any], ctx: ToolContext, call_id: str) -> ToolResult:
        # Outside the try: a lost lease must abort the run, not be recorded as a failed tool call
        # (that write would itself be a mutation by a worker that no longer owns the incident).
        fence_guard()
        started_at = self._rt.now()
        t0 = time.perf_counter()
        spec: ToolSpec | None = None
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        flags: list[str] = []
        status, data, error, untrusted, summary = ToolCallStatus.ERROR, None, None, False, ""
        try:
            spec = self.get(name)
            args = spec.validate(raw_args)
            decision = self.policy.decide(spec, args, ctx, approval_valid=False)
            used_approval = None
            if decision.effect == PolicyEffect.REQUIRE_APPROVAL and ctx.approval is not None:
                fingerprint = action_fingerprint(ctx.incident_id or "", spec.name, args)
                why_not = self._approvals.validate_for_execution(ctx.approval, fingerprint)
                if why_not is None:
                    decision = self.policy.decide(spec, args, ctx, approval_valid=True)
                    used_approval = ctx.approval.id
                else:
                    decision.reasons.append(f"approval rejected: {why_not}")
            if decision.effect == PolicyEffect.DENY:
                status, summary = ToolCallStatus.DENIED, "; ".join(decision.reasons)
                error = {"code": "tool_not_authorized", "message": summary, "requires_approval": False}
            elif decision.effect == PolicyEffect.REQUIRE_APPROVAL:
                status, summary = ToolCallStatus.REQUIRES_APPROVAL, "; ".join(decision.reasons)
                error = {"code": "tool_not_authorized", "message": summary, "requires_approval": True}
            else:
                if used_approval and not self._approvals.consume(used_approval):
                    status, summary = ToolCallStatus.DENIED, "approval already consumed"
                    error = {"code": "tool_not_authorized", "message": summary, "requires_approval": True}
                else:
                    data, untrusted, flags = self._run(spec, args)
                    status, summary = ToolCallStatus.SUCCESS, str(data.get("message", "ok")) if data else "ok"
        except ToolValidationError as exc:
            status, error, summary = ToolCallStatus.INVALID, exc.to_dict(), exc.message
        except ToolTimeoutError as exc:
            status, error, summary = ToolCallStatus.TIMEOUT, exc.to_dict(), exc.message
        except RootLensError as exc:
            status, error, summary = ToolCallStatus.ERROR, exc.to_dict(), exc.message
        except Exception as exc:  # noqa: BLE001 - handler bugs must never crash the agent loop
            err = ToolExecutionError(f"{type(exc).__name__}: {exc}", tool=name)
            status, error, summary = ToolCallStatus.ERROR, err.to_dict(), err.message
        duration_ms = round((time.perf_counter() - t0) * 1000, 3)
        result = ToolResult(call_id, name, status, duration_ms, data, error, untrusted, flags, summary)
        self._record(result, spec, args, ctx, started_at)
        return result

    def _run(self, spec: ToolSpec, args: dict[str, Any]) -> tuple[dict[str, Any], bool, list[str]]:
        future = self._pool.submit(spec.handler, args)
        try:
            out = future.result(timeout=spec.timeout_s)
        except FutureTimeout as exc:
            future.cancel()   # best effort: a running thread cannot be killed (see docs/SECURITY.md)
            raise ToolTimeoutError(f"{spec.name} timed out after {spec.timeout_s}s", tool=spec.name) from exc
        data = out.to_dict() if hasattr(out, "to_dict") else serialize(out)
        if not isinstance(data, dict):
            raise ToolExecutionError(f"{spec.name} returned a non-object result")
        flags = sorted(set(data.get("injection_flags", []))) if spec.returns_untrusted else []
        return data, spec.returns_untrusted, flags

    def _record(self, result: ToolResult, spec: ToolSpec | None, args: dict[str, Any], ctx: ToolContext,
                started_at: Any) -> None:
        risk = spec.risk if spec else None
        record = ToolCallRecord(
            id=result.tool_call_id, tool=result.tool, args=args, risk=risk if risk is not None else RiskLevel.FORBIDDEN,
            principal=ctx.principal.id, status=result.status, started_at=started_at, duration_ms=result.duration_ms,
            incident_id=ctx.incident_id, agent_run_id=ctx.agent_run_id, error=result.error,
            result_summary=result.summary[:300])
        self._repo.add_tool_call(record)
        outcome = {ToolCallStatus.SUCCESS: "success", ToolCallStatus.DENIED: "denied",
                   ToolCallStatus.REQUIRES_APPROVAL: "approval_required"}.get(result.status, "error")
        if outcome == "success" and isinstance(result.data, dict) and result.data.get("success") is False:
            # The tool ran, but the action it requested reported failure; that is not an audit success.
            # Status/policy/approval semantics are unchanged (workflow reads data["success"] itself).
            outcome = "action_failed"
        self._audit.record(
            actor=ctx.principal.id, action="tool_call", outcome=outcome, resource_type="tool", resource_id=result.tool,
            incident_id=ctx.incident_id,
            details={"tool_call_id": result.tool_call_id, "args": args, "status": result.status.value,
                     "risk": risk.name if risk is not None else "UNKNOWN", "duration_ms": result.duration_ms,
                     "agent_run_id": ctx.agent_run_id, "summary": result.summary[:300],
                     "injection_flags": result.injection_flags})
        if self._metrics:
            self._metrics.inc("tool_calls_total", tool=result.tool, status=result.status.value)
            self._metrics.observe("tool_call_duration_seconds", result.duration_ms / 1000, tool=result.tool)
