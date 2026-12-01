# API startup resilience (Stage 3)

Status: implemented and verified against the disposable integration stack
(`tests/integration/test_70_api_startup.py`).

## 1. The failure being fixed

`app_factory()` used to build the core eagerly. If PostgreSQL was unreachable when the
container started — DNS not ready, database restarting, wrong host — `create_all` or the
first probe raised `OperationalError` out of the factory, uvicorn exited, Docker's
`restart: unless-stopped` started it again, and the container crash-looped. The process
never became healthy, `/readyz` never answered, and restart counts climbed (49 on the
development API during the Stage 2 outage).

Increasing Docker restart delays would only hide this: the process must distinguish
"dependency temporarily missing" from "my configuration or program is broken".

## 2. Design

```
uvicorn --factory app_factory
  +- configure_logging(); Settings.from_env()   # configuration errors fail fast, always
  +- lifespan
       +- attempt 1 (inline, in a worker thread)
       |     +- success       -> install core, serve normally
       |     +- transient     -> StartupPending -> background retry task
       |     +- non-transient -> log api_startup_failed and abort startup (no retry)
       +- background task: retry with bounded exponential backoff + jitter
             +- stop.wait(delay)   # SIGTERM/SIGINT ends the wait immediately
```

| Property | Implementation |
|---|---|
| Nothing is served on a half-built core | `DeferredCore` raises `HTTPException(503)` on any attribute access until `install()` |
| Liveness works while dependencies are down | `/healthz` touches neither PostgreSQL nor Redis, so it answers 200 |
| Readiness is honest | `/readyz` probes `repo.list_incidents()` and `kv.get()`; 503 until both succeed |
| Programming/schema/config errors stay visible | `is_transient_infra_error()` gates the retry; anything else propagates out of the lifespan |
| Bounded, jittered retry | `startup_backoff(n) = min(base * 2^(n-1), max) * U(0.8, 1.2)`, default 1 s base, 30 s cap |
| Shutdown during backoff is fast | the wait is `stop.wait(delay)`, not `time.sleep`; SIGTERM sets the event |
| Bounded connection attempts | the SQLAlchemy engine uses `connect_timeout=5`, so a black-holed host cannot hang startup |
| Structured logs | `api_startup_ready`, `api_startup_retry`, `api_startup_failed`, `api_startup_aborted` |

The first attempt is inline on purpose. When the dependency is fine — the normal case —
startup is unchanged and the readiness gate never engages. Only a proven transient
failure defers the rest to the background.

## 3. Observed behaviour (real run)

`tests/integration/test_70_api_startup.py` stops PostgreSQL, waits until the port
refuses connections, restarts the API container, then asserts:

- `/healthz` returns 200 within the timeout;
- `RestartCount` does **not** increase (no crash loop);
- `/readyz` returns 503 while PostgreSQL is down;
- the container log contains `api_startup_retry`;
- after PostgreSQL returns, `/readyz` reaches 200 with no manual action.

Captured log excerpt from the isolated reproduction
(`artifacts/integration/api-test-70-full.log`):

```json
{"attempt": 2, "delay_s": 2.008, "error_class": "OperationalError", "event": "api_startup_retry",
 "error": "failed to resolve host 'postgres-test': [Errno -2] Name or service not known"}
{"attempt": 3, "delay_s": 4.234, "error_class": "OperationalError", "event": "api_startup_retry",
 "error": "connection to server at \"172.19.0.4\", port 5432 failed: Connection refused"}
{"attempt": 4, "event": "api_startup_ready"}
```

## 4. Docker interaction

| Health check / policy | Interaction |
|---|---|
| `healthcheck` on `/healthz` | Answers 200 during a dependency outage, so Docker does not restart a process that is behaving correctly |
| `/readyz` | Fails during the outage; that is the signal for load balancers, not for restarting the process |
| `restart: unless-stopped` | Now only restarts on genuine crashes; startup outages no longer increment `RestartCount` |

A readiness-aware orchestrator (Kubernetes) routes no traffic to an unready pod while it
waits, and liveness keeps the process alive.

## 5. Deliberate limits

- The retry loop never gives up on a transient outage: it waits for the dependency rather
  than exiting. A permanently wrong host therefore produces an unready container that
  logs retries — the intended operator signal, as opposed to a crash loop.
- `/healthz` deliberately does not verify dependencies; that is `/readyz`'s job.
- If the schema is lost (for example a PostgreSQL data directory recreated empty), an
  already-running API stays unready: schema creation happens at startup only
  (`ROOTLENS_CREATE_SCHEMA=1`). Restarting the API recreates it. Durable deployments
  should use migrations instead.
- The retry task is in-process. A process killed during backoff simply starts the
  sequence again on restart.
- Verified on Windows + Docker Desktop only.
