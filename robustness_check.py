#!/usr/bin/env python3
"""robustness_check.py - Tier-3 QC: probe F2P tests against ALTERNATIVE correct fixes.

Why this exists
---------------
``run_f2p_validation.py`` proves the bare contract: the agent tests FAIL on
``base`` and PASS on ``merge``. That is necessary but not sufficient. A test can
satisfy it while still being *over-specific* - i.e. it only accepts the single
gold implementation in ``merge`` and would reject a different-but-correct fix.
Over-specific tests unfairly penalise a solver that solves the task a valid
alternative way (this is the #1 issue SWE-bench Verified's human reviewers flag).

This tool measures that. We take a set of *candidate* implementations that are
supposed to be behaviourally equivalent to ``merge`` (typically produced by
``gen_candidates.py``), apply each one on top of ``base``, run the F2P tests,
and require that every candidate PASSES every test ``merge`` passes. Any test
that fails on an equivalent candidate is flagged as over-specific.

Candidates are *overlays*
-------------------------
A candidate is just a directory whose files mirror repo-relative paths and
overwrite the staged ``base`` copy. This keeps the tool fully generic across the
50 task repos (it never hardcodes which files a fix touches, or the language):

    <candidates-dir>/<candidate_name>/<repo-relative-path...>

e.g.

    scripts/candidates/v1_inline_helper/rasa_sdk/events.py
    scripts/candidates/v2_dict_constructor/rasa_sdk/events.py

Two reference rows are always run for sanity:
  * ``base``  - no overlay; expected to FAIL every F2P test.
  * ``merge`` - the gold; expected to PASS every F2P test.

Usage
-----
    # Defaults target this bundle (base/, merge/, scripts/candidates/).
    python scripts/robustness_check.py --tests tests/test_reminder_intent_events.py

    # Generic, any task bundle:
    python scripts/robustness_check.py \
        --base /repos/foo/base --merge /repos/foo/merge \
        --candidates-dir /repos/foo/candidates \
        --tests /repos/foo/tests/test_x.py

Exit code is 0 when every candidate is robust (no over-specific tests found),
1 otherwise. Stdlib only; reuses the venv/pytest/JUnit machinery from
``run_f2p_validation.py``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent

# Reuse the battle-tested machinery from the sibling validator.
sys.path.insert(0, str(HERE))
from run_f2p_validation import (  # noqa: E402
    BOLD,
    GREEN,
    RED,
    RESET,
    YELLOW,
    SuiteResult,
    _short,
    ensure_venv,
    parse_junit,
    run_pytest,
    stage_repo,
)


# --------------------------------------------------------------------------- #
# Overlay handling
# --------------------------------------------------------------------------- #
def overlay_files(candidate_dir: Path, staged_repo: Path) -> List[str]:
    """Copy every file under ``candidate_dir`` onto ``staged_repo`` (same rel path)."""
    applied: List[str] = []
    for src in sorted(candidate_dir.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(candidate_dir)
        dst = staged_repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        applied.append(str(rel))
    return applied


def discover_candidates(candidates_dir: Path) -> List[Path]:
    """Each immediate subdirectory of ``candidates_dir`` is one candidate overlay.

    Names starting with ``_`` or ``.`` are skipped (e.g. ``_rejected`` produced
    by gen_candidates.py --strict, or hidden dirs).
    """
    if not candidates_dir.is_dir():
        return []
    return sorted(
        d for d in candidates_dir.iterdir()
        if d.is_dir() and not d.name.startswith(("_", "."))
    )


# --------------------------------------------------------------------------- #
# One run = stage base, optionally overlay, drop tests, run pytest
# --------------------------------------------------------------------------- #
def run_one(
    venv_py: Path,
    src_repo: Path,
    work_root: Path,
    label: str,
    test_files: List[Path],
    dest_dir: str,
    overlay: Optional[Path],
) -> SuiteResult:
    staged = stage_repo(src_repo, work_root, label, test_files, dest_dir)
    if overlay is not None:
        applied = overlay_files(overlay, staged)
        print(f"[overlay] {label}: applied {len(applied)} file(s) -> {', '.join(applied)}")
    targets = [f"{dest_dir}/{tf.name}" for tf in test_files]
    junit = work_root / f"{label}.junit.xml"
    log = work_root / f"{label}.log"
    code = run_pytest(venv_py, staged, targets, junit, log)
    print(f"[run] {label}: pytest exit={code}  (log: {log})")
    return parse_junit(junit, code)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def _passed(res: SuiteResult, nid: str) -> bool:
    return res.outcomes.get(nid) == "pass"


def report(
    base: SuiteResult,
    merge: SuiteResult,
    candidates: Dict[str, SuiteResult],
) -> bool:
    # The graded contract is defined by what merge passes.
    f2p_ids = sorted(nid for nid, o in merge.outcomes.items() if o == "pass")

    print()
    print(f"{BOLD}Robustness matrix{RESET}  (rows = implementations, cols = F2P tests)")
    print("  legend: . = pass   X = FAIL   - = not collected\n")

    name_w = max([9] + [len(n) for n in candidates] + [5])
    # Compact column headers: index the tests.
    for i, nid in enumerate(f2p_ids):
        print(f"  t{i:<2} = {_short(nid)}")
    print()

    header = "  ".join(f"t{i}" for i in range(len(f2p_ids)))
    print(f"  {'impl':<{name_w}}  {header}")
    print("  " + "-" * (name_w + 2 + len(header)))

    def row(label: str, res: SuiteResult, color: str = "") -> None:
        cells = []
        for nid in f2p_ids:
            o = res.outcomes.get(nid)
            if o == "pass":
                cells.append(f"{GREEN}. {RESET}")
            elif o in ("fail", "error"):
                cells.append(f"{RED}X {RESET}")
            else:
                cells.append("- ")
        line = " ".join(c.strip().ljust(2) for c in cells)
        print(f"  {color}{label:<{name_w}}{RESET}  {line}")

    row("base", base, YELLOW)   # expected: all X
    row("merge", merge, GREEN)  # expected: all .
    for name, res in candidates.items():
        # An equivalent candidate is expected to be all '.'
        bad = any(not _passed(res, nid) for nid in f2p_ids)
        row(name, res, RED if bad else "")

    # ----- flag over-specific tests ------------------------------------- #
    over_specific: Dict[str, List[str]] = {}
    broken_candidates: List[str] = []
    for name, res in candidates.items():
        # Candidate didn't even collect / import? Likely a broken candidate, not
        # a test problem - surface separately so it isn't misread as a flag.
        if res.collection_error or res.tests == 0:
            broken_candidates.append(name)
            continue
        for nid in f2p_ids:
            if not _passed(res, nid):
                over_specific.setdefault(nid, []).append(name)

    print()
    print(f"{BOLD}Summary{RESET}")
    n_cand = len(candidates)
    cells_total = n_cand * len(f2p_ids)
    cells_pass = sum(
        1 for res in candidates.values() for nid in f2p_ids if _passed(res, nid)
    )
    robust_cands = sum(
        1 for res in candidates.values()
        if all(_passed(res, nid) for nid in f2p_ids)
    )
    print(f"  F2P tests (defined by merge-pass): {len(f2p_ids)}")
    print(f"  candidates evaluated             : {n_cand}")
    if cells_total:
        print(f"  cell pass-rate                   : {cells_pass}/{cells_total} "
              f"({100*cells_pass/cells_total:.0f}%)")
    print(f"  fully-robust candidates          : {robust_cands}/{n_cand}")

    # base/merge sanity
    base_all_fail = all(not _passed(base, nid) for nid in f2p_ids)
    merge_all_pass = bool(f2p_ids) and all(_passed(merge, nid) for nid in f2p_ids)
    if not merge_all_pass:
        print(f"  {RED}sanity FAIL{RESET}: merge does not pass all F2P tests - "
              "fix the task/tests before trusting robustness results.")
    if not base_all_fail:
        print(f"  {YELLOW}note{RESET}: some F2P tests already pass on base (not true F2P).")

    if broken_candidates:
        print(f"\n  {YELLOW}{len(broken_candidates)} candidate(s) failed to "
              f"collect/import{RESET} (treated as inconclusive, not a test flag): "
              f"{', '.join(broken_candidates)}")
        print("    -> these candidates are probably broken/non-equivalent; "
              "regenerate or drop them.")

    ok = merge_all_pass and not over_specific
    print()
    if ok:
        print(f"{GREEN}{BOLD}VERDICT: ROBUST{RESET} - every equivalent candidate passes "
              f"every F2P test. No over-specific tests detected "
              f"({robust_cands}/{n_cand} candidates clean).")
    else:
        print(f"{RED}{BOLD}VERDICT: OVER-SPECIFIC TESTS DETECTED{RESET}")
        for nid, names in over_specific.items():
            print(f"  {RED}-{RESET} {_short(nid)} fails on equivalent candidate(s): "
                  f"{', '.join(names)}")
        print("    -> Either the test asserts an implementation detail (loosen it), "
              "or the flagged candidate is not truly equivalent (judge/regenerate).")
    summary = {
        "ok": ok,
        "candidates": n_cand,
        "fully_robust": robust_cands,
        "cell_pass_rate": round(cells_pass / cells_total, 3) if cells_total else None,
        "over_specific": {_short(nid): names for nid, names in over_specific.items()},
    }
    return ok, summary


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Probe F2P tests against alternative correct implementations "
                    "to detect over-specific (brittle) tests.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--tests", "-t", nargs="+", required=True, type=Path,
                   help="F2P test file(s) to probe.")
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base",
                   help="Repo at the BASE commit.")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge",
                   help="Repo at the MERGE commit (gold).")
    p.add_argument("--candidates-dir", type=Path,
                   default=HERE / "candidates",
                   help="Directory of candidate overlays (one subdir each).")
    p.add_argument("--dest-dir", default="tests",
                   help="Where to drop the test file(s) inside each repo.")
    p.add_argument("--python", default=sys.executable,
                   help="Base interpreter used to build the throwaway venv.")
    p.add_argument("--pytest-spec", default="pytest>=7,<8",
                   help="pip spec for pytest installed into the venv.")
    p.add_argument("--venv", type=Path, default=None,
                   help="Reusable venv dir (default: temp dir, recreated each run).")
    p.add_argument("--keep", action="store_true",
                   help="Keep scratch workspaces for inspection.")
    p.add_argument("--json-out", type=Path, default=None,
                   help="Write a JSON summary of the result.")
    args = p.parse_args(argv)

    test_files = [t.resolve() for t in args.tests]
    for tf in test_files:
        if not tf.is_file():
            p.error(f"test file not found: {tf}")
    for label, d in (("base", args.base), ("merge", args.merge)):
        if not Path(d).is_dir():
            p.error(f"--{label} directory not found: {d}")

    candidate_dirs = discover_candidates(args.candidates_dir)
    if not candidate_dirs:
        p.error(f"no candidate overlays found under {args.candidates_dir} "
                "(expected one subdirectory per candidate). "
                "Generate some with gen_candidates.py first.")

    print(f"{BOLD}Robustness check{RESET}")
    print(f"  base      : {args.base}")
    print(f"  merge     : {args.merge}")
    print(f"  candidates: {args.candidates_dir}  ({len(candidate_dirs)} found)")
    print(f"  tests     : {', '.join(str(t) for t in test_files)}")

    work_root = Path(tempfile.mkdtemp(prefix="f2p_robust_"))
    venv_dir = args.venv or (work_root / "venv")
    try:
        venv_py = ensure_venv(args.python, venv_dir, args.pytest_spec)

        base_res = run_one(venv_py, args.base.resolve(), work_root, "base",
                           test_files, args.dest_dir, overlay=None)
        merge_res = run_one(venv_py, args.merge.resolve(), work_root, "merge",
                            test_files, args.dest_dir, overlay=None)

        cand_res: Dict[str, SuiteResult] = {}
        for cdir in candidate_dirs:
            cand_res[cdir.name] = run_one(
                venv_py, args.base.resolve(), work_root, f"cand__{cdir.name}",
                test_files, args.dest_dir, overlay=cdir,
            )

        ok, summary = report(base_res, merge_res, cand_res)
        if args.json_out:
            args.json_out.write_text(json.dumps(summary, indent=2))
            print(f"[json] {args.json_out}")
        if args.keep:
            print(f"\n[keep] scratch dir retained at {work_root}")
        return 0 if ok else 1
    finally:
        if not args.keep:
            shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
