# Stage 5 — CI Validation

> **P0 addendum (2026-12-24, branch `feature/rootlens-v2-foundation`):** C1 is fixed in
> `.github/workflows/ci.yml`: the `integration` job now starts the isolated disposable
> Compose stack (`rootlens-stage2-it`, loopback ports 55432/56379/18000) and runs the
> complete `tests/integration` suite plus the optional integration adapters, with cleanup
> in an `if: always()` step. C5 is partly addressed by `requirements.lock` constraints and
> upper bounds in `pyproject.toml`; action SHA pinning and hash-locked dependencies remain
> open. C2 (masked ruff/security scans) and C4 (docker build only) remain open for P1.
> The previous `main` branch workflow ran successfully on GitHub (run 46589602773); the
> updated P0 workflow passed on GitHub as run 51734300286 (lint, unit, integration, security and docker all green). Everything below is the historical
> Stage 5 record and its local measurements.

**Status:** audited, two defects reproduced and fixed, remaining jobs documented as unverified.
**Evidence class:** commands executed locally on this machine with the project's `.venv`; at the
Stage 5 audit no GitHub Actions run existed for that revision. A later `main`-branch run succeeded
(46589602773), and the updated P0 workflow passed as run 51734300286.

## 1. What the workflow declares

`.github/workflows/ci.yml` defines five jobs: `lint`, `unit`, `integration`, `security`, `docker`.
It runs on Ubuntu with Python 3.12, `permissions: contents: read`.

## 2. Reproduced defect 1 — the `unit` job could never pass

The job ran:

```
PYTHONPATH=src python -m unittest discover -s tests -t . -v
```

`unittest discover -s tests` imports every `test_*.py` under `tests/`, including
`tests/integration/`. Those modules call `require_env("ROOTLENS_TEST_REDIS_URL")` at import time and
raise, because CI supplies no `ROOTLENS_TEST_*` variables to that job.

Reproduced locally, same command, same interpreter:

```
Ran 300 tests in 16.698s
FAILED (errors=1, skipped=4)
RuntimeError: integration profile requires ROOTLENS_TEST_REDIS_URL; run scripts/run_integration_tests.cmd
```

So the unit job was red for a reason unrelated to any unit test.

## 3. Reproduced defect 2 — the coverage gate inherited the failure

`python scripts/coverage_report.py --min 85` discovered all of `tests/` the same way:

```
Tests run: 300, failures: 1
TOTAL line coverage (excluding integrations/): 91.9% (4967/5405)
exit code 1
```

Coverage was comfortably above the 85% gate; the step failed only because the integration module
raised during discovery. The gate was therefore unusable as written.

## 4. Fixes applied (both verified by re-running the exact CI commands)

1. `.github/workflows/ci.yml` — the `unit` job now installs the project's optional dependencies
   (`pip install -e ".[api,db,queue,otel,dev]"`) and runs `python -m pytest -q`, which honours
   `[tool.pytest.ini_options].testpaths` and excludes `tests/integration` by configuration rather
   than by accident.
2. `scripts/coverage_report.py` — discovers the same five service-free suites
   (`unit`, `agent`, `simulation`, `contract`, `adapters`) instead of all of `tests/`, with a comment
   explaining why `tests/integration` is excluded.

Verified after the change:

| Command | Before | After |
|---|---|---|
| `PYTHONPATH=src python -m unittest discover -s tests -t .` | 300 run, 1 error, rc 1 | not used by CI any more |
| `PYTHONPATH=src python -m pytest -q` | — | **295 passed, 4 skipped, 18 subtests, rc 0** |
| `python scripts/coverage_report.py --min 85` | 300 run, 1 failure, rc 1 | **299 run, 0 failures, 91.9%, rc 0** |

The 4 skips are the optional-integration tests that need PostgreSQL/Redis drivers and URLs; they are
exercised by the integration profile instead.

## 5. Remaining findings (not fixed)

