"""Root-cause selection: pick a hypothesis only if it is confident AND clearly ahead of the runner-up."""

from __future__ import annotations

from dataclasses import dataclass

from rootlens.models import Hypothesis

MIN_CONFIDENCE = 0.60
MIN_MARGIN = 0.15


@dataclass
class Selection:
    hypothesis: Hypothesis | None
    reason: str


def select_root_cause(hyps: list[Hypothesis], excluded: set[str]) -> Selection:
    pool = sorted((h for h in hyps if h.root_cause.value not in excluded), key=lambda h: -h.confidence)
    if not pool:
        return Selection(None, "no hypotheses left after exclusions")
    top = pool[0]
    runner = pool[1].confidence if len(pool) > 1 else 0.0
    if top.confidence < MIN_CONFIDENCE:
        return Selection(None, f"top hypothesis {top.root_cause.value} has confidence {top.confidence:.2f} < {MIN_CONFIDENCE}")
    if top.confidence - runner < MIN_MARGIN:
        return Selection(None, f"top two hypotheses are too close ({top.confidence:.2f} vs {runner:.2f})")
    if not top.supporting_evidence and top.root_cause.value != "false_alarm":
        return Selection(None, "top hypothesis cites no supporting evidence")
    return Selection(top, f"{top.root_cause.value} leads with {top.confidence:.2f} (runner-up {runner:.2f})")
