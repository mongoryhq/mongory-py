#!/usr/bin/env python3
"""Run test coverage for mongory-py (uses `coverage` if installed, else stdlib `trace`)."""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import trace
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src" / "mongory"


def run_with_coverage_pkg(min_pct: float, lcov_out: str | None) -> int:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [
        sys.executable, "-m", "coverage", "run",
        "--branch", "--source=src/mongory",
        "-m", "unittest", "discover", "-s", "tests",
    ]
    res = subprocess.run(cmd, cwd=ROOT, env=env)
    if res.returncode != 0:
        return res.returncode
    if lcov_out:
        lcov_res = subprocess.run([sys.executable, "-m", "coverage", "lcov", "-o", lcov_out], cwd=ROOT, env=env)
        if lcov_res.returncode != 0:
            return lcov_res.returncode
    report_cmd = [sys.executable, "-m", "coverage", "report", "-m"]
    if min_pct > 0:
        report_cmd.append(f"--fail-under={min_pct}")
    return subprocess.run(report_cmd, cwd=ROOT, env=env).returncode


def run_with_stdlib_trace(min_pct: float, lcov_out: str | None) -> int:
    sys.path.insert(0, str(ROOT / "src"))
    tracer = trace.Trace(count=True, trace=False)

    def _run() -> unittest.TestResult:
        suite = unittest.TestLoader().discover(str(ROOT / "tests"))
        return unittest.TextTestRunner(verbosity=1).run(suite)

    result = tracer.runfunc(_run)
    if not result.wasSuccessful():
        return 1

    counts = tracer.results().counts
    tot_hit = 0
    tot_all = 0
    lcov_lines: list[str] = []
    for path in sorted(SRC_DIR.glob("*.py")):
        fpath = str(path.resolve())
        tree = ast.parse(path.read_text(encoding="utf-8"), fpath)
        exec_lines: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.stmt) and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    continue
                exec_lines.add(node.lineno)
        hit = {ln for (fn, ln), c in counts.items() if os.path.abspath(fn) == fpath and c > 0 and ln in exec_lines}
        tot_hit += len(hit)
        tot_all += len(exec_lines)
        pct = (len(hit) * 100.0 / len(exec_lines)) if exec_lines else 100.0
        print(f"{path.name:<24} Line: {pct:5.1f}% ({len(hit):3d}/{len(exec_lines):3d})")
        if lcov_out:
            lcov_lines.append(f"SF:{path.relative_to(ROOT).as_posix()}")
            for ln in sorted(exec_lines):
                lcov_lines.append(f"DA:{ln},{1 if ln in hit else 0}")
            lcov_lines.append("end_of_record")

    if lcov_out:
        Path(lcov_out).write_text("\n".join(lcov_lines) + "\n", encoding="utf-8")

    total_pct = (tot_hit * 100.0 / tot_all) if tot_all else 100.0
    print(f"{'TOTAL':<24} Line: {total_pct:5.1f}% ({tot_hit:3d}/{tot_all:3d})")
    if min_pct > 0 and total_pct < min_pct:
        print(f"ERROR: line coverage {total_pct:.1f}% is below threshold {min_pct:.1f}%", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    min_pct = float(os.environ.get("MIN_LINE_COVERAGE", "0"))
    lcov_out = os.environ.get("LCOV_OUT") or None
    if importlib.util.find_spec("coverage") is not None:
        return run_with_coverage_pkg(min_pct, lcov_out)
    return run_with_stdlib_trace(min_pct, lcov_out)


if __name__ == "__main__":
    raise SystemExit(main())
