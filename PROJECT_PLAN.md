# RootLens — Project plan

**Phase 0 — audit (done):** repository was empty; sandbox has Python 3.12 stdlib only (no pytest/ruff/mypy/FastAPI/SQLAlchemy/Redis/Docker, no network).
**Decision:** build the dependency-light core with ports/adapters, test it fully, then write the infrastructure layer behind the same ports and label it unverified.

| Phase | Scope | State |
|---|---|---|
| 1 Foundation | config, clocks, errors, models, ports, in-memory adapters, audit, observability | ✅ tested |
| 2 Incident engine | ingestion, idempotency, correlation, graph, state machine, timeline | ✅ tested |
| 3 Simulation | environment, faults, 9 scenarios with ground truth | ✅ tested |
| 4 Tools | registry, 21 tools, risk policy, approvals, audit | ✅ tested |
| 5 Agent | LLM port, schemas, prompts, mock/faulty providers, signals, RCA | ✅ tested |
| 6 Remediation | playbooks, policy, approvals, verification loop | ✅ tested |
| 7 Evaluation | harness, robustness suite, reports | ✅ tested |
| 8 Observability | metrics, JSON logs, tracing port | ✅ core tested · OTel adapter ⚠ unverified |
| 9 Dashboard | — | ❌ not built |
| 10–12 Docker / K8s / CI | files written | ⚠ unverified |
| 13 Security hardening | review pass done on the core (see PROJECT_STATUS "Review findings") | ✅ core · ⚠ API layer |
| 14 Final audit | done once on the core; must be repeated after the integration layer is exercised | 🔶 partial |
