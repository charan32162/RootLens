#!/usr/bin/env python3
"""Stdlib line-coverage estimate for src/rootlens (coverage.py is the intended tool). Usage: python scripts/coverage_report.py [--min N]"""

from __future__ import annotations

import argparse
import io
import sys
import trace
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


# The suites that need no external services. tests/integration is deliberately excluded: it is
# pytest-based and requires the disposable Stage 2 stack (see scripts/run_integration_tests.cmd),
# so discovering it here would fail on missing ROOTLENS_TEST_* variables rather than measure tests.
SUITES = ("unit", "agent", "simulation", "contract", "adapters")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min", type=float, default=0.0)
    args = ap.parse_args()
    tracer = trace.Trace(count=True, trace=False, ignoredirs=[sys.prefix, sys.exec_prefix])

    def run_all() -> unittest.TestResult:        # discovery must happen under the tracer: it imports (and so executes) modules
        loader = unittest.defaultTestLoader
        suite = unittest.TestSuite(
            loader.discover(str(ROOT / "tests" / name), top_level_dir=str(ROOT)) for name in SUITES
        )
        return unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(suite)

    result = tracer.runfunc(run_all)
    counts = tracer.results().counts
    hit: dict[str, set[int]] = {}
    for (fname, line), _ in counts.items():
        hit.setdefault(fname, set()).add(line)
    total = covered = 0
    rows = []
    for path in sorted((ROOT / "src" / "rootlens").rglob("*.py")):
        if "integrations" in path.parts:
            continue                                  # not executable here
        executable = set(trace._find_executable_linenos(str(path)))   # noqa: SLF001
        h = hit.get(str(path), set()) & executable
        total += len(executable); covered += len(h)
        if executable:
            rows.append((100 * len(h) / len(executable), str(path.relative_to(ROOT)), len(executable) - len(h)))
    for pct, name, missed in sorted(rows):
        print(f"{pct:5.1f}%  {name}  (missed {missed})")
    pct = 100 * covered / total if total else 0
    print(f"\nTests run: {result.testsRun}, failures: {len(result.failures) + len(result.errors)}")
    print(f"TOTAL line coverage (excluding integrations/): {pct:.1f}% ({covered}/{total})")
    return 0 if pct >= args.min and result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
