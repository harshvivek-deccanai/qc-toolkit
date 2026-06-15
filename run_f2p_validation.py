#!/usr/bin/env python3
"""Validate agent-generated FAIL-TO-PASS (F2P) tests against a base/merge pair.

The contract (see the Test Case Generation guideline):

  * Against the BASE commit (unfixed code) the new-behavior tests must FAIL.
  * Against the MERGE commit (the held-back gold code) every test must PASS.

This script copies the agent's test file(s) into a throwaway copy of each repo,
runs pytest, parses the JUnit XML, and prints a per-test base-vs-merge table plus
a final verdict. It is deliberately dependency-free (Python stdlib only) and works
for *any* base/merge pair, not just this bundle.

Typical use (defaults target this bundle's base/ and merge/):

    python scripts/run_f2p_validation.py --tests /path/to/agent_test_events.py

Generic use against any commit pair:

    python scripts/run_f2p_validation.py \
        --base /repos/foo@base --merge /repos/foo@merge \
        --tests new_tests/test_thing.py --dest-dir tests
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import venv
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent  # task_bundle/


# --------------------------------------------------------------------------- #
# Environment setup
# --------------------------------------------------------------------------- #
def ensure_venv(python: str, venv_dir: Path, pytest_spec: str) -> Path:
    """Create (if needed) a venv at ``venv_dir`` with pytest installed."""
    py = venv_dir / "bin" / "python"
    if not py.exists():
        print(f"[setup] creating venv at {venv_dir} (base interpreter: {python})")
        if python == sys.executable:
            venv.EnvBuilder(with_pip=True).create(venv_dir)
        else:
            subprocess.run([python, "-m", "venv", str(venv_dir)], check=True)
    # Is pytest already importable in the venv?
    probe = subprocess.run(
        [str(py), "-c", "import pytest, sys; print(pytest.__version__)"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        print(f"[setup] installing '{pytest_spec}' into venv ...")
        subprocess.run(
            [str(py), "-m", "pip", "install", "-q", "--upgrade", "pip"],
            check=True,
        )
        subprocess.run(
            [str(py), "-m", "pip", "install", "-q", pytest_spec],
            check=True,
        )
        probe = subprocess.run(
            [str(py), "-c", "import pytest; print(pytest.__version__)"],
            capture_output=True,
            text=True,
        )
    print(f"[setup] pytest {probe.stdout.strip()} ready ({py})")
    return py


# --------------------------------------------------------------------------- #
# Workspace preparation
# --------------------------------------------------------------------------- #
def stage_repo(src_repo: Path, work_root: Path, label: str,
               test_files: List[Path], dest_dir: str) -> Path:
    """Copy ``src_repo`` into a scratch dir and drop the agent's tests into it."""
    dst = work_root / label
    shutil.copytree(src_repo, dst, symlinks=True)
    dest = dst / dest_dir
    dest.mkdir(parents=True, exist_ok=True)
    placed = []
    for tf in test_files:
        target = dest / tf.name
        shutil.copy2(tf, target)
        placed.append(str(target.relative_to(dst)))
    print(f"[stage] {label}: copied {len(placed)} test file(s) -> {', '.join(placed)}")
    return dst


# --------------------------------------------------------------------------- #
# Running pytest
# --------------------------------------------------------------------------- #
def run_pytest(venv_py: Path, repo_dir: Path, targets: List[str],
               junit_path: Path, log_path: Path) -> int:
    env = dict(os.environ)
    env["PYTHONPATH"] = "." + (os.pathsep + env["PYTHONPATH"]
                               if env.get("PYTHONPATH") else "")
    cmd = [
        str(venv_py), "-m", "pytest", *targets,
        f"--junitxml={junit_path}",
        "-p", "no:cacheprovider",
        "-o", "addopts=",
        "--continue-on-collection-errors",
        "-q",
    ]
    with open(log_path, "w") as log:
        proc = subprocess.run(cmd, cwd=repo_dir, env=env,
                              stdout=log, stderr=subprocess.STDOUT)
    return proc.returncode


