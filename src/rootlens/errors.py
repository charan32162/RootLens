"""Structured error hierarchy. Every error serialises to a stable dict."""

from __future__ import annotations

from typing import Any


class RootLensError(Exception):
    code = "rootlens_error"
    retryable = False

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "retryable": self.retryable, "details": self.details}


class ValidationError(RootLensError):
    code = "validation_error"


class NotFoundError(RootLensError):
    code = "not_found"


class InvalidTransitionError(RootLensError):
    code = "invalid_transition"


class AuthenticationError(RootLensError):
    code = "authentication_failed"


class PermissionDeniedError(RootLensError):
    code = "permission_denied"


class ApprovalError(RootLensError):
    code = "approval_error"


class DuplicateEventError(RootLensError):
    """The store already holds an event with this event_key (unique constraint)."""

    code = "duplicate_event"


class ToolError(RootLensError):
    code = "tool_error"


class ToolNotFoundError(ToolError):
    code = "tool_not_found"


class ToolValidationError(ToolError):
    code = "tool_invalid_arguments"


class ToolAuthorizationError(ToolError):
    code = "tool_not_authorized"

    def __init__(self, message: str, requires_approval: bool = False, **details: Any) -> None:
        super().__init__(message, requires_approval=requires_approval, **details)
        self.requires_approval = requires_approval


class ToolTimeoutError(ToolError):
    code = "tool_timeout"
    retryable = True


class ToolExecutionError(ToolError):
    code = "tool_execution_failed"


class LLMError(RootLensError):
    code = "llm_error"
    retryable = True


class LLMTimeoutError(LLMError):
    code = "llm_timeout"


class LLMOutputError(LLMError):
    code = "llm_malformed_output"


class CircuitOpenError(RootLensError):
    code = "circuit_open"


class AgentLoopError(RootLensError):
    code = "agent_loop_exceeded"


class ConcurrencyError(RootLensError):
    code = "concurrency_conflict"
    retryable = True


class LockLostError(RootLensError):
    """The processing lease was lost (expired, or taken over by a newer epoch).

    Raised before a mutation, never after: the run must abandon its work instead of writing a
    stale result over the worker that now owns the incident.
    """

    code = "lock_lost"
    retryable = True
