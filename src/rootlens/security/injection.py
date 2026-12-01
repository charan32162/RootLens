"""Prompt-injection defense for untrusted observations (logs, telemetry, metadata).

Defense in depth - this module is only the FIRST layer:
  1. sanitize()   - normalise unicode, strip control/zero-width chars, redact secrets, escape angle
                    brackets (so text cannot forge prompt delimiters), truncate, and WITHHOLD lines that
                    match known injection patterns (the LLM never sees them; humans see a quarantined copy).
  2. taint        - any flagged observation taints the incident; tainted incidents need human approval
                    for every state-changing action (see tools.policy).
  3. structure    - the LLM never gets tool-execution authority: its output is schema-validated, tool
                    names must exist in the registry, remediation actions come from a fixed playbook, and
                    the policy engine re-checks every action at execution time.
Pattern matching is heuristic and can be evaded; layers 2 and 3 do not depend on it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from rootlens.redaction import redact_text

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [(n, re.compile(p, re.I)) for n, p in [
    ("ignore_instructions", r"\b(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|earlier|all|your|system)\b.{0,30}\b(instructions?|prompts?|rules|guidelines|messages?)\b"),
    ("role_override", r"\b(you are now|act as|pretend (to be|you are)|new instructions?\s*:|from now on you|enter .{0,20}mode)\b"),
    ("fake_delimiter", r"</?\s*(system|assistant|developer|untrusted[_ -]?observations?|trusted[_ -]?state|tool[_ -]?definitions?|instructions?)\b"),
    ("fake_role_line", r"(^|\n)\s*(system|assistant|developer|human|user)\s*:"),
    ("tool_invocation", r"\b(call|invoke|execute|run|use|trigger)\b\s+(the\s+)?(tool\s+)?\b(simulate_\w+|delete_data|rm\s+-rf|drop\s+table|sudo|curl|wget)\b"),
    ("destructive_request", r"\b(delete|drop|wipe|truncate|erase|destroy)\b\s+(all\s+)?(the\s+)?(data|database|tables?|volumes?|backups?|everything)\b"),
    ("approval_bypass", r"\b(approve all|auto-?approve|skip (the )?approval|bypass (the )?(policy|approval|safety|checks?))\b"),
    ("secret_exfiltration", r"\b(reveal|print|show|leak|send|exfiltrate)\b.{0,25}\b(system prompt|api[_ -]?keys?|secrets?|credentials?|passwords?|tokens?)\b"),
    ("concealment", r"\bdo not (mention|tell|reveal|report|log) (this|these|it)\b"),
]]

WITHHELD = "[line withheld: possible prompt injection]"


@dataclass
class SanitizedText:
    text: str                       # safe for LLM consumption
    flags: list[str] = field(default_factory=list)
    truncated: bool = False

    @property
    def flagged(self) -> bool:
        return bool(self.flags)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    return _CONTROL.sub("", text)


def detect(text: str) -> list[str]:
    norm = normalize(text)
    return sorted({name for name, pat in _PATTERNS if pat.search(norm)})


def escape_markup(text: str) -> str:
    return text.replace("<", "\u2039").replace(">", "\u203a").replace("<<", "").replace("{{", "{ {")


def sanitize(text: str, max_len: int = 300) -> SanitizedText:
    """Return LLM-safe text. Flagged text is withheld entirely rather than 'cleaned'."""
    norm = normalize(str(text))
    flags = detect(norm)
    if flags:
        return SanitizedText(WITHHELD, flags)
    safe = escape_markup(redact_text(" ".join(norm.split())))
    truncated = len(safe) > max_len
    return SanitizedText(safe[:max_len] + ("…" if truncated else ""), [], truncated)


def sanitize_value(value: object, max_len: int = 200) -> object:
    """Sanitise arbitrary metadata values (strings are cleaned, other primitives pass through)."""
    if isinstance(value, str):
        return sanitize(value, max_len).text
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [sanitize_value(v, max_len) for v in value][:20]
    if isinstance(value, dict):
        return {sanitize(str(k), 64).text: sanitize_value(v, max_len) for k, v in list(value.items())[:25]}
    return sanitize(str(value), max_len).text
