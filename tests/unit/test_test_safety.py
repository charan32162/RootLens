"""Safety tests for the destructive database reset used by adapter contract tests."""

from __future__ import annotations

import unittest

from tests.adapters.test_optional_integrations import assert_safe_reset_target


class ResetTargetSafety(unittest.TestCase):
    def test_disposable_targets_are_allowed(self):
        for url in ("sqlite+pysqlite:///:memory:",
                    "sqlite:///rootlens_test.db",
                    "postgresql+psycopg://user:pass@localhost:5432/rootlens_test",
                    "postgresql+psycopg://user:pass@localhost:5432/rootlens_ci"):
            assert_safe_reset_target(url)          # must not raise

    def test_lookalike_development_database_is_rejected(self):
        with self.assertRaises(RuntimeError) as caught:
            assert_safe_reset_target("postgresql+psycopg://user:pass@localhost:5432/rootlens")
        self.assertIn("rootlens", str(caught.exception))
        self.assertIn("_test or _ci", str(caught.exception))

    def test_rejection_never_echoes_credentials(self):
        with self.assertRaises(RuntimeError) as caught:
            assert_safe_reset_target("postgresql+psycopg://user:supersecret@localhost:5432/production")
        self.assertNotIn("supersecret", str(caught.exception))

    def test_non_test_sqlite_file_is_rejected(self):
        with self.assertRaises(RuntimeError):
            assert_safe_reset_target("sqlite:///rootlens.db")

    def test_integration_reset_requires_the_exact_isolated_host(self):
        assert_safe_reset_target(
            "postgresql+psycopg://user:pass@127.0.0.1:55432/rootlens_test",
            require_isolated_host=True,
        )
        with self.assertRaises(RuntimeError) as caught:
            assert_safe_reset_target(
                "postgresql+psycopg://user:pass@localhost:5432/rootlens_test",
                require_isolated_host=True,
            )
        self.assertIn("127.0.0.1:55432", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
