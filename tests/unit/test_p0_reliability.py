"""P0 regressions: reproducible dependency lock and CI integration-suite gate."""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]


class DependencyLockTests(unittest.TestCase):
    def test_lock_pins_every_direct_dependency_and_satisfies_pyproject(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        pin_re = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)$")
        pins: dict[str, str] = {}
        for raw in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            match = pin_re.match(line)
            self.assertIsNotNone(match, f"lock line is not an exact pin: {line!r}")
            assert match is not None
            name, version = match.group(1).lower().replace("_", "-"), match.group(2)
            self.assertNotIn(name, pins, f"duplicate pin in lock: {name}")
            pins[name] = version

        extras = pyproject["project"]["optional-dependencies"]
        for extra, requirements in extras.items():
            for raw in requirements:
                req = Requirement(raw)
                name = req.name.lower().replace("_", "-")
                with self.subTest(extra=extra, requirement=raw):
                    self.assertIn(name, pins, f"{raw} is missing from requirements.lock")
                    self.assertTrue(req.specifier.contains(pins[name], prereleases=True),
                                    f"locked {name}=={pins[name]} does not satisfy {raw}")


class CiIntegrationGateTests(unittest.TestCase):
    def test_integration_job_runs_complete_suite_on_isolated_compose_stack(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        integration = workflow.split("  integration:\n", 1)[1].split("\n  security:\n", 1)[0]
        self.assertIn("docker-compose.integration.yml", integration)
        self.assertIn("--project-name rootlens-stage2-it", integration)
        self.assertIn("up -d --build --wait postgres-test redis-test api-test worker-test", integration)
        self.assertIn("python -m pytest tests/integration tests/adapters/test_optional_integrations.py",
                      integration)
        self.assertIn("if: always()", integration)
        self.assertIn("down --remove-orphans", integration)
        self.assertIn("127.0.0.1:55432", integration)
        self.assertIn("127.0.0.1:56379", integration)
        self.assertIn("ROOTLENS_TEST_REQUIRE_ISOLATED_HOST", integration)
        self.assertNotIn("|| true", integration)

    def test_development_installs_use_the_lock_as_constraints(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('pip install -c requirements.lock -e ".[api,db,queue,otel,agent,dev]"', workflow)


if __name__ == "__main__":
    unittest.main()
