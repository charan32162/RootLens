# RootLens — How the AI agent works

## Pipeline (one `IncidentWorkflow.advance` per state)
1. **Triage** (`TRIAGING`): LLM task `triage` → `{severity, category, affected_services, impact, urgency, initial_hypotheses, confidence}`.
   Guards: severity can't be *lowered* below what monitoring reported; unknown services are discarded.
2. **Investigation plan** (`INVESTIGATING`): LLM task `plan_investigation` proposes `{tool, args}` steps. Guard: each tool must be registered
   **and READ_ONLY**; others are dropped, audited and taint the incident. Arguments are validated again by the registry.
3. **Evidence collection**: `EvidenceCollector` runs the plan through the registry (timeouts retried with backoff, ≤30 calls). Each result becomes
   `EvidenceItem E1…En` with an application-written one-line summary. Injection flags in any result taint the incident.
4. **Signals** (`signals.extract`): deterministic facts such as `recent_deployment{service,version,minutes_before_onset}`, `db_saturated`,
   `redis_unhealthy`, `memory_growth`, `queue_backlog`, `flag_enabled_recently`, `credential_changed`, `logs_<signature>`, `transient`.
   Signals carry the evidence ids that justify them.
5. **Hypotheses**: LLM task `generate_hypotheses` receives *signals + evidence index* as trusted state and sanitised log samples as untrusted data.
   Each hypothesis: `root_cause` (closed enum), `statement`, `confidence`, `supporting_evidence[]`, `contradicting_evidence[]`, `rationale`,
   `affected_components[]`. **Any citation of a non-existent evidence id invalidates the output** → rule-based fallback + degraded flag.
   An independent rule-based top-1 is compared with the LLM's; disagreement flags the run as degraded.
6. **Root-cause selection** (`rca.py`): top confidence ≥ 0.60 **and** lead over runner-up ≥ 0.15 **and** cited evidence. Otherwise re-investigate once
   with a wider plan (full metric sweep, dependency health), then escalate.
7. **Remediation planning**: playbook per root cause (`remediation.py`) → candidates in preference order → arguments validated → policy annotates
   `requires_approval` + reasons. Examples: bad deployment → rollback (HIGH); DB exhaustion → restart the top connection consumer (MEDIUM);
   queue backlog → scale workers (LOW) then clear queue (MEDIUM); flag-induced timeouts → disable flag (LOW); credential change → rotate (HIGH).
8. **Approval / execution**: see SECURITY.md. The registry re-evaluates policy at execution and consumes the approval.
9. **Verification**: wait 60 s (virtual), then 3 consecutive checks 30 s apart: each target service must be healthy *and* within tolerance of its baseline.
   Pass ⇒ `RECOVERED`. Fail ⇒ next playbook option ⇒ re-investigate excluding the failed cause ⇒ escalate.

## Hypothesis scoring (rule-based reasoner)
Additive weights per signal, e.g. `bad_deployment = 0.50 (deployment ≤15 min before onset) + 0.15 (error/latency anomaly) + 0.10 (unhandled-exception
logs) + 0.05 (log mentions that version) + 0.10 (DB saturated: leak introduced by the release) − 0.10 per competing recent flag/credential change`.
`db_connection_exhaustion` loses 0.25 if a recent deployment explains the symptoms better; `queue_backlog` loses 0.40 if Redis is down;
**every hypothesis except `false_alarm` is multiplied by 0.2 when the anomaly has already resolved** (`transient`). Weights are hand-set, not learned.

## Mock vs real LLM
`MockLLMProvider` = the rule-based reasoner behind the provider interface. It reads only `trusted_state`, so it cannot be "fooled" by untrusted text;
`FaultyLLMProvider` wraps it to inject failures (timeout, error, malformed, bad schema, hallucinated evidence, wrong root cause, hijacked).
To use a real model: `ROOTLENS_LLM_PROVIDER=openai` (unverified adapter) — the prompts, schemas, validators and fallbacks are identical.
Expect real models to need prompt tuning; the evaluation harness (`evaluate(provider_factory)`) is the tool for that.

## Cost control
Token estimate per request with a budget (default 6 000): trusted state is bounded by construction; untrusted blocks are truncated lowest-priority-first;
log lines are deduplicated and grouped (digits normalised) before they ever reach a prompt; only the top-5 message groups per service are shown;
identical requests are served from a KV cache (TTL 300 s); the model name is configurable; every call records latency and token counts
(`llm_request_duration_seconds`, `llm_token_usage_total`). A simple incident costs 3 LLM calls (triage, investigation plan, hypotheses); a second investigation round adds 2.

## Observability emitted
Metrics (Prometheus text): `incident_processing_duration_seconds`, `agent_run_duration_seconds`, `tool_call_duration_seconds`,
`llm_request_duration_seconds`, `llm_token_usage_total`, `incident_recovery_rate`, `remediation_actions_total`, `verification_total`,
`llm_fallbacks_total`, `incident_duplicate_processing_prevented_total`, `incidents_dead_lettered_total`. Structured JSON logs carry
`incident_id`, `agent_run_id`, `tool_call_id` (and `request_id` in the API layer). Spans `agent.run`, `tool.<name>`, `llm.<task>` via the `Tracer` port.
