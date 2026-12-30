
"""FastAPI application. UNVERIFIED - see integrations/__init__.py.
Run with: uvicorn rootlens.integrations.fastapi_app:app_factory --factory

All business logic lives in RootLensCore; endpoints are thin:
authenticate -> authorise -> call core -> map errors.

Endpoints are synchronous (`def`) so FastAPI runs them in its
threadpool; the core is blocking by design.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import threading
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Annotated, Any

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from rootlens.config import Settings, StartupConfig
from rootlens.core import RootLensCore
from rootlens.enums import Role
from rootlens.errors import (
    AuthenticationError,
    ConcurrencyError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
    RootLensError,
    ValidationError,
)
from rootlens.integrations.bootstrap import SIM_COMMANDS, build_core_from_env
from rootlens.models import Principal, serialize
from rootlens.observability import bind_context, configure_logging, get_logger, log_event, reset_context
from rootlens.resilience import is_transient_infra_error
from rootlens.runtime import SystemClock
from rootlens.security.auth import JwtCodec, UserDirectory, require_role
from rootlens.security.ratelimit import RateLimiter, RateLimitExceeded
from rootlens.simulation.scenarios import SCENARIOS


_STATUS = {
    ValidationError: 422,
    NotFoundError: 404,
    AuthenticationError: 401,
    PermissionDeniedError: 403,
    InvalidTransitionError: 409,
    ConcurrencyError: 409,
    RateLimitExceeded: 429,
}


_log = get_logger("rootlens.api")


class StartupAborted(Exception):
    """A shutdown signal arrived while waiting for dependencies: stay unready, then exit cleanly."""


class StartupPending(Exception):
    """The first attempt hit a transient failure; remaining retries run while the app serves 503."""


class DeferredCore:
    """Stands in for RootLensCore until startup succeeds.

    Every attribute access before then is a 503, so no endpoint can serve on a half-built core and
    readiness cannot be reported before PostgreSQL and Redis are actually usable.
    """

    def __init__(self, core: RootLensCore | None = None) -> None:
        self._core = core
        self._ready = threading.Event()
        if core is not None:
            self._ready.set()

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._core is not None

    def install(self, core: RootLensCore) -> None:
        self._core = core
        self._ready.set()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if not self.is_ready:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "service is starting; dependencies are not ready yet",
            )
        return getattr(self._core, name)


def startup_backoff(attempt: int, config: StartupConfig,
                    jitter: Callable[[float, float], float] = random.uniform) -> float:
    """Bounded exponential backoff with jitter; attempt is 1-based."""
    delay = min(config.base_delay_s * (2 ** max(0, attempt - 1)), config.max_delay_s)
    return max(0.0, delay * jitter(1.0 - config.jitter, 1.0 + config.jitter))


def startup_with_retry(build: Callable[[], RootLensCore], *, stop: threading.Event,
                       config: StartupConfig, probe: Callable[[RootLensCore], None] | None = None,
                       sleep: Callable[[float], object] | None = None,
                       jitter: Callable[[float, float], float] = random.uniform,
                       prior_attempts: int = 0, attempts_limit: int | None = None) -> RootLensCore:
    """Build the core, retrying ONLY transient connection failures until it succeeds or shutdown starts.

    Programming, schema and configuration errors propagate immediately: they must stay visible instead of
    being hidden behind a retry loop. The wait goes through `stop.wait` by default, so SIGTERM ends it.
    """
    attempt = prior_attempts
    while not stop.is_set():
        attempt += 1
        try:
            core = build()
            if probe is not None:
                probe(core)
        except Exception as exc:
            if not is_transient_infra_error(exc):
                log_event(_log, "api_startup_failed", attempt=attempt,
                          error_class=type(exc).__name__, error=str(exc)[:300])
                raise
            if attempts_limit is not None and attempt >= attempts_limit:
                raise StartupPending(f"dependency still unavailable after {attempt} attempt(s)") from exc
            delay = startup_backoff(attempt, config, jitter)
            log_event(_log, "api_startup_retry", attempt=attempt, delay_s=round(delay, 3),
                      error_class=type(exc).__name__, error=str(exc)[:200])
            (sleep or stop.wait)(delay)
            continue
        log_event(_log, "api_startup_ready", attempt=attempt)
        return core
    raise StartupAborted("shutdown requested during startup")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginRequest(Strict):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class TokenResponse(Strict):
    access_token: str
    token_type: str = "bearer"


class EventIn(Strict):
    source: str = Field(
        description="Service emitting the event, e.g. 'payment-api'"
    )
    event_type: str = Field(
        description="One of the supported operational event types"
    )
    severity: str = Field(
        description="info | low | medium | high | critical"
    )
    timestamp: datetime = Field(
        description="ISO-8601 timestamp WITH timezone"
    )
    metadata: dict[str, Any] = Field(default_factory=dict)
    event_id: str | None = Field(
        default=None,
        max_length=128,
        description="Optional idempotency key",
    )


class IncidentIn(Strict):
    source: str
    event_type: str
    severity: str
    title: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecision(Strict):
    approval_id: str
    approve: bool
    comment: str = Field(default="", max_length=500)


class ResolveIn(Strict):
    note: str = Field(default="", max_length=400)


def create_app(
    core: RootLensCore | None,
    jwt: JwtCodec,
    users: UserDirectory,
    *,
    bootstrap: Callable[[], RootLensCore] | None = None,
    startup: StartupConfig | None = None,
) -> FastAPI:
    """Build the application.

    `core` is used as-is when supplied (tests, embedders). `bootstrap` is used by the process entrypoint:
    it is retried with bounded backoff in the lifespan, and the app serves 503 until it succeeds.
    """
    stop = threading.Event()
    config = startup or StartupConfig()
    deferred = DeferredCore(core)
    # Every endpoint reads through the deferred proxy, so an attribute access before startup
    # succeeds raises 503 instead of touching a half-built core.
    services: DeferredCore = deferred

    def first_attempt() -> RootLensCore:
        return startup_with_retry(bootstrap, stop=stop, config=config,  # type: ignore[arg-type]
                                  probe=_probe_dependencies, attempts_limit=1)

    def remaining_attempts() -> None:
        try:
            built = startup_with_retry(bootstrap, stop=stop, config=config,  # type: ignore[arg-type]
                                       probe=_probe_dependencies, prior_attempts=1)
        except StartupAborted:
            return
        deferred.install(built)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task | None = None
        previous: dict[int, Any] = {}
        if bootstrap is not None and not deferred.is_ready:
            previous = _install_stop_handlers(stop)
            try:
                # First attempt inline: a programming/schema/config error must abort startup visibly.
                deferred.install(await run_in_threadpool(first_attempt))
            except StartupPending:
                # Transient outage: keep retrying in the background while /readyz answers 503.
                task = asyncio.create_task(run_in_threadpool(remaining_attempts))
            except StartupAborted:
                log_event(_log, "api_startup_aborted")
        elif bootstrap is None and not deferred.is_ready:
            log_event(_log, "api_started_without_core")
        try:
            yield
        finally:
            stop.set()
            if task is not None:
                with suppress(Exception):
                    await task
            _restore_handlers(previous)

    app = FastAPI(
        title="RootLens",
        version="1.0.0",
        lifespan=lifespan,
        description=(
            "RootLens - Autonomous AI Incident Response & Root Cause "
            "Analysis Platform. All state-changing agent actions are "
            "policy-gated; approvals require an OPERATOR or ADMIN."
        ),
    )

    limiters: dict[str, RateLimiter] = {}
    limiter_lock = threading.Lock()

    def limiter_for(name: str, per_minute: int) -> RateLimiter:
        with limiter_lock:
            if name not in limiters:
                limiters[name] = RateLimiter(services.kv, services.rt.wall_clock, per_minute)
            return limiters[name]

    # ---- request context middleware ----

    @app.middleware("http")
    async def request_context(
        request: Request,
        call_next: Any,
    ) -> Response:

        rid = request.headers.get("x-request-id") or str(uuid.uuid4())
        token = bind_context(request_id=rid)

        try:
            resp = await call_next(request)
        finally:
            reset_context(token)

        resp.headers["x-request-id"] = rid
        return resp

    # ---- exception handling ----

    @app.exception_handler(RootLensError)
    async def rootlens_error(
        _: Request,
        exc: RootLensError,
    ) -> JSONResponse:

        code = next(
            (
                code
                for error_type, code in _STATUS.items()
                if isinstance(exc, error_type)
            ),
            500 if not exc.retryable else 503,
        )

        return JSONResponse(
            status_code=code,
            content=exc.to_dict(),
        )

    # ---- authentication dependency ----

    def principal(
        authorization: Annotated[str | None, Header()] = None,
    ) -> Principal:

        if (
            not authorization
            or not authorization.lower().startswith("bearer ")
        ):
            raise AuthenticationError("missing bearer token")

        p = jwt.decode(authorization[7:])
        limiter_for("principal", services.settings.rate_limit_per_minute).check(p.id)

        return p

    # ---- health ----

    @app.get(
        "/healthz",
        tags=["ops"],
        summary="Liveness probe",
        description="Returns 200 while the process is running.",
    )
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/readyz",
        tags=["ops"],
        summary="Readiness probe",
        description="200 only if PostgreSQL and Redis answer.",
    )
    def readyz() -> dict[str, str]:

        if not deferred.is_ready:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "service is starting",
            )

        try:
            services.repo.list_incidents(set())
            services.kv.get("readyz")

        except Exception as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "dependencies unavailable",
            ) from exc

        return {"status": "ready"}

    @app.get(
        "/metrics",
        tags=["ops"],
        summary="Prometheus metrics",
        response_class=PlainTextResponse,
    )
    def metrics() -> str:
        return services.metrics.render_prometheus()

    # ---- authentication routes ----

    @app.post(
        "/api/v1/auth/login",
        tags=["auth"],
        response_model=TokenResponse,
        summary="Exchange credentials for a JWT",
        responses={
            401: {"description": "invalid credentials"},
        },
    )
    def login(
        body: LoginRequest,
        request: Request,
    ) -> TokenResponse:

        limiter_for("login", 10).check(
            f"login:{request.client.host if request.client else 'unknown'}"
        )

        p = users.authenticate(body.username, body.password)

        return TokenResponse(
            access_token=jwt.encode(p.id, p.role)
        )

    # ---- events and incidents ----

    @app.post(
        "/api/v1/events",
        tags=["ingestion"],
        status_code=202,
        summary="Ingest an operational event",
        description=(
            "Validated, de-duplicated, correlated into an incident "
            "and queued for the agent. Requires OPERATOR+."
        ),
        responses={
            202: {
                "description": "created | correlated | context | duplicate"
            },
            422: {"description": "invalid event"},
        },
    )
    def post_event(
        body: EventIn,
        p: Principal = Depends(principal),
    ) -> dict[str, Any]:

        require_role(p, Role.OPERATOR)

        r = services.ingest(
            body.model_dump(mode="json", exclude_none=True),
            actor=p.id,
        )

        return {
            "status": r.status,
            "event_id": r.event_id,
            "incident_id": r.incident_id,
        }

    @app.post(
        "/api/v1/incidents",
        tags=["incidents"],
        status_code=201,
        summary="Open an incident manually (no correlation)",
    )
    def post_incident(
        body: IncidentIn,
        p: Principal = Depends(principal),
    ) -> dict[str, Any]:

        require_role(p, Role.OPERATOR)

        ev = {
            "source": body.source,
            "event_type": body.event_type,
            "severity": body.severity,
            "timestamp": services.rt.now().isoformat(),
            "metadata": body.metadata,
        }

        r = services.ingest(
            ev,
            actor=p.id,
            force_new=True,
        )

        return {"incident_id": r.incident_id}

    @app.get(
        "/api/v1/incidents",
        tags=["incidents"],
        summary="List incidents",
    )
    def list_incidents(
        p: Principal = Depends(principal),
        active: bool = False,
    ) -> list[dict[str, Any]]:

        incs = services.repo.list_incidents()

        return [
            i.to_dict()
            for i in incs
            if not (active and i.is_terminal)
        ]

    @app.get(
        "/api/v1/incidents/{incident_id}",
        tags=["incidents"],
        summary="Incident detail with investigation, plans and approvals",
    )
    def get_incident(
        incident_id: str,
        p: Principal = Depends(principal),
    ) -> dict[str, Any]:

        inc = services.repo.get_incident(incident_id)

        return {
            "incident": inc.to_dict(),
            "investigations": serialize(
                services.repo.investigations(incident_id)
            ),
            "plans": serialize(
                services.repo.plans(incident_id)
            ),
            "approvals": serialize(
                services.repo.approvals(incident_id)
            ),
        }

    @app.get(
        "/api/v1/incidents/{incident_id}/timeline",
        tags=["incidents"],
        summary="Chronological incident timeline",
    )
    def timeline(
        incident_id: str,
        p: Principal = Depends(principal),
    ) -> list[dict[str, Any]]:

        services.repo.get_incident(incident_id)

        return serialize(
            services.repo.timeline(incident_id)
        )

    @app.get(
        "/api/v1/incidents/{incident_id}/report",
        tags=["incidents"],
        summary="Incident report (JSON, or Markdown with ?format=md)",
    )
    def report(
        incident_id: str,
        p: Principal = Depends(principal),
        format: str = "json",
    ) -> Any:

        if format == "md":
            return PlainTextResponse(
                services.report_markdown(incident_id),
                media_type="text/markdown",
            )

        return services.report(incident_id)

    # ---- approvals ----

    @app.post(
        "/api/v1/incidents/{incident_id}/approve",
        tags=["approvals"],
        summary="Approve or reject a pending remediation",
        description=(
            "OPERATOR or ADMIN only. The approval is bound "
            "to one exact action and is single-use."
        ),
        responses={
            403: {"description": "insufficient role"},
            404: {"description": "approval not found"},
            409: {"description": "already decided or expired"},
        },
    )
    def approve(
        incident_id: str,
        body: ApprovalDecision,
        p: Principal = Depends(principal),
    ) -> dict[str, Any]:

        services.decide(
            incident_id,
            body.approval_id,
            p,
            body.approve,
            body.comment,
            resume=False,
        )

        return {
            "status": "approved" if body.approve else "rejected",
            "incident_id": incident_id,
        }

    # ---- incident resolution ----

    @app.post(
        "/api/v1/incidents/{incident_id}/resolve",
        tags=["incidents"],
        summary="Manually mark an incident resolved",
    )
    def resolve(
        incident_id: str,
        body: ResolveIn,
        p: Principal = Depends(principal),
    ) -> dict[str, Any]:

        return services.resolve(
            incident_id,
            p,
            body.note,
        ).to_dict()

    # ---- simulations ----

    @app.post(
        "/api/v1/simulations/{scenario}/trigger",
        tags=["simulation"],
        status_code=202,
        summary="Trigger a simulated failure scenario",
        description=(
            "Queues the scenario for the worker, which owns "
            "the simulated environment. ADMIN/OPERATOR only."
        ),
    )
    def trigger(
        scenario: str,
        p: Principal = Depends(principal),
    ) -> dict[str, str]:

        require_role(p, Role.OPERATOR)

        if scenario not in SCENARIOS:
            raise NotFoundError(
                "unknown scenario",
                scenario=scenario,
                available=sorted(SCENARIOS),
            )

        services.queue.enqueue(
            SIM_COMMANDS,
            scenario,
        )

        return {
            "status": "queued",
            "scenario": scenario,
        }

    # ---- real-time updates (Server-Sent Events) ----

    @app.get(
        "/api/v1/stream",
        tags=["realtime"],
        summary="SSE stream of incident state changes and timeline entries",
    )
    async def stream(
        p: Principal = Depends(principal),
        incident_id: str | None = None,
    ) -> StreamingResponse:

        async def gen() -> AsyncIterator[str]:

            seen: dict[str, int] = {}

            while True:
                incs = await run_in_threadpool(
                    services.repo.list_incidents
                )

                for inc in incs:

                    if incident_id and inc.id != incident_id:
                        continue

                    tl = await run_in_threadpool(
                        services.repo.timeline,
                        inc.id,
                    )

                    for entry in tl[seen.get(inc.id, 0):]:
                        yield (
                            "event: timeline\n"
                            f"data: {json.dumps({
                                'incident_id': inc.id,
                                'state': inc.state.value,
                                'entry': serialize(entry),
                            })}\n\n"
                        )

                    seen[inc.id] = len(tl)

                yield ": keep-alive\n\n"

                await asyncio.sleep(1.0)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return app


def _probe_dependencies(core: RootLensCore) -> None:
    """A real check, not a configuration check: PostgreSQL must answer a query on the schema, Redis a read."""
    core.repo.list_incidents(set())
    core.kv.get("startup:probe")


def _install_stop_handlers(stop: threading.Event) -> dict[int, Any]:
    """Turn SIGTERM/SIGINT during startup backoff into a prompt abort, then chain to the previous handler."""
    previous: dict[int, Any] = {}
    if threading.current_thread() is not threading.main_thread():
        return previous

    def handler(signum: int, frame: Any) -> None:
        stop.set()
        previous_handler = previous.get(signum)
        if callable(previous_handler):
            previous_handler(signum, frame)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handler)
        except (ValueError, OSError):
            previous.pop(sig, None)
    return previous


def _restore_handlers(previous: dict[int, Any]) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def app_factory() -> FastAPI:
    """Process entrypoint: configuration fails fast; database/Redis availability is retried."""
    configure_logging()
    env = dict(os.environ)
    settings = Settings.from_env(env)

    users = UserDirectory()

    if admin_pw := env.get(
        "ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD"
    ):
        # First-run convenience; rotate immediately.
        users.add(
            "admin",
            admin_pw,
            Role.ADMIN,
        )

    def bootstrap() -> RootLensCore:
        return build_core_from_env(
            env,
            create_schema=env.get("ROOTLENS_CREATE_SCHEMA") == "1",
        )[0]

    return create_app(
        None,
        JwtCodec(
            settings.jwt_secret,
            SystemClock(),
            settings.jwt_ttl_s,
        ),
        users,
        bootstrap=bootstrap,
        startup=settings.startup,
    )


__all__ = ["create_app", "app_factory"]