# --------------------------------------------------------------------------- #
# Parsing results
# --------------------------------------------------------------------------- #
@dataclass
class SuiteResult:
    tests: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    outcomes: Dict[str, str] = field(default_factory=dict)  # id -> pass|fail|error|skip
    collection_error: bool = False


def _node_id(classname: str, name: str) -> str:
    """Render a readable, stable identifier for a JUnit testcase."""
    cls = classname or ""
    return f"{cls}::{name}" if cls else name


def parse_junit(path: Path, pytest_exit: int) -> SuiteResult:
    res = SuiteResult()
    if not path.exists():
        # pytest never produced a report (usage error / crash).
        res.collection_error = True
        res.errors = 1
        return res
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    for suite in suites:
        res.tests += int(suite.get("tests", 0) or 0)
        res.failures += int(suite.get("failures", 0) or 0)
        res.errors += int(suite.get("errors", 0) or 0)
        res.skipped += int(suite.get("skipped", 0) or 0)
        for tc in suite.iter("testcase"):
            nid = _node_id(tc.get("classname", ""), tc.get("name", ""))
            outcome = "pass"
            for child in tc:
                if child.tag == "failure":
                    outcome = "fail"
                elif child.tag == "error":
                    outcome = "error"
                elif child.tag == "skipped":
                    outcome = "skip"
            res.outcomes[nid] = outcome
    # pytest exit 5 == "no tests collected"; treat as collection problem.
    if res.tests == 0 and pytest_exit != 0:
        res.collection_error = True
        if res.errors == 0:
            res.errors = 1
    return res


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
GREEN, RED, YELLOW, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[1m", "\033[0m"
) if sys.stdout.isatty() else ("", "", "", "", "")


def _short(nid: str) -> str:
    return nid.split("::", 1)[-1] if "::" in nid else nid


def report(base: SuiteResult, merge: SuiteResult) -> bool:
    ids = sorted(set(base.outcomes) | set(merge.outcomes))
    f2p, pass_at_base, fail_at_merge = [], [], []

    width = max([20] + [len(_short(i)) for i in ids])
    print()
    print(f"{BOLD}{'test':{width}}  {'base':^6}  {'merge':^6}  {'classification':<16}{RESET}")
    print("-" * (width + 36))
    for nid in ids:
        b = base.outcomes.get(nid, "—")
        m = merge.outcomes.get(nid, "—")
        if b in ("fail", "error") and m == "pass":
            tag, color = "F2P (good)", GREEN
            f2p.append(nid)
        elif b == "pass" and m == "pass":
            tag, color = "pass@both", YELLOW
            pass_at_base.append(nid)
        elif m in ("fail", "error"):
            tag, color = "FAILS@merge!", RED
            fail_at_merge.append(nid)
        else:
            tag, color = b + "->" + m, ""
        bcol = RED if b in ("fail", "error") else (GREEN if b == "pass" else "")
        mcol = GREEN if m == "pass" else (RED if m in ("fail", "error") else "")
        print(f"{_short(nid):{width}}  {bcol}{b:^6}{RESET}  {mcol}{m:^6}{RESET}  {color}{tag}{RESET}")

    print()
    print(f"{BOLD}Summary{RESET}")
    print(f"  base : {base.tests} tests, {base.failures} failed, {base.errors} errored"
          + ("  [collection error]" if base.collection_error else ""))
    print(f"  merge: {merge.tests} tests, {merge.failures} failed, {merge.errors} errored"
          + ("  [collection error]" if merge.collection_error else ""))
    print(f"  F2P (fail@base & pass@merge): {len(f2p)}")
    if pass_at_base:
        print(f"  {YELLOW}note{RESET}: {len(pass_at_base)} test(s) also pass on base "
              f"(allowed, but not F2P): {', '.join(_short(i) for i in pass_at_base)}")

    # ----- verdict ------------------------------------------------------- #
    merge_clean = (merge.failures == 0 and merge.errors == 0
                   and merge.tests > 0 and not merge.collection_error)
    base_fails = (base.failures > 0 or base.errors > 0 or base.collection_error)
    ok = merge_clean and base_fails and len(f2p) >= 1

    print()
    if ok:
        print(f"{GREEN}{BOLD}VERDICT: PASS{RESET} — tests fail on base and pass on merge "
              f"({len(f2p)} F2P test(s) confirmed).")
    else:
        print(f"{RED}{BOLD}VERDICT: FAIL{RESET} — generated tests do not satisfy the F2P contract.")
        if not merge_clean:
            print(f"  {RED}-{RESET} tests must ALL pass on the merge commit "
                  f"(found {merge.failures} failed / {merge.errors} errored). "
                  "Wrong assertion / API / expected value, or a collection error.")
            if fail_at_merge:
                print(f"      offending: {', '.join(_short(i) for i in fail_at_merge)}")
        if not base_fails:
            print(f"  {RED}-{RESET} at least one test must FAIL on the base commit. "
                  "Right now everything passes on the unchanged code, so the tests "
                  "do not exercise the new behavior.")
        elif len(f2p) < 1:
            print(f"  {RED}-{RESET} no single test both fails on base and passes on merge.")
    return ok


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Validate agent-generated F2P tests (fail on base, pass on merge).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--tests", "-t", nargs="+", required=True, type=Path,
                   help="Agent-generated test file(s) to validate.")
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base",
                   help="Repo at the BASE commit (the solver workspace).")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge",
                   help="Repo at the MERGE commit (the held-back gold oracle).")
    p.add_argument("--dest-dir", default="tests",
                   help="Where to drop the test file(s) inside each repo.")
    p.add_argument("--targets", nargs="*", default=None,
                   help="pytest targets to run (default: the staged test file paths).")
    p.add_argument("--python", default=sys.executable,
                   help="Base interpreter used to build the throwaway venv.")
    p.add_argument("--pytest-spec", default="pytest>=7,<8",
                   help="pip spec for pytest installed into the venv. "
                        "Use 'pytest==4.5.0' (with --python python3.8) for exact fidelity.")
    p.add_argument("--venv", type=Path, default=None,
                   help="Reusable venv dir (default: a temp dir, recreated each run).")
    p.add_argument("--keep", action="store_true",
                   help="Keep the scratch workspaces for inspection.")
    args = p.parse_args(argv)

    test_files = [t.resolve() for t in args.tests]
    for tf in test_files:
        if not tf.is_file():
            p.error(f"test file not found: {tf}")
    for label, d in (("base", args.base), ("merge", args.merge)):
        if not Path(d).is_dir():
            p.error(f"--{label} directory not found: {d}")

    print(f"{BOLD}F2P validation{RESET}")
    print(f"  base : {args.base}")
    print(f"  merge: {args.merge}")
    print(f"  tests: {', '.join(str(t) for t in test_files)}")

    work_root = Path(tempfile.mkdtemp(prefix="f2p_validate_"))
    venv_dir = args.venv or (work_root / "venv")
    try:
        venv_py = ensure_venv(args.python, venv_dir, args.pytest_spec)

        results: Dict[str, SuiteResult] = {}
        for label, repo in (("base", args.base.resolve()),
                            ("merge", args.merge.resolve())):
            staged = stage_repo(repo, work_root, label, test_files, args.dest_dir)
            if args.targets:
                targets = args.targets
            else:
                targets = [f"{args.dest_dir}/{tf.name}" for tf in test_files]
            junit = work_root / f"{label}.junit.xml"
            log = work_root / f"{label}.log"
            code = run_pytest(venv_py, staged, targets, junit, log)
            print(f"[run] {label}: pytest exit={code}  (log: {log})")
            results[label] = parse_junit(junit, code)

        ok = report(results["base"], results["merge"])
        if args.keep:
            print(f"\n[keep] scratch dir retained at {work_root}")
        return 0 if ok else 1
    finally:
        if not args.keep:
            shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
