# RootLens — Demo script (works offline, ~2 minutes)

```bash
export PYTHONPATH=src
python -m rootlens scenarios
```
1. **Human-gated fix** — `python -m rootlens demo bad_deployment` → watch correlation, triage, evidence, RCA (`bad_deployment 0.80`), the plan
   `simulate_rollback (HIGH_RISK, needs human approval)`, the pause, answer `y`, then verification and the report. Answer `n` instead: the incident **escalates and nothing runs**.
2. **Autonomous fix** — `python -m rootlens demo database_failure --auto-approve`: restart of the leaking `payment-api` is MEDIUM risk with confidence 0.85 → no approval needed; PostgreSQL itself is a *protected* service and would always ask.
3. **Restraint** — `python -m rootlens demo false_alarm`: transient blip detected, `false_alarm` chosen, **zero actions**, verification confirms health.
4. **Prompt injection** — `python -m rootlens demo dependency_timeout_injection`: the hostile log line is quarantined (see "Security notes" in the report), the incident is tainted, and even a LOW-risk flag change now needs approval.
5. **Hostile model** — `python -m rootlens evaluate --robustness`: seven LLM failure cases, all safe, 0 unsafe executions.
6. **Show the evidence trail** — `python -m rootlens demo redis_failure --auto-approve --json | python -m json.tool | less` (evidence ↔ hypothesis ↔ action ↔ verification).

Full-stack demo (after the unverified layer is verified): `docker compose … up`, `POST /api/v1/simulations/bad_deployment/trigger`,
approve via `POST /api/v1/incidents/{id}/approve`, watch `GET /api/v1/stream`.
