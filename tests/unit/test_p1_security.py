"""P1.1 regressions: wall-clock security deadlines, strong production secrets, atomic approval audit."""

from __future__ import annotations

import threading
import unittest
from datetime import timedelta
from pathlib import Path

from rootlens.adapters.memory import InMemoryAuditSink, InMemoryKeyValueStore, InMemoryRepository
from rootlens.approvals import ApprovalService
from rootlens.audit import AuditLogger, verify_chain
from rootlens.config import Settings, validate_database_url
from rootlens.enums import ApprovalStatus, RiskLevel, Role, RootCause
from rootlens.errors import ApprovalError
from rootlens.models import (
    Approval,
    Principal,
    RemediationAction,
    RemediationPlan,
    action_fingerprint,
)
from rootlens.runtime import Runtime, SequentialIds, SimClock
from rootlens.security.auth import JwtCodec
from rootlens.security.ratelimit import RateLimiter, RateLimitExceeded

ROOT = Path(__file__).resolve().parents[2]
STRONG_JWT = "G7vN2qL9xR4tY8mK3pW6cF1sH5jB0dZ2aE9uQ7iO4rT8"
STRONG_REDIS = "R8mT2vQ7xL4nP9cK3wF6hJ1sB5dY0uZ2"
STRONG_DB = "P4xV9nK2mQ7tR3wL8cF1hJ6sB0dY5uZ9"
OPERATOR = Principal("alice", Role.OPERATOR)


def production_env(**overrides: str) -> dict[str, str]:
    env = {
        "ROOTLENS_ENVIRONMENT": "production",
        "ROOTLENS_JWT_SECRET": STRONG_JWT,
        "ROOTLENS_DATABASE_URL": f"postgresql+psycopg://rootlens:{STRONG_DB}@postgres:5432/rootlens",
        "ROOTLENS_REDIS_URL": f"rediss://:{STRONG_REDIS}@redis:6379/0",
    }
    env.update(overrides)
    return env


def approval_env(ttl_s: float = 100.0):
    sim, wall = SimClock(), SimClock()
    rt = Runtime(sim, SequentialIds(), wall_clock=wall)
    repo, sink = InMemoryRepository(), InMemoryAuditSink()
    audit = AuditLogger(sink, rt)
    return sim, wall, rt, repo, sink, audit, ApprovalService(repo, rt, audit, ttl_s=ttl_s)


def make_action(suffix: str = "1") -> RemediationAction:
    args = {"service": "payment-api"}
    fingerprint = action_fingerprint("inc-x", "simulate_rollback", args)
    return RemediationAction(f"act-{suffix}", "simulate_rollback", args, RiskLevel.HIGH_RISK, "r", "e",
                             fingerprint)


def make_plan(svc: ApprovalService, suffix: str = "1") -> RemediationPlan:
    return RemediationPlan(f"plan-{suffix}", "inc-x", 1, RootCause.BAD_DEPLOYMENT,
                           svc._rt.wall_now(), [make_action(suffix)])


