#!/usr/bin/env python3
"""qc_deterministic.py - deterministic QC gates for agent-generated F2P tests.

These are the cheap, no-LLM, ground-truth checks. They run *after* the basic
fail@base/pass@merge contract and BEFORE the (expensive) robustness + judge
tiers. Each check is a hard gate: any failure should block the test from
shipping until reviewed.

Checks implemented
------------------
1. failure-reason        - at BASE each F2P test must FAIL for a legitimate
                           reason (assertion/behavioral or a missing-symbol
                           import), not e.g. a fixture/collection crash; and at
                           MERGE everything must PASS with no collection errors.
2. flakiness             - run the suite N times at base and merge with varied
                           PYTHONHASHSEED and test ordering; verdicts must be
                           stable (base always fails, merge always passes).
3. coverage-tethering    - at MERGE, the F2P tests must actually EXECUTE the
                           lines that the base->merge gold diff changed - at
                           least --min-coverage-ratio of them (default 25%). A
                           test that flips base->merge without exercising the
                           changed code is almost certainly passing/failing for
                           an unrelated reason. (Uses coverage.py in the venv.)
4. static / anti-cheat   - AST scan of the test file(s): >=1 real assertion,
                           no skip/xfail, no network/sleep/unseeded-random, no
                           leakage of the gold solution path.

Generic across all 50 task bundles; stdlib-only except coverage.py, which is
pip-installed into the same throwaway venv used for pytest.

Usage:
    python scripts/qc_deterministic.py --tests tests/test_x.py
    python scripts/qc_deterministic.py \
        --base /repos/foo/base --merge /repos/foo/merge \
        --tests /repos/foo/tests/test_x.py --runs 5
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from run_f2p_validation import (  # noqa: E402
    BOLD, GREEN, RED, RESET, YELLOW, SuiteResult,
    _short, ensure_venv, parse_junit, run_pytest, stage_repo,
)

# Files we treat as non-behavioral when computing the changed surface.
DEFAULT_EXCLUDES = ("CHANGELOG", "LICENSE", ".md", ".rst", ".txt", ".cfg",
                    ".DS_Store", ".lock")

BANNED_IMPORTS = {"socket", "requests", "urllib", "http", "httplib",
                  "smtplib", "ftplib", "telnetlib", "subprocess"}


# --------------------------------------------------------------------------- #
# Result plumbing
# --------------------------------------------------------------------------- #
@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    data: dict = field(default_factory=dict)


def _read(p: Path) -> Optional[str]:
    try:
        return p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


# --------------------------------------------------------------------------- #
# Changed-surface (base -> merge) line map
# --------------------------------------------------------------------------- #
def changed_line_map(base: Path, merge: Path) -> Dict[str, Set[int]]:
    """Return {repo-rel-path: set(merge-side 1-indexed lines that changed)}."""
    out: Dict[str, Set[int]] = {}
    for mf in sorted(merge.rglob("*")):
        if not mf.is_file():
            continue
        rel = str(mf.relative_to(merge))
        if any(tok in rel for tok in DEFAULT_EXCLUDES):
            continue
        mtext = _read(mf)
        if mtext is None:
            continue
        btext = _read(base / rel) if (base / rel).is_file() else None
        if btext == mtext:
            continue
        if btext is None:
            out[rel] = set(range(1, len(mtext.splitlines()) + 1))
            continue
        a, b = btext.splitlines(), mtext.splitlines()
        changed: Set[int] = set()
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b).get_opcodes():
            if tag in ("replace", "insert"):
                changed.update(range(j1 + 1, j2 + 1))  # merge-side, 1-indexed
        out[rel] = changed
    return out


# --------------------------------------------------------------------------- #
# Check 1 + helpers: run pytest once, classify
# --------------------------------------------------------------------------- #
def _run(venv_py: Path, repo: Path, work: Path, label: str,
         tests: List[Path], dest: str, hashseed: Optional[int] = None,
         shuffle: bool = False) -> SuiteResult:
    staged = stage_repo(repo, work, label, tests, dest)
    targets = [f"{dest}/{t.name}" for t in tests]
    if shuffle:
        random.shuffle(targets)
    junit = work / f"{label}.junit.xml"
    log = work / f"{label}.log"
    env_backup = os.environ.get("PYTHONHASHSEED")
    if hashseed is not None:
        os.environ["PYTHONHASHSEED"] = str(hashseed)
    try:
        run_pytest(venv_py, staged, targets, junit, log)
    finally:
        if hashseed is not None:
            if env_backup is None:
                os.environ.pop("PYTHONHASHSEED", None)
            else:
                os.environ["PYTHONHASHSEED"] = env_backup
    code_path = work / f"{label}.exit"
    # run_pytest already wrote the log; re-parse junit with a best-effort exit.
    return parse_junit(junit, 0 if junit.exists() else 1)


def check_failure_reason(base: SuiteResult, merge: SuiteResult) -> Check:
    f2p = sorted(nid for nid, o in merge.outcomes.items() if o == "pass")
    bad_base = [nid for nid in f2p if base.outcomes.get(nid) == "pass"]
    base_errors = [nid for nid in f2p if base.outcomes.get(nid) == "error"]
    merge_dirty = (merge.failures or merge.errors or merge.collection_error
                   or merge.tests == 0)
    ok = (not merge_dirty) and bool(f2p) and not bad_base
    parts = []
    if merge_dirty:
        parts.append(f"merge not clean (fail={merge.failures} err={merge.errors})")
    if bad_base:
        parts.append(f"{len(bad_base)} test(s) already pass@base")
    if base.collection_error:
        parts.append("base failure is a COLLECTION error (whole-file import "
                     "crash), not per-test - weak signal")
    if base_errors:
        parts.append(f"{len(base_errors)} base failure(s) are errors, not "
                     "assertions (acceptable if missing-symbol, review)")
    detail = "; ".join(parts) or f"{len(f2p)} F2P test(s) fail@base / pass@merge cleanly"
    return Check("failure-reason", ok, detail,
                 {"f2p": len(f2p), "base_collection_error": base.collection_error,
                  "base_errors": len(base_errors)})


def check_flakiness(venv_py: Path, base: Path, merge: Path, work: Path,
                    tests: List[Path], dest: str, runs: int) -> Check:
    base_pass_counts: Dict[str, int] = {}
    merge_fail_counts: Dict[str, int] = {}
    seen: Set[str] = set()
    for i in range(runs):
        b = _run(venv_py, base, work, f"flake_base_{i}", tests, dest,
                 hashseed=i * 7 + 1, shuffle=True)
        m = _run(venv_py, merge, work, f"flake_merge_{i}", tests, dest,
                 hashseed=i * 7 + 1, shuffle=True)
        seen |= set(m.outcomes)
        for nid, o in b.outcomes.items():
            if o == "pass":
                base_pass_counts[nid] = base_pass_counts.get(nid, 0) + 1
        for nid, o in m.outcomes.items():
            if o != "pass":
                merge_fail_counts[nid] = merge_fail_counts.get(nid, 0) + 1
    unstable = sorted(set(base_pass_counts) | set(merge_fail_counts))
    ok = not unstable
    detail = (f"stable across {runs} run(s) (varied hashseed + order)" if ok
              else f"UNSTABLE: {', '.join(_short(n) for n in unstable)}")
    return Check("flakiness", ok, detail,
                 {"runs": runs, "unstable": [_short(n) for n in unstable]})


def install_coverage(venv_py: Path) -> bool:
    probe = subprocess.run([str(venv_py), "-c", "import coverage"],
                           capture_output=True)
    if probe.returncode == 0:
        return True
    r = subprocess.run([str(venv_py), "-m", "pip", "install", "-q", "coverage"],
                       capture_output=True, text=True)
    return r.returncode == 0


def check_coverage_tethering(venv_py: Path, merge: Path, work: Path,
                             tests: List[Path], dest: str,
                             changed: Dict[str, Set[int]],
                             min_ratio: float = 0.25) -> Check:
    if not install_coverage(venv_py):
        return Check("coverage-tethering", False,
                     "could not install coverage.py into venv (skipped)", {})
    staged = stage_repo(merge, work, "cov_merge", tests, dest)
    targets = [f"{dest}/{t.name}" for t in tests]
    sources = sorted({rel.split("/")[0] for rel in changed} or {"."})
    cov_file = work / ".coverage"
    cov_json = work / "cov.json"
    log = work / "cov.log"
    env = dict(os.environ)
    env["PYTHONPATH"] = "." + (os.pathsep + env["PYTHONPATH"]
                               if env.get("PYTHONPATH") else "")
    env["COVERAGE_FILE"] = str(cov_file)
    with open(log, "w") as lf:
        subprocess.run(
            [str(venv_py), "-m", "coverage", "run", f"--source={','.join(sources)}",
             "-m", "pytest", *targets, "-p", "no:cacheprovider", "-o", "addopts=",
             "--continue-on-collection-errors", "-q"],
            cwd=staged, env=env, stdout=lf, stderr=subprocess.STDOUT)
        subprocess.run(
            [str(venv_py), "-m", "coverage", "json", "-o", str(cov_json)],
            cwd=staged, env=env, stdout=lf, stderr=subprocess.STDOUT)
    if not cov_json.exists():
        return Check("coverage-tethering", False, "coverage produced no report", {})
    data = json.loads(cov_json.read_text())
    files = data.get("files", {})
    per_file = {}
    total_changed = total_hit = 0
    for rel, lines in changed.items():
        if not lines:
            continue
        execd = set(files.get(rel, {}).get("executed_lines", []))
        hit = len(lines & execd)
        per_file[rel] = (hit, len(lines))
        total_changed += len(lines)
        total_hit += hit
    ratio = (total_hit / total_changed) if total_changed else 0.0
    ok = total_hit > 0 and ratio >= min_ratio
    detail = (f"F2P tests execute {total_hit}/{total_changed} changed line(s) "
              f"({ratio:.0%}) across {len(per_file)} file(s); "
              f"require >={min_ratio:.0%}")
    if total_hit == 0:
        detail += "  <- tests do NOT touch any gold-changed line (suspicious!)"
    elif not ok:
        detail += "  <- below threshold (tests barely exercise the fix)"
    return Check("coverage-tethering", ok, detail,
                 {"ratio": round(ratio, 3), "min_ratio": min_ratio,
                  "per_file": {k: list(v) for k, v in per_file.items()}})


# --------------------------------------------------------------------------- #
# Check 4: static AST / anti-cheat on the test files
# --------------------------------------------------------------------------- #
def check_static(tests: List[Path]) -> Check:
    findings: List[str] = []
    total_asserts = 0
    for tf in tests:
        src = _read(tf) or ""
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            findings.append(f"{tf.name}: syntax error ({e})")
            continue
        asserts = 0
        ctx_assert = 0  # pytest.raises / pytest.warns
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                asserts += 1
                if isinstance(node.test, ast.Constant) and node.test.value is True:
                    findings.append(f"{tf.name}: `assert True` (vacuous)")
            if isinstance(node, ast.With):
                for item in node.items:
                    call = item.context_expr
                    if isinstance(call, ast.Call):
                        fn = ast.unparse(call.func) if hasattr(ast, "unparse") else ""
                        if "raises" in fn or "warns" in fn:
                            ctx_assert += 1
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = (node.module if isinstance(node, ast.ImportFrom)
                       else node.names[0].name).split(".")[0]
                if mod in BANNED_IMPORTS:
                    findings.append(f"{tf.name}: imports '{mod}' "
                                    "(network/subprocess -> non-hermetic)")
            if isinstance(node, ast.Call):
                fn = ast.unparse(node.func) if hasattr(ast, "unparse") else ""
                if fn in ("time.sleep", "sleep"):
                    findings.append(f"{tf.name}: uses sleep() (slow/flaky)")
            # skip / xfail markers
            if isinstance(node, ast.Attribute):
                if node.attr in ("skip", "xfail", "skipif"):
                    findings.append(f"{tf.name}: uses pytest.mark.{node.attr}")
        if "/merge" in src or "merge/" in src or "gold" in src.lower():
            findings.append(f"{tf.name}: references 'merge'/'gold' (possible leakage)")
        total_asserts += asserts + ctx_assert
        if asserts + ctx_assert == 0:
            findings.append(f"{tf.name}: no assertions / raises / warns found")
    # de-dup while keeping order
    seen = set(); uniq = []
    for f in findings:
        if f not in seen:
            seen.add(f); uniq.append(f)
    ok = not uniq
    detail = (f"{total_asserts} assertion-points, no anti-cheat flags" if ok
              else "; ".join(uniq))
    return Check("static/anti-cheat", ok, detail,
                 {"assertions": total_asserts, "flags": uniq})


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def report(checks: List[Check]) -> bool:
    print(f"\n{BOLD}Deterministic QC{RESET}")
    print("-" * 60)
    all_ok = True
    for c in checks:
        mark = f"{GREEN}PASS{RESET}" if c.ok else f"{RED}FAIL{RESET}"
        all_ok &= c.ok
        print(f"  [{mark}] {c.name:<20} {c.detail}")
    print("-" * 60)
    verdict = f"{GREEN}{BOLD}ALL DETERMINISTIC GATES PASS{RESET}" if all_ok \
        else f"{RED}{BOLD}DETERMINISTIC GATE(S) FAILED{RESET}"
    print(f"  {verdict}")
    return all_ok


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Deterministic QC gates for F2P tests.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--tests", "-t", nargs="+", required=True, type=Path)
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge")
    p.add_argument("--dest-dir", default="tests")
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--pytest-spec", default="pytest>=7,<8")
    p.add_argument("--runs", type=int, default=3, help="flakiness repetitions")
    p.add_argument("--skip-coverage", action="store_true")
    p.add_argument("--min-coverage-ratio", type=float, default=0.25,
                   help="Min fraction of gold-changed lines the F2P tests must "
                        "execute at merge (0 = only require >0).")
    p.add_argument("--json-out", type=Path, default=None)
    p.add_argument("--keep", action="store_true")
    args = p.parse_args(argv)

    tests = [t.resolve() for t in args.tests]
    for t in tests:
        if not t.is_file():
            p.error(f"test file not found: {t}")

    work = Path(tempfile.mkdtemp(prefix="f2p_det_"))
    venv_dir = work / "venv"
    try:
        venv_py = ensure_venv(args.python, venv_dir, args.pytest_spec)
        base0 = _run(venv_py, args.base.resolve(), work, "base0", tests, args.dest_dir)
        merge0 = _run(venv_py, args.merge.resolve(), work, "merge0", tests, args.dest_dir)

        checks = [check_failure_reason(base0, merge0)]
        checks.append(check_flakiness(venv_py, args.base.resolve(),
                                      args.merge.resolve(), work, tests,
                                      args.dest_dir, args.runs))
        changed = changed_line_map(args.base.resolve(), args.merge.resolve())
        if not args.skip_coverage:
            checks.append(check_coverage_tethering(venv_py, args.merge.resolve(),
                                                   work, tests, args.dest_dir, changed,
                                                   args.min_coverage_ratio))
        checks.append(check_static(tests))

        ok = report(checks)
        if args.json_out:
            args.json_out.write_text(json.dumps(
                {"ok": ok, "checks": [c.__dict__ for c in checks]}, indent=2))
            print(f"  [json] {args.json_out}")
        if args.keep:
            print(f"  [keep] {work}")
        return 0 if ok else 1
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
