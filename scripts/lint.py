#!/usr/bin/env python3
"""Stdlib-only static checks (ruff/mypy are the intended tools; this runs where they cannot be installed).

Checks: compilation, unused imports, bare except, mutable default args, print() in library code,
TODO/FIXME markers, module-level import cycles, and architectural layering.
Exit code 1 if any problem is found.
"""

from __future__ import annotations

import ast
import py_compile
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "rootlens"
LAYER_FREE = {"core", "cli", "evaluation", "adapters", "simulation", "integrations"}   # may touch infrastructure
INFRA = {"adapters", "simulation", "integrations"}


def py_files() -> list[Path]:
    return sorted(p for d in ("src", "tests", "scripts") for p in (ROOT / d).rglob("*.py"))


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(ROOT / "src").with_suffix("").parts).removesuffix(".__init__")


def module_level_imports(tree: ast.Module) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for node in tree.body:
        nodes = [node]
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
            continue
        for n in nodes:
            if isinstance(n, ast.Import):
                out += [(a.name, n.lineno) for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
                out.append((n.module, n.lineno))
                out += [(f"{n.module}.{a.name}", n.lineno) for a in n.names]
    return out


def main() -> int:
    problems: list[str] = []
    graph: dict[str, set[str]] = {}
    known = {module_name(p) for p in (ROOT / "src").rglob("*.py")}
    for path in py_files():
        rel = path.relative_to(ROOT)
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            problems.append(f"{rel}: compile error: {exc.msg}")
            continue
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tree = ast.parse(text)
        in_src = SRC in path.parents
        # unused imports
        imported: dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported[(a.asname or a.name).split(".")[0]] = node.lineno
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name != "*" and node.module != "__future__":
                        imported[a.asname or a.name] = node.lineno
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
               {n.value.id for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
        exported = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "__all__" for t in node.targets):
                exported = {e.value for e in node.value.elts}            # type: ignore[attr-defined]
        for name, lineno in imported.items():
            if name not in used and name not in exported and "noqa" not in lines[lineno - 1] \
                    and not path.name == "__init__.py" and not re.search(rf"[\"'.]{re.escape(name)}\b", text.replace(f"import {name}", "")):
                problems.append(f"{rel}:{lineno}: unused import '{name}'")
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                problems.append(f"{rel}:{node.lineno}: bare except")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.args.defaults + [d for d in node.args.kw_defaults if d]:
                    if isinstance(d, (ast.List, ast.Dict, ast.Set)):
                        problems.append(f"{rel}:{node.lineno}: mutable default argument in {node.name}()")
            if in_src and isinstance(node, ast.Call) and getattr(node.func, "id", "") == "print" and path.name != "cli.py":
                problems.append(f"{rel}:{node.lineno}: print() in library code (use logging)")
        for i, line in enumerate(lines, 1):
            if path.name == "lint.py":
                continue
            if re.search(r"#\s*(TODO|FIXME|XXX)\b", line) or re.search(r"raise NotImplementedError", line):
                problems.append(f"{rel}:{i}: placeholder marker")
        if in_src:
            mod = module_name(path)
            deps = {m for m, _ in module_level_imports(tree) if m in known and m != mod}
            graph[mod] = deps
            parts = mod.split(".")
            top = parts[1] if len(parts) > 1 else ""
            if top not in LAYER_FREE and top != "":
                for m, ln in module_level_imports(tree):
                    mp = m.split(".")
                    if len(mp) > 1 and mp[0] == "rootlens" and mp[1] in INFRA:
                        problems.append(f"{rel}:{ln}: layering violation: domain module imports infrastructure '{m}'")
    # cycles (iterative DFS)
    state: dict[str, int] = {}
    def visit(n: str, stack: list[str]) -> None:
        state[n] = 1
        for d in graph.get(n, ()):
            if state.get(d) == 1:
                problems.append("import cycle: " + " -> ".join(stack[stack.index(d):] + [n, d]) if d in stack else f"import cycle at {n} -> {d}")
            elif state.get(d) is None:
                visit(d, stack + [n])
        state[n] = 2
    for n in list(graph):
        if state.get(n) is None:
            visit(n, [])
    for p in problems:
        print(p)
    print(f"checked {len(py_files())} files, {len(graph)} modules: {'OK' if not problems else str(len(problems)) + ' problem(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