class ProductionSecretTests(unittest.TestCase):
    def test_strong_production_configuration_is_accepted(self) -> None:
        settings = Settings.from_env(production_env())
        self.assertEqual(settings.environment, "production")
        self.assertEqual(settings.sim_speed, 1.0)

    def test_weak_and_placeholder_jwt_secrets_are_rejected(self) -> None:
        bad = [
            "",
            "short",
            "x" * 40,
            "CHANGE_ME_TO_A_RANDOM_STRING_OF_AT_LEAST_32_CHARS",
            "changeme-changeme-changeme-changeme",
            "your-secret-value-1234567890abcdefgh",
            f"{STRONG_JWT[:40]} space",
        ]
        for secret in bad:
            with self.subTest(secret=secret), self.assertRaises(ValueError):
                Settings.from_env(production_env(ROOTLENS_JWT_SECRET=secret))

    def test_placeholder_and_weak_redis_passwords_are_rejected(self) -> None:
        bad = [
            "redis://:CHANGE_ME@redis:6379/0",
            "rediss://:short@redis:6379/0",
            "rediss://:aaaaaaaaaaaaaaaa@redis:6379/0",
            "rediss://:changeme123456789012345@redis:6379/0",
        ]
        for url in bad:
            with self.subTest(url=url), self.assertRaises(ValueError):
                Settings.from_env(production_env(ROOTLENS_REDIS_URL=url))

    def test_placeholder_admin_and_llm_secrets_are_rejected(self) -> None:
        for name, value in (
            ("ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD", "CHANGE_ME"),
            ("ROOTLENS_BOOTSTRAP_ADMIN_PASSWORD", "admin123"),
            ("ROOTLENS_LLM_API_KEY", "CHANGE_ME"),
            ("ROOTLENS_LLM_API_KEY", "short-key"),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                Settings.from_env(production_env(**{name: value}))

    def test_database_url_must_have_a_strong_password_in_production(self) -> None:
        for url in (
            "postgresql+psycopg://rootlens@postgres:5432/rootlens",
            "postgresql+psycopg://rootlens:CHANGE_ME@postgres:5432/rootlens",
            "postgresql+psycopg://rootlens:short@postgres:5432/rootlens",
            "",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_database_url(url, environment="production")

    def test_simulation_speed_is_rejected_in_production(self) -> None:
        for speed in ("20", "0.5", "0", "-1", "fast"):
            with self.subTest(speed=speed), self.assertRaises(ValueError):
                Settings.from_env(production_env(ROOTLENS_SIM_SPEED=speed))
        from rootlens.integrations.bootstrap import build_clock

        with self.assertRaises(ValueError):
            build_clock({"ROOTLENS_ENVIRONMENT": "production", "ROOTLENS_SIM_SPEED": "20"})

    def test_non_production_keeps_test_and_development_secrets(self) -> None:
        Settings.from_env({"ROOTLENS_ENVIRONMENT": "development", "ROOTLENS_SIM_SPEED": "20",
                           "ROOTLENS_JWT_SECRET": "short"})
        Settings.from_env({"ROOTLENS_ENVIRONMENT": "test", "ROOTLENS_JWT_SECRET": "test-only-key",
                           "ROOTLENS_REDIS_URL": "redis://:stage2-test-only-redis@redis:6379/0"})

    def test_production_kubernetes_manifest_has_no_sim_speed_or_committed_credentials(self) -> None:
        text = (ROOT / "infra" / "kubernetes" / "rootlens.yaml").read_text(encoding="utf-8")
        self.assertNotIn("ROOTLENS_SIM_SPEED", text)
        self.assertNotIn("ROOTLENS_CLOCK_EPOCH", text)
        self.assertNotIn("CHANGE_ME", text)
        self.assertNotIn("kind: Secret\n", text)
        self.assertNotIn("stringData", text)
        self.assertIn("kind: ExternalSecret", text)
        self.assertIn("secretStoreRef", text)


class ClockSeparationTests(unittest.TestCase):
    def test_simulation_time_does_not_expire_approvals(self) -> None:
        sim, _wall, _rt, repo, sink, _audit, svc = approval_env(ttl_s=100)
        approval = svc.request(make_plan(svc), make_action())
        sim.advance(10_000)
        decided = svc.decide(approval.id, OPERATOR, True, "ok")
        self.assertEqual(decided.status, ApprovalStatus.APPROVED)
        self.assertIsNone(svc.validate_for_execution(decided, approval.fingerprint))
        self.assertEqual(repo.get_approval(approval.id).status, ApprovalStatus.APPROVED)
        self.assertTrue(verify_chain(sink.all()))

    def test_approval_expiration_boundary_uses_wall_clock(self) -> None:
        _sim, wall, _rt, repo, _sink, _audit, svc = approval_env(ttl_s=100)
        approval = svc.request(make_plan(svc), make_action())
        wall.advance(99)
        self.assertEqual(svc.expire_stale("inc-x"), [])
        self.assertEqual(repo.get_approval(approval.id).status, ApprovalStatus.PENDING)
        svc.decide(approval.id, OPERATOR, True, "just in time")
        self.assertEqual(repo.get_approval(approval.id).status, ApprovalStatus.APPROVED)

        _sim, wall, _rt, repo, _sink, _audit, svc = approval_env(ttl_s=100)
        expiring = svc.request(make_plan(svc), make_action())
        wall.advance(100)                                  # now == expires_at means expired
        with self.assertRaises(ApprovalError):
            svc.decide(expiring.id, OPERATOR, True)
        self.assertEqual(repo.get_approval(expiring.id).status, ApprovalStatus.EXPIRED)

        _sim, wall, _rt, repo, _sink, _audit, svc = approval_env(ttl_s=100)
        stale = svc.request(make_plan(svc), make_action())
        wall.advance(99)
        self.assertEqual(svc.expire_stale("inc-x"), [])
        wall.advance(1)
        self.assertEqual([a.id for a in svc.expire_stale("inc-x")], [stale.id])

    def test_validate_for_execution_expires_at_the_exact_boundary(self) -> None:
        _sim, wall, _rt, _repo, _sink, _audit, svc = approval_env(ttl_s=100)
        approval = svc.request(make_plan(svc), make_action())
        svc.decide(approval.id, OPERATOR, True, "ok")
        stored = svc._repo.get_approval(approval.id)
        wall.advance(99)
        self.assertIsNone(svc.validate_for_execution(stored, stored.fingerprint))
        wall.advance(1)
        self.assertEqual(svc.validate_for_execution(stored, stored.fingerprint), "approval expired")

    def test_jwt_expiration_boundary_uses_wall_clock(self) -> None:
        wall = SimClock()
        codec = JwtCodec(STRONG_JWT, wall, ttl_s=60)
        token = codec.encode("alice", Role.OPERATOR)
        wall.advance(59)
        self.assertEqual(codec.decode(token).id, "alice")
        wall.advance(1)                                    # exp == now means expired
        from rootlens.errors import AuthenticationError

        with self.assertRaises(AuthenticationError):
            codec.decode(token)

    def test_rate_limit_window_boundary_uses_wall_clock(self) -> None:
        wall = SimClock()
        rl = RateLimiter(InMemoryKeyValueStore(wall), wall, limit=2, window_s=60)
        rl.check("ip1")
        rl.check("ip1")
        with self.assertRaises(RateLimitExceeded):
            rl.check("ip1")
        wall.advance(59)
        with self.assertRaises(RateLimitExceeded):
            rl.check("ip1")
        wall.advance(1)                                    # exact next window boundary
        self.assertEqual(rl.check("ip1"), 1)


class AtomicApprovalAuditTests(unittest.TestCase):
    class FailingSink(InMemoryAuditSink):
        def __init__(self, fail_action: str) -> None:
            super().__init__()
            self.fail_action = fail_action
            self.failing = True

        def append(self, record: dict) -> None:
            super().append(record)
            if self.failing and record.get("action") == self.fail_action:
                raise RuntimeError("simulated audit write failure")

    def _env_with_failing_sink(self, fail_action: str):
        sim, wall = SimClock(), SimClock()
        rt = Runtime(sim, SequentialIds(), wall_clock=wall)
        repo = InMemoryRepository()
        sink = self.FailingSink(fail_action)
        audit = AuditLogger(sink, rt)
        return sim, wall, rt, repo, sink, audit, ApprovalService(repo, rt, audit, ttl_s=100)

    def test_failed_decision_audit_rolls_back_the_status_transition(self) -> None:
        _sim, _wall, _rt, repo, sink, audit, svc = self._env_with_failing_sink("approval_decision")
        approval = svc.request(make_plan(svc), make_action())
        self.assertEqual(len(sink.all()), 1)               # approval_requested committed

        with self.assertRaises(RuntimeError):
            svc.decide(approval.id, OPERATOR, True, "ok")
        stored = repo.get_approval(approval.id)
        self.assertEqual((stored.status, stored.decided_by), (ApprovalStatus.PENDING, None))
        self.assertEqual(audit.records("inc-x", "approval_decision"), [])
        self.assertTrue(audit.verify_chain())

        sink.failing = False
        svc.decide(approval.id, OPERATOR, True, "ok")
        stored = repo.get_approval(approval.id)
        self.assertEqual(stored.status, ApprovalStatus.APPROVED)
        decisions = audit.records("inc-x", "approval_decision")
        self.assertEqual([(r["outcome"], r["actor"]) for r in decisions], [("approved", "alice")])
        self.assertTrue(audit.verify_chain())

    def test_failed_expiry_audit_rolls_back_expire_stale_and_expire_pending(self) -> None:
        _sim, wall, _rt, repo, sink, audit, svc = self._env_with_failing_sink("approval_expired")
        approval = svc.request(make_plan(svc), make_action())
        wall.advance(101)
        with self.assertRaises(RuntimeError):
            svc.expire_stale("inc-x")
        self.assertEqual(repo.get_approval(approval.id).status, ApprovalStatus.PENDING)
        self.assertEqual(audit.records("inc-x", "approval_expired"), [])
        with self.assertRaises(RuntimeError):
            svc.expire_pending("inc-x")
        self.assertEqual(repo.get_approval(approval.id).status, ApprovalStatus.PENDING)
        self.assertTrue(audit.verify_chain())

        sink.failing = False
        self.assertEqual(svc.expire_pending("inc-x"), 1)
        self.assertEqual(repo.get_approval(approval.id).status, ApprovalStatus.EXPIRED)
        self.assertEqual(len(audit.records("inc-x", "approval_expired")), 1)
        self.assertTrue(audit.verify_chain())

    def test_memory_transaction_rolls_back_repository_and_audit_writes(self) -> None:
        sim, wall = SimClock(), SimClock()
        rt = Runtime(sim, SequentialIds(), wall_clock=wall)
        repo, sink = InMemoryRepository(), InMemoryAuditSink()
        audit = AuditLogger(sink, rt)
        now = wall.now()
        approval = Approval("ap-tx", "inc-tx", "plan-tx", "act-tx", "fp-tx", "simulate_rollback",
                            {"service": "payment-api"}, RiskLevel.HIGH_RISK, now, now + timedelta(minutes=5))
        with self.assertRaises(RuntimeError), repo.transaction():
            repo.save_approval(approval)
            audit.record(actor="alice", action="approval_decision", outcome="approved")
            raise RuntimeError("rollback")
        self.assertEqual(repo.approvals("inc-tx"), [])
        self.assertEqual(sink.all(), [])
        self.assertTrue(audit.verify_chain())
        with repo.transaction():
            repo.save_approval(approval)
            audit.record(actor="alice", action="approval_decision", outcome="approved")
        self.assertEqual(len(repo.approvals("inc-tx")), 1)
        self.assertEqual(len(sink.all()), 1)
        self.assertTrue(audit.verify_chain())

    def test_concurrent_decisions_commit_one_winner_and_one_audit_record(self) -> None:
        _sim, _wall, rt, repo, sink, audit, svc = approval_env(ttl_s=100)
        approval = svc.request(make_plan(svc), make_action())
        services = [ApprovalService(repo, rt, audit, ttl_s=100) for _ in range(2)]
        barrier = threading.Barrier(2)
        original_get = repo.get_approval

        def synchronized_get(approval_id: str) -> Approval:
            result = original_get(approval_id)
            if approval_id == approval.id and result.status == ApprovalStatus.PENDING:
                try:
                    barrier.wait(timeout=5)
                except threading.BrokenBarrierError:
                    pass
            return result

        repo.get_approval = synchronized_get  # type: ignore[method-assign]
        winners, errors = [], []
        principals = [OPERATOR, Principal("bob", Role.OPERATOR)]

        def worker(index: int) -> None:
            try:
                winners.append((index, services[index].decide(
                    approval.id, principals[index], index == 0,
                    "approved" if index == 0 else "rejected")))
            except ApprovalError as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        [t.start() for t in threads]
        [t.join(timeout=10) for t in threads]

        self.assertEqual(len(winners), 1)
        self.assertEqual(len(errors), 1)
        winner_index, _returned = winners[0]
        stored = repo.get_approval(approval.id)
        self.assertEqual(stored.status,
                         ApprovalStatus.APPROVED if winner_index == 0 else ApprovalStatus.REJECTED)
        decisions = audit.records("inc-x", "approval_decision")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["actor"], principals[winner_index].id)
        self.assertTrue(verify_chain(sink.all()))


if __name__ == "__main__":
    unittest.main()
