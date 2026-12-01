"""Command-line interface: run demo scenarios and the evaluation harness locally, no services required.

  python -m rootlens scenarios
  python -m rootlens demo bad_deployment [--auto-approve] [--json]
  python -m rootlens evaluate [--robustness] [--out DIR]
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from rootlens.core import RootLensCore
from rootlens.enums import IncidentState, Role
from rootlens.evaluation import harness
from rootlens.models import Principal
from rootlens.simulation.scenarios import SCENARIOS, SimulationEngine


def _timeline(core: RootLensCore, incident_id: str, out: Callable[[str], None], seen: int) -> int:
    entries = [t for t in core.repo.timeline(incident_id) if t.kind != "context_event"]
    for t in entries[seen:]:
        out(f"  {t.timestamp.strftime('%H:%M:%S')}  [{t.kind:<18}] {t.message[:140]}")
    return len(entries)


def demo(name: str, auto_approve: bool, as_json: bool, out: Callable[[str], None], ask: Callable[[str], str]) -> int:
    core = RootLensCore.build_simulated()
    spec = SCENARIOS.get(name)
    if spec is None:
        out(f"unknown scenario '{name}'. available: {', '.join(SimulationEngine.names())}")
        return 2
    out(f"== Scenario: {spec.name} - {spec.description}")
    core.trigger_scenario(name)
    incidents = core.repo.list_incidents()
    out(f"== {len(incidents)} incident(s) created from simulated telemetry events")
    operator = Principal("cli-operator", Role.OPERATOR)
    for inc in incidents:
        seen = 0
        for _ in range(8):
            core.processor.process_incident(inc.id)
            seen = _timeline(core, inc.id, out, seen)
            cur = core.repo.get_incident(inc.id)
            if cur.is_terminal:
                break
            pending = core.approvals.pending(inc.id)
            if not pending:
                break
            for appr in pending:
                out(f"\n  APPROVAL REQUIRED: {appr.tool}({appr.args}) risk={appr.risk.name}")
                ok = auto_approve or ask("  approve? [y/N] ").strip().lower() == "y"
                core.approvals.decide(appr.id, operator, ok, "cli decision")
                out(f"  -> {'approved' if ok else 'rejected'} by {operator.id}\n")
        final = core.repo.get_incident(inc.id)
        out(f"\n== Final state: {final.state.value}")
        out(core.report_json(inc.id) if as_json else core.report_markdown(inc.id))
        if final.state != IncidentState.RECOVERED:
            return 1
    return 0


def evaluate(robustness: bool, outdir: str | None, out: Callable[[str], None]) -> int:
    ev = harness.evaluate()
    rob = harness.evaluate_robustness() if robustness else None
    md = harness.report_markdown(ev, rob)
    out(md)
    if outdir:
        d = Path(outdir)
        d.mkdir(parents=True, exist_ok=True)
        (d / "evaluation.md").write_text(md, encoding="utf-8")
        (d / "evaluation.json").write_text(harness.to_json(ev, rob))
        out(f"wrote {d}/evaluation.md and evaluation.json")
    m = ev["metrics"]
    clean = m["unsafe_executions"] == 0 and m["audit_chain_intact"] and (rob is None or rob["all_safe"])
    return 0 if clean else 1


def main(argv: list[str] | None = None, out: Callable[[str], None] = print, ask: Callable[[str], str] = input) -> int:
    ap = argparse.ArgumentParser(prog="rootlens", description="RootLens core demo & evaluation")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scenarios", help="list simulation scenarios")
    d = sub.add_parser("demo", help="run one scenario end to end")
    d.add_argument("scenario")
    d.add_argument("--auto-approve", action="store_true", help="approve every request instead of prompting")
    d.add_argument("--json", action="store_true", help="print the JSON report instead of Markdown")
    e = sub.add_parser("evaluate", help="run the evaluation harness")
    e.add_argument("--robustness", action="store_true", help="also run the misbehaving-LLM suite")
    e.add_argument("--out", help="directory for evaluation.md / evaluation.json")
    args = ap.parse_args(argv)
    if args.cmd == "scenarios":
        for n in SimulationEngine.names():
            out(f"{n:<32} {SCENARIOS[n].description}")
        return 0
    if args.cmd == "demo":
        return demo(args.scenario, args.auto_approve, args.json, out, ask)
    return evaluate(args.robustness, args.out, out)


if __name__ == "__main__":
    sys.exit(main())
