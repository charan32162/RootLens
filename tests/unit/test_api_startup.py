"""API startup resilience: retry only transient failures, stay unready, fail fast on real errors."""

from __future__ import annotations

import importlib.util
import os
import threading
import time
import unittest
from unittest.mock import patch

from rootlens.config import StartupConfig
from rootlens.core import RootLensCore
from rootlens.enums import Role

HAVE_API = all(importlib.util.find_spec(m) for m in ("fastapi", "httpx", "pydantic"))
HAVE_DB = importlib.util.find_spec("sqlalchemy") is not None


def _pg_down(message: str = "connection refused") -> Exception:
    if HAVE_DB:
        from sqlalchemy.exc import OperationalError
        return OperationalError("connect", {}, ConnectionError(message))
    return ConnectionError(message)


def _bad_schema() -> Exception:
    if HAVE_DB:
        from sqlalchemy.exc import ProgrammingError
        return ProgrammingError("SELECT 1", {}, Exception('relation "incidents" does not exist'))
    return ValueError("relation does not exist")


@unittest.skipUnless(HAVE_API, "fastapi/httpx/pydantic not installed")
class StartupRetry(unittest.TestCase):
    def setUp(self) -> None:
        from rootlens.integrations.fastapi_app import startup_with_retry
        self.startup_with_retry = startup_with_retry
        self.core = RootLensCore.build_simulated()
        self.config = StartupConfig(base_delay_s=1.0, max_delay_s=2.0, jitter=0.0)

    def test_transient_failures_retry_until_the_dependency_returns(self) -> None:
        calls, waits = [], []

        def build() -> RootLensCore:
            calls.append(1)
            if len(calls) < 3:
                raise _pg_down()
            return self.core

        built = self.startup_with_retry(build, stop=threading.Event(), config=self.config,
                                        sleep=waits.append, jitter=lambda _lo, _hi: 1.0)

        self.assertIs(built, self.core)
        self.assertEqual(len(calls), 3)
        self.assertEqual(waits, [1.0, 2.0])                     # exponential, capped

    def test_backoff_is_capped(self) -> None:
        calls, waits = [], []

        def build() -> RootLensCore:
            calls.append(1)
            if len(calls) < 5:
                raise _pg_down()
            return self.core

        self.startup_with_retry(build, stop=threading.Event(), config=self.config,
                                sleep=waits.append, jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(waits, [1.0, 2.0, 2.0, 2.0])

    def test_programming_error_is_not_retried_and_stays_visible(self) -> None:
        calls = []

        def build() -> RootLensCore:
            calls.append(1)
            raise ValueError("bad configuration")

        with self.assertRaises(ValueError):
            self.startup_with_retry(build, stop=threading.Event(), config=self.config,
                                    sleep=lambda _d: None, jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(len(calls), 1)

    def test_schema_error_is_not_retried(self) -> None:
        calls = []

        def build() -> RootLensCore:
            calls.append(1)
            raise _bad_schema()

        with self.assertRaises(Exception):
            self.startup_with_retry(build, stop=threading.Event(), config=self.config,
                                    sleep=lambda _d: None, jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(len(calls), 1)

    def test_probe_failure_is_not_retried(self) -> None:
        calls = []

        def build() -> RootLensCore:
            calls.append(1)
            return self.core

        def probe(_core: RootLensCore) -> None:
            raise _bad_schema()

        with self.assertRaises(Exception):
            self.startup_with_retry(build, stop=threading.Event(), config=self.config, probe=probe,
                                    sleep=lambda _d: None, jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(len(calls), 1)

    def test_shutdown_signal_during_backoff_aborts_promptly(self) -> None:
        from rootlens.integrations.fastapi_app import StartupAborted

        stop, calls = threading.Event(), []

        def build() -> RootLensCore:
            calls.append(1)
            raise _pg_down()

        with self.assertRaises(StartupAborted):
            self.startup_with_retry(build, stop=stop, config=self.config,
                                    sleep=lambda _d: stop.set(), jitter=lambda _lo, _hi: 1.0)
        self.assertEqual(len(calls), 1)


@unittest.skipUnless(HAVE_API, "fastapi/httpx/pydantic not installed")
class ReadinessGating(unittest.TestCase):
    def _client(self, core=None, bootstrap=None, startup=None):
        from fastapi.testclient import TestClient
        from rootlens.integrations.fastapi_app import create_app
        from rootlens.security.auth import JwtCodec, UserDirectory

        base = RootLensCore.build_simulated()
        users = UserDirectory()
        users.add("op", "password-123", Role.OPERATOR)
        return TestClient(create_app(core, JwtCodec("k" * 40, base.rt.wall_clock), users,
                                     bootstrap=bootstrap, startup=startup))

    def test_liveness_is_ok_while_readiness_is_not_ready(self) -> None:
        with self._client(None) as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
            ready = client.get("/readyz")
            self.assertEqual(ready.status_code, 503)
            self.assertIn("starting", ready.text)
            # No endpoint may serve on a half-built core, including authentication helpers.
            self.assertEqual(client.post("/api/v1/auth/login",
                                         json={"username": "op", "password": "password-123"}).status_code, 503)

    def test_readiness_reports_unavailable_when_a_dependency_fails(self) -> None:
        core = RootLensCore.build_simulated()
        core.repo.list_incidents = lambda *_a, **_k: (_ for _ in ()).throw(ConnectionError("postgres down"))

        with self._client(core) as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
            ready = client.get("/readyz")
            self.assertEqual(ready.status_code, 503)
            self.assertIn("dependencies unavailable", ready.text)

    def test_readiness_is_ok_for_a_ready_core(self) -> None:
        with self._client(RootLensCore.build_simulated()) as client:
            self.assertEqual(client.get("/readyz").json(), {"status": "ready"})

    def test_bootstrap_runs_during_lifespan_and_installs_the_core(self) -> None:
        calls = []
        core = RootLensCore.build_simulated()

        def bootstrap() -> RootLensCore:
            calls.append(1)
            return core

        with self._client(None, bootstrap=bootstrap) as client:
            self.assertEqual(calls, [1])
            self.assertEqual(client.get("/readyz").status_code, 200)

    def test_transient_outage_serves_503_then_becomes_ready_when_the_dependency_returns(self) -> None:
        calls, release = [], threading.Event()
        core = RootLensCore.build_simulated()
        fast = StartupConfig(base_delay_s=0.01, max_delay_s=0.02, jitter=0.0)

        def bootstrap() -> RootLensCore:
            calls.append(1)
            if len(calls) == 1:
                raise _pg_down()            # PostgreSQL is down at boot
            release.wait(5)                 # hold the retry so the unready window is observable
            return core

        with self._client(None, bootstrap=bootstrap, startup=fast) as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertEqual(client.get("/readyz").status_code, 503)
            release.set()                   # PostgreSQL returns
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and client.get("/readyz").status_code != 200:
                time.sleep(0.02)
            self.assertEqual(client.get("/readyz").json(), {"status": "ready"})
            self.assertGreaterEqual(len(calls), 2)

    def test_invalid_configuration_fails_fast_in_the_process_entrypoint(self) -> None:
        from rootlens.integrations.fastapi_app import app_factory

        env = {"ROOTLENS_ENVIRONMENT": "production", "ROOTLENS_JWT_SECRET": "too-short"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
            app_factory()


if __name__ == "__main__":
    unittest.main()
