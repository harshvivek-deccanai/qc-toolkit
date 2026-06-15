#!/usr/bin/env python3
"""qc_requirements.py - lightweight requirement-coverage check (advisory).

Does the test suite cover the main things the problem statement asks for? This
is a quick, ADVISORY reviewer aid - not a hard gate. It deliberately keeps the
requirement list short and high-level (the way a human reviewer would skim the
issue), rather than exhaustively decomposing every edge case.

Steps:
  1. Extract the MAIN requirements from the problem statement (concise, ~3-8).
  2. Map each to covered / partial / uncovered against the tests, crediting
     indirect coverage; sampled K times and majority-voted for stability.

Treat the output as leads for human judgement, not pass/fail. Generic across
repos; provider-agnostic via llm_client.

Usage:
    export OPENAI_API_KEY=...
    python scripts/qc_requirements.py --tests tests/test_x.py
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from llm_client import LLMConfig, LLMError, complete, extract_json, resolve_provider  # noqa: E402
from gen_candidates import changed_files, gold_diff, read_text, DEFAULT_EXCLUDES  # noqa: E402

SYSTEM = (
    "You are a pragmatic code reviewer checking whether tests cover what a task "
    "asks for. You keep requirement lists concise and high-level. You answer "
    "only in JSON."
)

GREEN, RED, YELLOW, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[1m", "\033[0m"
) if sys.stdout.isatty() else ("", "", "", "", "")


def prompt(problem: str, gold: str, test_blocks: str) -> str:
    return f"""\
Read the task, then check whether the tests cover its main requirements.

Keep the requirement list SHORT and HIGH-LEVEL - the handful of things a
reviewer would actually check (typically 3-8 items). Do NOT over-decompose or
list every edge case as its own requirement; group related behaviour together.
Skip non-behavioural asks (changelog, docs, "add tests").

For each requirement decide:
  - "covered"   : a test would fail if this behaviour were broken (indirect
                  checks count, e.g. asserting the output shape)
  - "partial"   : only part of it is checked
  - "uncovered" : nothing checks it

TASK / PROBLEM STATEMENT:
{problem}

GOLD CODE CHANGES (base -> merge), context only:
{gold}

THE TESTS:
{test_blocks}

Return ONLY JSON:
{{"requirements": [
  {{"id": "R1", "requirement": "<concise requirement>",
    "status": "covered"|"partial"|"uncovered",
    "covering_tests": ["<fn name>"], "note": "<short>"}}
]}}
"""


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Lightweight requirement-coverage check (advisory).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--tests", "-t", nargs="+", required=True, type=Path)
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge")
    p.add_argument("--problem", type=Path, default=BUNDLE_ROOT / "problem_statement.md")
    p.add_argument("--samples", type=int, default=3, help="self-consistency samples")
    p.add_argument("--provider", default="auto", choices=["auto", "anthropic", "openai"])
    p.add_argument("--model", default=None)
    p.add_argument("--base-url", default=None)
    p.add_argument("--json-out", type=Path, default=None)
    args = p.parse_args(argv)

    tests = [t.resolve() for t in args.tests]
    for t in tests:
        if not t.is_file():
            p.error(f"test file not found: {t}")
    if not args.problem.is_file():
        p.error(f"problem statement not found: {args.problem}")
    try:
        provider = resolve_provider(args.provider)
    except LLMError as e:
        p.error(str(e))
    cfg = LLMConfig(provider=args.provider, model=args.model, base_url=args.base_url)

    problem = read_text(args.problem) or ""
    files = changed_files(args.base, args.merge, list(DEFAULT_EXCLUDES))
    gold = gold_diff(args.base, args.merge, files) if files else ""
    test_blocks = "\n\n".join(f"=== {t.name} ===\n{read_text(t) or ''}" for t in tests)

    print(f"provider: {provider}   samples: {args.samples}")
    # Use the first sample's requirement list as canonical; vote status by text.
    samples: List[dict] = []
    for i in range(args.samples):
        try:
            samples.append(extract_json(complete(
                prompt(problem, gold, test_blocks), cfg,
                temperature=0.3, system=SYSTEM)))
        except LLMError as e:
            print(f"  [sample {i}] failed: {e}")
    if not samples:
        print("no samples succeeded (check API key / model / network)")
        return 2

    canonical = max(samples, key=lambda s: len(s.get("requirements", [])))
    reqs = canonical.get("requirements", [])
    if not reqs:
        print("no requirements returned")
        return 2

    # Majority-vote each requirement's status across samples, matched by text.
    def norm(t: str) -> str:
        return " ".join((t or "").lower().split())

    status_votes: Dict[str, List[str]] = {}
    tests_seen: Dict[str, List[str]] = {}
    for s in samples:
        for r in s.get("requirements", []):
            key = norm(r.get("requirement", ""))
            status_votes.setdefault(key, []).append(r.get("status", "uncovered"))
            for t in r.get("covering_tests", []) or []:
                tests_seen.setdefault(key, [])
                if t not in tests_seen[key]:
                    tests_seen[key].append(t)

    print(f"\n{BOLD}Requirement coverage{RESET}")
    print("-" * 72)
    uncovered, partial = [], []
    for r in reqs:
        key = norm(r.get("requirement", ""))
        votes = status_votes.get(key, [r.get("status", "uncovered")])
        st = Counter(votes).most_common(1)[0][0]
        color = GREEN if st == "covered" else (YELLOW if st == "partial" else RED)
        print(f"  {r.get('id', '?'):<4} [{color}{st:^9}{RESET}] {r.get('requirement','')}")
        ct = tests_seen.get(key) or r.get("covering_tests") or []
        if ct:
            print(f"        tests: {', '.join(ct)}")
        if st == "uncovered":
            uncovered.append(r)
        elif st == "partial":
            partial.append(r)
    print("-" * 72)

    n = len(reqs)
    n_cov = n - len(uncovered) - len(partial)
    print(f"{BOLD}Summary{RESET}: {n_cov}/{n} covered, "
          f"{len(partial)} partial, {len(uncovered)} uncovered")
    if uncovered:
        print(f"  {RED}review (possibly missing){RESET}:")
        for r in uncovered:
            print(f"    - {r.get('requirement','')}")

    ok = not uncovered
    print()
    print(f"{GREEN}{BOLD}OK{RESET} - all main requirements look covered (advisory)."
          if ok and not partial else
          f"{YELLOW}{BOLD}REVIEW{RESET} - skim the flagged items above (advisory).")

    if args.json_out:
        args.json_out.write_text(json.dumps(
            {"requirements": reqs,
             "uncovered": [r.get("requirement") for r in uncovered],
             "partial": [r.get("requirement") for r in partial],
             "ok": ok}, indent=2))
        print(f"[json] {args.json_out}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
