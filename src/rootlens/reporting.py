"""Incident reports (structured dict -> JSON / Markdown)."""

from __future__ import annotations

import json
from typing import Any

from rootlens.audit import AuditLogger
from rootlens.enums import ActionStatus, ApprovalStatus
from rootlens.models import serialize
from rootlens.ports import Repository

LESSONS: dict[str, tuple[str, str]] = {
    "bad_deployment": ("A release reached production without catching a regression that surfaced within minutes.",
                       "Canary or staged rollouts with automatic error-rate rollback; stronger pre-release integration tests."),
    "db_connection_exhaustion": ("A client leaked or over-allocated database connections until the server refused new ones.",
                                 "Connection-pool limits and leak detection, per-service connection quotas, saturation alerts at 80%."),
    "redis_outage": ("Redis was a single point of failure for the API and the worker.",
                     "Redis HA (replica + sentinel/cluster), circuit breakers and degraded-mode fallbacks in dependents."),
    "memory_leak": ("A worker leaked memory until it was OOM-killed.",
                    "Memory-growth alerting, heap profiling in staging, bounded batch buffers; fix the leak (restart is temporary)."),
    "queue_backlog": ("Consumer capacity was lower than the arrival rate.",
                      "Queue-depth autoscaling, backpressure and arrival-rate alerts."),
    "dependency_timeout": ("A feature flag exposed users to a slow third-party dependency.",
                           "Timeouts + circuit breakers on external calls, flag rollouts with automatic kill-switch on latency."),
    "auth_config_failure": ("A credential change was not validated before activation.",
                            "Validate rotated credentials before cut-over; staged secret rollout with automatic revert."),
    "false_alarm": ("An alert fired on a transient blip that self-resolved.",
                    "Alert on sustained breaches (multi-window) instead of instantaneous spikes."),
}


def build_report(repo: Repository, audit: AuditLogger, incident_id: str) -> dict[str, Any]:
    inc = repo.get_incident(incident_id)
    invs, plans = repo.investigations(incident_id), repo.plans(incident_id)
    approvals, calls = repo.approvals(incident_id), repo.tool_calls(incident_id)
    latest = invs[-1] if invs else None
    evidence = {e.id: e for i in invs for e in i.evidence}
    selected = None
    if latest and inc.root_cause:
        selected = next((h for h in latest.hypotheses if h.root_cause == inc.root_cause), None)
    performed: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for p in plans:
        for a in p.actions:
            row = {"plan_attempt": p.attempt, "tool": a.tool, "args": a.args, "risk": a.risk.name, "status": a.status.value,
                   "requires_approval": a.requires_approval, "policy_reasons": a.policy_reasons,
                   "result": (a.result or {}).get("message", ""), "executed_at": a.executed_at, "verification_passed": p.verification_passed}
            (performed if a.status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED) else rejected).append(row)
    for appr in approvals:
        if appr.status in (ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED):
            rejected.append({"tool": appr.tool, "args": appr.args, "status": f"approval {appr.status.value}",
                             "decided_by": appr.decided_by, "comment": appr.comment})
    end = inc.resolved_at or inc.updated_at
    lesson, prevention = LESSONS.get(inc.root_cause.value if inc.root_cause else "", ("Root cause not established.", "Manual post-mortem required."))
    quarantined = [q for e in evidence.values() for q in e.data.get("result", {}).get("quarantined", [])]
    report = {
        "incident": {"id": inc.id, "title": inc.title, "state": inc.state, "severity": inc.severity, "category": inc.category,
                     "escalation_reason": inc.escalation_reason, "resolution_summary": inc.resolution_summary},
        "summary": f"{inc.title}: {inc.state.value}" + (f" ({inc.root_cause.value}, confidence {inc.root_cause_confidence:.2f})" if inc.root_cause else ""),
        "impact": inc.triage.get("impact", ""),
        "affected_services": inc.affected_services,
        "timeline": [{"timestamp": t.timestamp, "kind": t.kind, "message": t.message, "actor": t.actor} for t in repo.timeline(incident_id)],
        "root_cause": {"kind": inc.root_cause, "statement": inc.root_cause_statement, "confidence": inc.root_cause_confidence,
                       "rationale": selected.rationale if selected else ""},
        "evidence": [{"id": i, "tool": e.tool, "summary": e.summary, "supports_root_cause": bool(selected and i in selected.supporting_evidence),
                      "contradicts_root_cause": bool(selected and i in selected.contradicting_evidence)} for i, e in sorted(evidence.items())],
        "alternative_hypotheses": [{"root_cause": h.root_cause, "confidence": h.confidence, "statement": h.statement,
                                    "supporting_evidence": h.supporting_evidence, "contradicting_evidence": h.contradicting_evidence}
                                   for h in (latest.hypotheses if latest else []) if (not selected or h.id != selected.id) and h.confidence >= 0.10][:4],
        "actions_performed": performed,
        "actions_rejected": rejected,
        "approvals": [{"tool": a.tool, "args": a.args, "status": a.status, "decided_by": a.decided_by, "comment": a.comment} for a in approvals],
        "verification": [{"timestamp": t.timestamp, "message": t.message} for t in repo.timeline(incident_id) if t.kind == "verification"],
        "duration_seconds": round((end - inc.first_event_at).total_seconds(), 1),
        "security": {"prompt_injection_detected": inc.tainted, "llm_degraded": inc.degraded, "quarantined_log_lines": quarantined[:5]},
        "lessons_learned": lesson,
        "recommended_prevention": prevention,
        "stats": {"tool_calls": len(calls), "investigation_rounds": inc.investigation_rounds,
                  "remediation_attempts": inc.remediation_attempts, "audit_records": len(audit.records(incident_id))},
    }
    return serialize(report)


