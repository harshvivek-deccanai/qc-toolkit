#!/usr/bin/env python3
"""qc_all.py - run the full QC stack on ONE task bundle and print a scorecard.

Runs every tier in order and prints a single consolidated summary at the end:

  Tier 1  fail@base / pass@merge        (run_f2p_validation.py)   [hard]
  Tier 2  deterministic gates           (qc_deterministic.py)     [hard]
  Tier 3  robustness (alt-correct pass) (gen_candidates+robustness)[hard]
  Tier 4  LLM rubric                    (qc_judge.py)             [soft]
  Tier 5  requirement coverage          (qc_requirements.py)      [soft]

Execution tiers (1, 2) need only python3. The LLM tiers (3 generation, 4, 5)
run when an API key is present (OPENAI_API_KEY / ANTHROPIC_API_KEY); otherwise
they're skipped and clearly marked. Generated candidates and per-tier
logs/JSON are written under <bundle>/qc_artifacts/.

Exit code: 0 iff every HARD tier that ran passed. Soft tiers never block.

Usage:
    export OPENAI_API_KEY=...           # optional, enables LLM tiers
    python scripts/qc_all.py --tests tests/test_x.py
    python scripts/qc_all.py --tests tests/test_x.py --no-llm    # exec tiers only
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from llm_client import LLMError, resolve_provider  # noqa: E402

GREEN, RED, YELLOW, CYAN, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[36m", "\033[1m", "\033[0m"
) if sys.stdout.isatty() else ("", "", "", "", "", "")

PASS, FAIL, OK, REVIEW, SKIP, ERROR = "PASS", "FAIL", "OK", "REVIEW", "SKIP", "ERROR"


@dataclass
class Result:
    tier: str
    name: str
    kind: str       # "hard" | "soft"
    status: str
    detail: str = ""
    data: Dict = field(default_factory=dict)
    findings: List[str] = field(default_factory=list)


def run(cmd: List[str], log: Path) -> subprocess.CompletedProcess:
    log.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    log.write_text((proc.stdout or "") + (proc.stderr or ""))
    return proc


def load_json(p: Path) -> Optional[dict]:
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Run the full QC stack on one bundle and summarise.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--tests", "-t", nargs="+", required=True, type=Path)
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge")
    p.add_argument("--problem", type=Path, default=BUNDLE_ROOT / "problem_statement.md")
    p.add_argument("--dest-dir", default="tests")
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--pytest-spec", default="pytest>=7,<8")
    p.add_argument("--provider", default="auto", choices=["auto", "anthropic", "openai"])
    p.add_argument("--model", default=None)
    p.add_argument("--base-url", default=None)
    p.add_argument("--samples", type=int, default=3)
    p.add_argument("--n", type=int, default=3, help="candidates to generate")
    p.add_argument("--runs", type=int, default=3, help="flakiness repetitions")
    p.add_argument("--no-llm", action="store_true", help="skip all LLM tiers")
    p.add_argument("--no-gen", action="store_true",
                   help="don't generate candidates; reuse existing dirs")
    p.add_argument("--artifacts-dir", type=Path, default=None)
    p.add_argument("--json-out", type=Path, default=None)
    args = p.parse_args(argv)

    tests = [t.resolve() for t in args.tests]
    for t in tests:
        if not t.is_file():
            p.error(f"test file not found: {t}")
    tests_args = [str(t) for t in tests]
    art = (args.artifacts_dir or (args.base.resolve().parent / "qc_artifacts"))
    art.mkdir(parents=True, exist_ok=True)

    # LLM availability
    llm = False
    if not args.no_llm:
        try:
            resolve_provider(args.provider)
            llm = True
        except LLMError:
            llm = False

    common = ["--base", str(args.base), "--merge", str(args.merge)]
    llm_args = (["--provider", args.provider]
                + (["--model", args.model] if args.model else [])
                + (["--base-url", args.base_url] if args.base_url else []))

    results: List[Result] = []
    print(f"{BOLD}Running QC stack{RESET}  (artifacts -> {art}; "
          f"LLM tiers: {'on' if llm else 'OFF'})\n")

    # ---- Tier 1: fail@base / pass@merge ---------------------------------- #
    print(f"{CYAN}[1/5]{RESET} fail@base / pass@merge ...")
    pr = run([args.python, str(HERE / "run_f2p_validation.py"), "--tests",
              *tests_args, *common, "--dest-dir", args.dest_dir,
              "--python", args.python, "--pytest-spec", args.pytest_spec],
             art / "tier1_f2p.txt")
    m = re.search(r"F2P .*?:\s*(\d+)", pr.stdout or "")
    t1 = Result("1", "fail@base / pass@merge", "hard",
                PASS if pr.returncode == 0 else FAIL,
                f"{m.group(1)} F2P tests" if m else "")
    if t1.status == FAIL:
        for ln in (pr.stdout or "").splitlines():
            if "must" in ln or "offending" in ln or "no single test" in ln:
                t1.findings.append(ln.strip(" -"))
    else:
        f2p_names = [ln.split()[0] for ln in (pr.stdout or "").splitlines()
                     if "F2P (good)" in ln and ln.split()]
        if f2p_names:
            t1.findings.append(f"{len(f2p_names)} F2P test(s): " + ", ".join(f2p_names))
    results.append(t1)

    # ---- Tier 2: deterministic gates ------------------------------------- #
    print(f"{CYAN}[2/5]{RESET} deterministic gates ...")
    det_json = art / "tier2_deterministic.json"
    pr = run([args.python, str(HERE / "qc_deterministic.py"), "--tests", *tests_args,
              *common, "--dest-dir", args.dest_dir, "--python", args.python,
              "--pytest-spec", args.pytest_spec, "--runs", str(args.runs),
              "--json-out", str(det_json)], art / "tier2_deterministic.txt")
    d = load_json(det_json) or {}
    checks = d.get("checks", [])
    failed = [c["name"] for c in checks if not c.get("ok")]
    t2 = Result("2", "deterministic gates", "hard",
                PASS if pr.returncode == 0 else FAIL,
                f"{len(checks) - len(failed)}/{len(checks)} gates"
                if checks else ("all gates" if not failed else ""),
                data=d)
    t2.findings = [f"[{'x' if c.get('ok') else 'FAIL'}] {c.get('name')}: {c.get('detail','')}"
                   for c in checks]
    results.append(t2)

    # ---- Tier 3: robustness (needs candidates) --------------------------- #
    print(f"{CYAN}[3/5]{RESET} robustness (alternative-correct) ...")
    cand_dir = art / "candidates"
    if llm and not args.no_gen:
        run([args.python, str(HERE / "gen_candidates.py"), *common, "--out",
             str(cand_dir), "--n", str(args.n), "--problem", str(args.problem),
             "--strict", "--fresh", *llm_args], art / "tier3_gen.txt")
    if any(cand_dir.glob("*/")) if cand_dir.exists() else False:
        rob_json = art / "tier3_robustness.json"
        pr = run([args.python, str(HERE / "robustness_check.py"), "--tests", *tests_args,
                  *common, "--candidates-dir", str(cand_dir), "--dest-dir", args.dest_dir,
                  "--python", args.python, "--pytest-spec", args.pytest_spec,
                  "--json-out", str(rob_json)], art / "tier3_robustness.txt")
        r = load_json(rob_json) or {}
        t3 = Result("3", "robustness (alt-correct)", "hard",
                    PASS if pr.returncode == 0 else FAIL,
                    f"{r.get('fully_robust','?')}/{r.get('candidates','?')} "
                    "candidates robust", data=r)
        ncand, nrob = r.get("candidates", "?"), r.get("fully_robust", "?")
        t3.findings.append(f"probed {ncand} alternative-correct candidate(s); "
                           f"{nrob} fully robust (--n to change count)")
        cpr = r.get("cell_pass_rate")
        if cpr is not None:
            t3.findings.append(f"cell pass-rate {cpr:.0%} across all (test x candidate) probes")
        for nid, names in (r.get("over_specific") or {}).items():
            t3.findings.append(f"OVER-SPECIFIC: {nid} fails on equivalent candidate(s): "
                               + ", ".join(names))
        results.append(t3)
    else:
        results.append(Result("3", "robustness (alt-correct)", "hard", SKIP,
                              "no candidates (needs API key or --no-gen with overlays)"))

    # ---- Tier 4: LLM rubric (soft) --------------------------------------- #
    print(f"{CYAN}[4/5]{RESET} LLM rubric ...")
    if llm:
        judge_json = art / "tier4_judge.json"
        pr = run([args.python, str(HERE / "qc_judge.py"), "--tests", *tests_args,
                  *common, "--samples", str(args.samples), "--json-out",
                  str(judge_json), *llm_args], art / "tier4_judge.txt")
        j = (load_json(judge_json) or {}).get("aggregate", {})
        t4 = Result("4", "LLM rubric", "soft",
                    OK if pr.returncode == 0 else REVIEW,
                    f"overall {j.get('overall_median','?')}/5, "
                    f"{j.get('verdict_majority','?')}", data=j)
        sc = j.get("scores", {})
        if sc:
            t4.findings.append("dimensions: "
                               + ", ".join(f"{k}={v}" for k, v in sc.items()))
        for key, lbl in (("over_specific_assertions", "over-specific assertion"),
                         ("gameable_shortcuts", "gameable shortcut"),
                         ("missing_coverage", "missing coverage")):
            for item in (j.get(key) or []):
                t4.findings.append(f"{lbl}: {item}")
        results.append(t4)
    else:
        results.append(Result("4", "LLM rubric", "soft", SKIP, "no API key"))

    # ---- Tier 5: requirement coverage (soft) ----------------------------- #
    print(f"{CYAN}[5/5]{RESET} requirement coverage ...")
    if llm and args.problem.is_file():
        req_json = art / "tier5_requirements.json"
        pr = run([args.python, str(HERE / "qc_requirements.py"), "--tests", *tests_args,
                  *common, "--problem", str(args.problem), "--samples", str(args.samples),
                  "--json-out", str(req_json), *llm_args], art / "tier5_requirements.txt")
        rq = load_json(req_json) or {}
        reqs = rq.get("requirements", [])
        nun = len(rq.get("uncovered", []))
        npart = len(rq.get("partial", []))
        tot = len(reqs)
        gaps = nun + npart
        t5 = Result("5", "requirement coverage", "soft",
                    OK if pr.returncode == 0 else REVIEW,
                    f"{tot - gaps}/{tot} covered"
                    + (f"; {gaps} to review" if gaps else ""), data=rq)
        for r in reqs:
            st = r.get("status", "?")
            t5.findings.append(f"[{st.upper()}] {r.get('requirement','')}")
        results.append(t5)
    else:
        results.append(Result("5", "requirement coverage", "soft", SKIP,
                              "no API key" if not llm else "no problem_statement.md"))

    # ---- Scorecard ------------------------------------------------------- #
    def color_for(st: str) -> str:
        return {PASS: GREEN, OK: GREEN, FAIL: RED, REVIEW: YELLOW,
                SKIP: YELLOW, ERROR: RED}.get(st, "")

    print(f"\n{BOLD}{'='*68}{RESET}")
    print(f"{BOLD}QC SUMMARY{RESET}  ({args.base.resolve().parent.name})")
    print(f"{BOLD}{'='*68}{RESET}")
    print(f"  {'Tier':<5} {'Check':<26} {'Kind':<5} {'Result':<8} Detail")
    print(f"  {'-'*64}")
    for r in results:
        c = color_for(r.status)
        print(f"  {r.tier:<5} {r.name:<26} {r.kind:<5} "
              f"{c}{r.status:<8}{RESET} {r.detail}")
    print(f"  {'-'*64}")

    # Per-tier detail for EVERY tier (findings worth a reviewer's eye)
    print(f"\n  {BOLD}DETAILS{RESET}")
    for r in results:
        c = color_for(r.status)
        print(f"  {BOLD}Tier {r.tier} - {r.name}{RESET} [{c}{r.status}{RESET}]")
        lines = list(r.findings)
        if not lines:
            if r.status == SKIP:
                lines = [f"skipped - {r.detail}"]
            elif r.detail:
                lines = [r.detail]
            else:
                lines = ["ok - nothing flagged"]
        for f in lines:
            bullet = (f"{RED}!{RESET}" if f[:4].isupper()
                      and ("FAIL" in f or "SURVIVED" in f or "OVER-SPECIFIC" in f
                           or "UNCOVERED" in f or "PARTIAL" in f) else "-")
            print(f"      {bullet} {f}")
    print(f"  {'-'*64}")

    hard = [r for r in results if r.kind == "hard"]
    hard_fail = [r for r in hard if r.status == FAIL]
    hard_skip = [r for r in hard if r.status == SKIP]
    soft_review = [r for r in results if r.kind == "soft" and r.status == REVIEW]

    if hard_fail:
        verdict = f"{RED}{BOLD}NEEDS WORK{RESET} - hard gate(s) failed: " \
                  + ", ".join(r.tier for r in hard_fail)
    elif hard_skip:
        verdict = f"{YELLOW}{BOLD}PARTIAL{RESET} - hard gates passed but " \
                  f"{len(hard_skip)} skipped: " + ", ".join(r.tier for r in hard_skip)
    else:
        verdict = f"{GREEN}{BOLD}READY{RESET} - all hard gates passed"
    if soft_review:
        verdict += f"  ({YELLOW}soft review: " + ", ".join(r.tier for r in soft_review) + RESET + ")"
    print(f"  {verdict}")
    print(f"  artifacts: {art}")
    print(f"{BOLD}{'='*68}{RESET}")

    if args.json_out:
        args.json_out.write_text(json.dumps(
            {"results": [r.__dict__ for r in results],
             "hard_failed": [r.tier for r in hard_fail],
             "hard_skipped": [r.tier for r in hard_skip],
             "soft_review": [r.tier for r in soft_review]}, indent=2))

    return 1 if hard_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
