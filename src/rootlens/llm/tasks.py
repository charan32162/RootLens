"""Task names and strict output schemas for every LLM call the agent makes."""

from __future__ import annotations

from typing import Any

from rootlens.enums import Category, RootCause

TRIAGE = "triage"
PLAN_INVESTIGATION = "plan_investigation"
GENERATE_HYPOTHESES = "generate_hypotheses"

_STR_LIST = {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 12}

SCHEMAS: dict[str, dict[str, Any]] = {
    TRIAGE: {
        "type": "object",
        "required": ["severity", "category", "affected_services", "impact", "urgency", "initial_hypotheses", "confidence"],
        "properties": {
            "severity": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            "category": {"type": "string", "enum": [c.value for c in Category]},
            "affected_services": _STR_LIST,
            "impact": {"type": "string", "maxLength": 300},
            "urgency": {"type": "string", "enum": ["low", "normal", "high", "immediate"]},
            "initial_hypotheses": {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 5},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        },
    },
    PLAN_INVESTIGATION: {
        "type": "object",
        "required": ["steps"],
        "properties": {"steps": {"type": "array", "maxItems": 40, "items": {
            "type": "object", "required": ["tool", "args"],
            "properties": {"tool": {"type": "string", "maxLength": 64},
                           "args": {"type": "object", "additionalProperties": True},
                           "reason": {"type": "string", "maxLength": 200}}}}},
    },
    GENERATE_HYPOTHESES: {
        "type": "object",
        "required": ["hypotheses"],
        "properties": {"hypotheses": {"type": "array", "maxItems": 10, "items": {
            "type": "object",
            "required": ["root_cause", "statement", "confidence", "supporting_evidence", "contradicting_evidence"],
            "properties": {
                "root_cause": {"type": "string", "enum": [r.value for r in RootCause]},
                "statement": {"type": "string", "maxLength": 400},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "supporting_evidence": {"type": "array", "items": {"type": "string", "maxLength": 16}, "maxItems": 20},
                "contradicting_evidence": {"type": "array", "items": {"type": "string", "maxLength": 16}, "maxItems": 20},
                "rationale": {"type": "string", "maxLength": 600},
                "affected_components": _STR_LIST}}}},
    },
}