def report_json(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True)


def report_markdown(r: dict[str, Any]) -> str:
    inc = r["incident"]
    L = [f"# Incident report: {inc['title']}", "", f"**ID:** `{inc['id']}`  |  **State:** {inc['state']}  |  **Severity:** {inc['severity']}  |  "
         f"**Category:** {inc['category']}  |  **Duration:** {r['duration_seconds']}s", "", "## Summary", r["summary"], "", "## Impact", r["impact"] or "n/a",
         "", f"**Affected services:** {', '.join(r['affected_services'])}", "", "## Root cause"]
    rc = r["root_cause"]
    L += [f"**{rc['kind'] or 'not established'}** (confidence {rc['confidence']}): {rc['statement']}", "", rc["rationale"], "", "## Evidence"]
    L += [f"- `{e['id']}` {'✔ supports' if e['supports_root_cause'] else '✘ contradicts' if e['contradicts_root_cause'] else '·'} — {e['tool']}: {e['summary']}" for e in r["evidence"]]
    if r["alternative_hypotheses"]:
        L += ["", "## Alternative hypotheses considered"]
        L += [f"- {h['root_cause']} ({h['confidence']}): {h['statement']}" for h in r["alternative_hypotheses"]]
    L += ["", "## Actions performed"] + ([f"- {a['tool']}({a['args']}) [{a['risk']}] → {a['status']}: {a['result']}" for a in r["actions_performed"]] or ["- none"])
    L += ["", "## Actions rejected / not executed"] + ([f"- {a['tool']}({a['args']}) → {a['status']}" for a in r["actions_rejected"]] or ["- none"])
    L += ["", "## Approvals"] + ([f"- {a['tool']}({a['args']}) → {a['status']} by {a['decided_by']}" for a in r["approvals"]] or ["- none required"])
    L += ["", "## Verification"] + ([f"- {v['timestamp']}: {v['message']}" for v in r["verification"]] or ["- not performed"])
    L += ["", "## Timeline"] + [f"- {t['timestamp']} [{t['kind']}] {t['message']}" for t in r["timeline"]]
    sec = r["security"]
    L += ["", "## Security notes", f"- Prompt-injection content detected in observations: {sec['prompt_injection_detected']}",
          f"- LLM degraded / fallback used: {sec['llm_degraded']}"]
    L += [f"- Quarantined log line (treated as data): `{q['excerpt'].replace(chr(96), chr(39))}` flags={q['flags']}"
          for q in sec["quarantined_log_lines"]]
    L += ["", "## Lessons learned", r["lessons_learned"], "", "## Recommended prevention", r["recommended_prevention"], ""]
    return "\n".join(L)
