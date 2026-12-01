"""Infrastructure integrations (PostgreSQL, Redis, OpenAI-compatible LLM, FastAPI, LangGraph, OpenTelemetry).

STATUS: UNVERIFIED. These modules were written against documented library APIs but could NOT be executed in the
build environment (no network, none of the dependencies installed). They are syntax-checked and import-guarded only.
The port contract tests in tests/contract/contracts.py define what 'working' means: run them against these adapters
(see PROJECT_STATUS.md for the exact commands) before trusting them.

Nothing in the domain core imports this package; it is wired in only by `bootstrap.py`.
"""
