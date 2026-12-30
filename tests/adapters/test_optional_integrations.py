"""Tests for the UNVERIFIED integration layer. They skip automatically when the optional dependency or service is absent
(which is the case in the offline build environment) - a skip means 'not verified', never 'passed'.

  pip install -e .[api,db,queue,dev]
  python -m unittest tests.adapters.test_optional_integrations -v
  ROOTLENS_TEST_DATABASE_URL=postgresql+psycopg://... ROOTLENS_TEST_REDIS_URL=redis://localhost:6379/15 python -m unittest ...
"""

import importlib.util
import os
import time
import unittest
from urllib.parse import urlsplit

from tests.contract.contracts import AuditSinkContract, KeyValueContract, RepositoryContract

HAVE = lambda mod: importlib.util.find_spec(mod) is not None      # noqa: E731
DB_URL = os.environ.get("ROOTLENS_TEST_DATABASE_URL", "sqlite+pysqlite:///:memory:")
REDIS_URL = os.environ.get("ROOTLENS_TEST_REDIS_URL")


def assert_safe_reset_target(url: str, *, require_isolated_host: bool = False) -> None:
    """Refuse to drop every table unless the target is obviously disposable.

    This module resets the schema before each contract test. It must never be pointed at a
    development/staging database; a typo in ROOTLENS_TEST_DATABASE_URL would otherwise delete it.

    The integration profile sets require_isolated_host=True. That is stricter than a
    database-name check: destructive resets must target exactly the disposable loopback
    service at 127.0.0.1:55432.
    """
    if require_isolated_host:
        parts = urlsplit(url)
        if parts.hostname != "127.0.0.1" or parts.port != 55432:
            raise RuntimeError(
                "refusing to reset outside the isolated disposable test service "
                "(expected 127.0.0.1:55432)"
            )
    if url.startswith("sqlite"):
        if ":memory:" in url or "test" in url.lower():
            return
        raise RuntimeError(
            "refusing to reset a non-test SQLite database; "
            "use ':memory:' or a filename containing 'test'"
        )
    name = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    if name.endswith("_test") or name.endswith("_ci"):
        return
    raise RuntimeError(
        f"refusing to reset database {name!r}: expected a database name ending in _test or _ci"
    )


@unittest.skipUnless(HAVE("sqlalchemy"), "sqlalchemy not installed")
class TestSqlRepositoryContract(RepositoryContract, unittest.TestCase):
    def make_repo(self):
        assert_safe_reset_target(
            DB_URL,
            require_isolated_host=os.environ.get(
                "ROOTLENS_TEST_REQUIRE_ISOLATED_HOST"
            ) == "1",
        )
        from rootlens.integrations import sqlalchemy_models as m
        from rootlens.integrations.sqlalchemy_repository import SqlAlchemyRepository, make_session_factory
        sf = make_session_factory(DB_URL, create_schema=False)
        engine = sf.kw["bind"]
        m.Base.metadata.drop_all(engine)
        m.Base.metadata.create_all(engine)
        return SqlAlchemyRepository(sf)


@unittest.skipUnless(HAVE("sqlalchemy"), "sqlalchemy not installed")
class TestSqlAuditSinkContract(AuditSinkContract, unittest.TestCase):
    def make_sink(self):
        assert_safe_reset_target(
            DB_URL,
            require_isolated_host=os.environ.get(
                "ROOTLENS_TEST_REQUIRE_ISOLATED_HOST"
            ) == "1",
        )
        from rootlens.integrations import sqlalchemy_models as m
        from rootlens.integrations.sqlalchemy_repository import SqlAuditSink, make_session_factory
        sf = make_session_factory(DB_URL)
        m.Base.metadata.drop_all(sf.kw["bind"]); m.Base.metadata.create_all(sf.kw["bind"])
        return SqlAuditSink(sf)


@unittest.skipUnless(HAVE("redis") and REDIS_URL, "redis package or ROOTLENS_TEST_REDIS_URL missing")
class TestRedisKvContract(KeyValueContract, unittest.TestCase):
    def make_kv(self):
        from rootlens.integrations.redis_adapters import RedisKeyValueStore
        kv = RedisKeyValueStore.from_url(REDIS_URL, prefix=f"test:{time.time_ns()}:")
        return kv, time.sleep


@unittest.skipUnless(HAVE("fastapi") and HAVE("httpx") and HAVE("pydantic"), "fastapi/httpx/pydantic not installed")
class TestApi(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from rootlens.core import RootLensCore
        from rootlens.enums import Role
        from rootlens.integrations.fastapi_app import create_app
        from rootlens.security.auth import JwtCodec, UserDirectory
        self.core = RootLensCore.build_simulated()
        users = UserDirectory()
        for name, role in (("op", Role.OPERATOR), ("viewer", Role.VIEWER)):
            users.add(name, "password-123", role)
        self.client = TestClient(create_app(self.core, JwtCodec("k" * 40, self.core.rt.wall_clock), users))

    def token(self, user):
        r = self.client.post("/api/v1/auth/login", json={"username": user, "password": "password-123"})
        self.assertEqual(r.status_code, 200)
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    def test_health_auth_and_validation(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/incidents").status_code, 401)
        self.assertEqual(self.client.post("/api/v1/auth/login", json={"username": "op", "password": "bad-password"}).status_code, 401)
        bad = self.client.post("/api/v1/events", json={"source": "X!", "event_type": "nope", "severity": "high",
                                                       "timestamp": "2026-01-15T10:00:00+00:00"}, headers=self.token("op"))
        self.assertEqual(bad.status_code, 422)

    def test_event_to_approval_to_recovery_over_http(self):
        run = self.core.engine.trigger("bad_deployment")
        h = self.token("op")
        for ts, ev in sorted(run.events, key=lambda x: x[0]):
            self.core.rt.clock.sleep(max(0, (ts - self.core.rt.now()).total_seconds()))
            r = self.client.post("/api/v1/events", headers=h, json={"source": ev.source, "event_type": ev.event_type, "severity": ev.severity,
                                                                    "timestamp": ts.isoformat(), "metadata": ev.metadata})
            self.assertEqual(r.status_code, 202)
        self.core.process_pending()
        inc_id = self.client.get("/api/v1/incidents", headers=h).json()[0]["id"]
        pending = self.core.approvals.pending(inc_id)[0]
        self.assertEqual(self.client.post(f"/api/v1/incidents/{inc_id}/approve", headers=self.token("viewer"),
                                          json={"approval_id": pending.id, "approve": True}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/v1/incidents/{inc_id}/approve", headers=h,
                                          json={"approval_id": pending.id, "approve": True}).status_code, 200)
        self.core.processor.resume_waiting()
        self.assertEqual(self.client.get(f"/api/v1/incidents/{inc_id}", headers=h).json()["incident"]["state"], "RECOVERED")
        self.assertIn("## Root cause", self.client.get(f"/api/v1/incidents/{inc_id}/report?format=md", headers=h).text)


if __name__ == "__main__":
    unittest.main()
