"""OpenAI-compatible chat-completions provider (works with OpenAI, Azure OpenAI, vLLM, Ollama, ...). UNVERIFIED.

The API key is read from the environment by the caller and is never logged or placed in a prompt.
"""

from __future__ import annotations

import time

import httpx

from rootlens.errors import LLMError, LLMTimeoutError
from rootlens.llm.prompts import render_messages
from rootlens.llm.provider import LLMRequest, LLMResponse


class OpenAICompatibleProvider:
    name = "openai-compatible"

    def __init__(self, api_key: str, model: str = "gpt-4o-mini", base_url: str = "https://api.openai.com/v1",
                 client: httpx.Client | None = None) -> None:
        if not api_key:
            raise ValueError("an API key is required (set ROOTLENS_LLM_API_KEY)")
        self._model, self._url = model, base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        self._client = client or httpx.Client()

    def complete(self, request: LLMRequest, timeout_s: float) -> LLMResponse:
        body = {"model": request.model or self._model, "messages": render_messages(request), "temperature": 0,
                "max_tokens": request.max_output_tokens, "response_format": {"type": "json_object"}}
        t0 = time.perf_counter()
        try:
            resp = self._client.post(self._url, json=body, headers=self._headers, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("LLM request timed out") from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM transport error: {type(exc).__name__}") from exc
        if resp.status_code in (429, 500, 502, 503, 504):
            raise LLMError(f"LLM provider returned {resp.status_code}")           # retryable (class default)
        if resp.status_code >= 400:
            err = LLMError(f"LLM provider rejected the request ({resp.status_code})")
            err.retryable = False
            raise err
        data = resp.json()
        usage = data.get("usage", {})
        return LLMResponse(text=data["choices"][0]["message"]["content"] or "", prompt_tokens=usage.get("prompt_tokens", 0),
                           completion_tokens=usage.get("completion_tokens", 0), model=data.get("model", self._model),
                           latency_ms=(time.perf_counter() - t0) * 1000)
