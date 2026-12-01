# Contributing to RootLens

* Python ≥ 3.12. The core has **no runtime dependencies**; keep it that way (add integrations under `integrations/`, guarded behind extras).
* Before committing: `python scripts/lint.py && PYTHONPATH=src python -m unittest discover -s tests -t . && python scripts/coverage_report.py --min 85`
  (install `ruff`, `mypy`, `pytest` and the pre-commit hooks where you have network: `pre-commit install`).
* Rules: domain code never imports `adapters`/`simulation`/`integrations`; every state-changing path goes through `ToolRegistry`; every state change
  through `IncidentStateMachine.transition`; no secrets in code; no placeholder/`TODO` markers (the linter fails on them).
* New tool ⇒ spec (typed args, risk, timeout) + typed result + policy test + audit assertion. New root cause ⇒ signal, scoring rule, playbook, scenario with ground truth, evaluation row.
* New adapter ⇒ subclass the matching class in `tests/contract/contracts.py` and make it pass.
* Bug fixes need a regression test that fails first.