### C1 — The `integration` job does not run the integration suite (high)
It runs only `tests.adapters.test_optional_integrations` and `tests.contract.test_memory_adapters`
with `ROOTLENS_TEST_DATABASE_URL=…localhost:5432/rootlens_test` and Redis on 6379. The project's real
integration profile is pytest-based (`tests/integration/conftest.py`) and hard-requires the
disposable stack's identity: PostgreSQL `127.0.0.1:55432` with databases
`rootlens_stage2_contract_test` / `rootlens_stage2_app_test`, Redis `127.0.0.1:56379` with password
`stage2-test-only-redis` on databases 15/0, API `http://127.0.0.1:18000`, plus
`ROOTLENS_TEST_ADMIN_PASSWORD`. None of that is provided by the job, and the job never invokes
pytest. Consequence: **no CI job exercises the full stack** (API auth flow, SQLAlchemy repository
against PostgreSQL as used by the app, Redis Streams consumer groups, outbox dispatch, worker
takeover). Locally this suite runs through `scripts/run_integration_tests.cmd`.
*Smallest honest fix:* run `scripts/run_integration_tests.cmd`'s Compose stack in the job, or
generalise `conftest.py` to accept the CI service host/ports and pass the required variables.

### C2 — Lint and type checks are masked (high, pre-existing)
```yaml
ruff check src tests scripts && mypy src/rootlens --ignore-missing-imports || true
```
Measured on this checkout: **ruff 127 findings**, **mypy 47 errors in 10 files**. (Stage 5's own
scripts were written ruff-clean; seven findings they initially had were fixed, so 127 is pre-existing
debt in `src/`, `tests/` and older scripts.) Because of
`|| true`, the `lint` job is green regardless. The inline comment already promises to tighten this.
`python scripts/lint.py` (the project's own cycle/layering check) does pass: `110 files, 66 modules: OK`.

### C3 — Security scans are masked and partially unavailable (medium)
`bandit -r src -ll && pip-audit . || true` is also masked, and neither tool is installed in this
environment (`No module named bandit`, `No module named pip_audit`; `gitleaks` not installed), so the
`security` job could not be reproduced locally at all. `gitleaks/gitleaks-action@v2` is a moving tag.
*Fix:* remove `|| true` for `bandit` (triage current findings first), pin `gitleaks` by commit, and
record `pip-audit` output as a job artifact instead of discarding it.

### C4 — The `docker` job builds but never runs the image (low)
`docker build -f infra/docker/Dockerfile -t rootlens:ci .` proves the image builds (the same
Dockerfile built the Stage 5 load image on this machine) but nothing starts it, so a broken
`CMD`, missing migration files or a bad `HEALTHCHECK` would reach `main` undetected.
*Fix:* `docker run -d` the image against ephemeral services and wait for `/readyz`.

### C5 — No dependency or action pinning (low)
`pip install ruff mypy`, `pip install bandit pip-audit`, `pip install -e ".[api,db,queue,dev]"` and
all `uses:` references use floating tags. Builds are not reproducible and a compromised release of a
tool runs with the default token.
*Fix:* pin action SHAs and install from a hash-locked requirements file.

## 6. Verified / not verified

| Item | State |
|---|---|
| `pytest` unit command passes after the fix | **verified** (295 passed, 4 skipped) |
| Coverage gate exits 0 after the fix | **verified** (91.9%, 299 tests) |
| Coverage gate fails below `--min` | verified by construction only (not exercised this stage) |
| `.github/workflows/ci.yml` syntax accepted by GitHub | **verified** (run 51734300286) |
| `integration` job behaviour | **verified** in run 51734300286 (60 passed in 93.03 s) |
| `security` job behaviour | **verified** in run 51734300286: gitleaks scanned the PR range (4 commits) with no leaks after `fetch-depth: 0`; bandit/pip-audit remain masked with `|| true` |
| `docker` job build on a GitHub runner | **verified** in run 51734300286 |
| A full green CI run | **exists** — run 51734300286 on PR #1 (lint, unit, integration, security, docker) |
