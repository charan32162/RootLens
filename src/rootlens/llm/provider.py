"""Provider-agnostic request/response types and the LLMProvider port.

A real provider (OpenAI-compatible, see integrations/openai_provider.py) renders the request with
`llm.prompts.render_messages`; the mock provider reads `trusted_state` directly and by construction
never looks at `untrusted`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class UntrustedBlock:
    label: str
    text: str
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class LLMRequest:
    task: str
    system: str
    trusted_state: dict[str, Any]
    output_schema: dict[str, Any]
    untrusted: tuple[UntrustedBlock, ...] = ()
    tool_catalog: tuple[dict[str, Any], ...] = ()
    max_output_tokens: int = 1000
    model: str | None = None


@dataclass
class LLMResponse:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    latency_ms: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)


class LLMProvider(Protocol):
    name: str

    def complete(self, request: LLMRequest, timeout_s: float) -> LLMResponse:
        """Return the raw model text. Must raise LLMTimeoutError / LLMError on provider failures."""
        ...
