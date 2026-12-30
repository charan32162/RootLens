"""Composition root for the full stack (PostgreSQL + Redis + LLM provider). UNVERIFIED - see integrations/__init__.py.

Environment (see .env.example):
  ROOTLENS_DATABASE_URL, ROOTLENS_REDIS_URL, ROOTLENS_LLM_PROVIDER=mock|openai, ROOTLENS_LLM_API_KEY,
  ROOTLENS_LLM_BASE_URL, ROOTLENS_CLOCK_EPOCH (ISO), ROOTLENS_SIM_SPEED, ROOTLENS_JWT_SECRET, ROOTLENS_ENVIRONMENT

Telemetry/executor are the deterministic simulator: there is deliberately NO adapter that touches real infrastructure.
The simulator lives in the worker process; the API enqueues simulation commands for it.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

from rootlens.config import Settings, validate_database_url
from rootlens.core import RootLensCore
from rootlens.graph import default_topology
from rootlens.integrations.redis_adapters import (
    RedisKeyValueStore,
    RedisStreamQueue,
    RedisWorkQueue,
    ReliableListQueue,
)
from rootlens.integrations.sqlalchemy_repository import SqlAlchemyRepository, SqlAuditSink, make_session_factory
from rootlens.llm.mock import MockLLMProvider
from rootlens.llm.provider import LLMProvider
from rootlens.runtime import Clock, Runtime, ScaledClock, UuidFactory
from rootlens.simulation.environment import SimulationEnvironment
from rootlens.simulation.scenarios import SimulationEngine

SIM_COMMANDS = "sim-commands"


def build_work_queue(settings: Settings, url: str) -> RedisStreamQueue | ReliableListQueue:
    """Incident delivery. `list` is the pre-Stage-3 rollback path, selected by configuration only."""
    if settings.queue.mode == "list":
        return ReliableListQueue(RedisWorkQueue.from_url(url))
    if settings.queue.mode != "streams":
        raise ValueError(f"unknown ROOTLENS_QUEUE_MODE {settings.queue.mode!r}")
    return RedisStreamQueue.from_url(url, group=settings.queue.group, maxlen=settings.queue.stream_maxlen)


def build_provider(settings: Settings, env: dict[str, str]) -> LLMProvider:
    if settings.llm_provider == "openai":
        from rootlens.integrations.openai_provider import OpenAICompatibleProvider
        return OpenAICompatibleProvider(env.get("ROOTLENS_LLM_API_KEY", ""), settings.llm_model,
                                        env.get("ROOTLENS_LLM_BASE_URL", "https://api.openai.com/v1"))
    if settings.llm_provider != "mock":
        raise ValueError(f"unknown ROOTLENS_LLM_PROVIDER {settings.llm_provider!r}")
    return MockLLMProvider()


def build_clock(env: dict[str, str]) -> ScaledClock:
    """Simulation clock shared by the API and worker. Never used for security deadlines."""
    speed = float(env.get("ROOTLENS_SIM_SPEED", "1"))
    if env.get("ROOTLENS_ENVIRONMENT", "development") == "production" and speed != 1.0:
        raise ValueError("ROOTLENS_SIM_SPEED must be 1 in production (simulation acceleration is unsafe)")
    epoch = datetime.fromisoformat(env["ROOTLENS_CLOCK_EPOCH"]) if "ROOTLENS_CLOCK_EPOCH" in env else datetime.now(UTC)
    return ScaledClock(epoch.astimezone(UTC), speed)


def build_core_from_env(env: dict[str, str] | None = None, create_schema: bool = False,
                        wall_clock: Clock | None = None) -> tuple[RootLensCore, Settings]:
    env = dict(os.environ if env is None else env)
    settings = Settings.from_env(env)
    validate_database_url(env.get("ROOTLENS_DATABASE_URL", ""), environment=settings.environment)
    clock = build_clock(env)
    sf = make_session_factory(env["ROOTLENS_DATABASE_URL"], create_schema=create_schema)
    sim = SimulationEnvironment(clock)
    # One repository object is the persistence port, the unit of work for ingestion's single
    # commit, and the outbox store: the outbox row must be written through the same transaction.
    repo = SqlAlchemyRepository(sf)
    core = RootLensCore(
        settings=settings, runtime=Runtime(clock, UuidFactory(), wall_clock=wall_clock), repo=repo,
        kv=RedisKeyValueStore.from_url(env["ROOTLENS_REDIS_URL"]),
        queue=RedisWorkQueue.from_url(env["ROOTLENS_REDIS_URL"]),
        work=build_work_queue(settings, env["ROOTLENS_REDIS_URL"]),
        sink=SqlAuditSink(sf), graph=default_topology(), telemetry=sim, executor=sim, provider=build_provider(settings, env),
        engine=SimulationEngine(sim, clock), env=sim, uow=repo, outbox=repo)
    return core, settings
