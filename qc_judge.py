#!/usr/bin/env python3
"""qc_judge.py - multi-dimension LLM-as-judge QC for agent-generated F2P tests.

Where the equivalence judge in gen_candidates.py asks one narrow question
("is this candidate behaviourally equal to gold?"), THIS judge scores the
*tests themselves* against the rubric SWE-bench Verified's human reviewers use,
automated. It is advisory (a soft gate); deterministic checks + execution remain
the hard gates.

Dimensions (each scored 1-5, with concrete evidence required):
  * relevance                - tests verify the behaviour the issue describes
  * scope_fit                - not over-specific (won't reject a valid alternative
                               fix) and not under-specific (won't accept a wrong
                               one); asserts the contract, not implementation details
  * gameability_resistance   - a lazy/degenerate change can't pass without solving
                               the task (reward-hacking resistance)
  * expected_value_correctness - asserted expected outputs are correct per the
                               spec, not merely coincidental
  * solution_independence    - a competent dev who only read the issue (not the
                               gold patch) could write a passing solution
  * clarity                  - readable names/structure

Reliability: samples the judge K times (self-consistency) and aggregates
(median scores, majority verdict). Provider-agnostic via llm_client.

Usage:
    export OPENAI_API_KEY=...   # or ANTHROPIC_API_KEY
    python scripts/qc_judge.py --tests tests/test_x.py --samples 3
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from llm_client import LLMConfig, LLMError, complete, extract_json, resolve_provider  # noqa: E402
from gen_candidates import changed_files, gold_diff, read_text, DEFAULT_EXCLUDES  # noqa: E402

DIMENSIONS = [
    "relevance", "scope_fit", "gameability_resistance",
    "expected_value_correctness", "solution_independence", "clarity",
]

JUDGE_SYSTEM = (
    "You are a rigorous test-quality reviewer for SWE-bench-style tasks. You "
    "evaluate whether a set of FAIL-TO-PASS tests fairly and correctly grade a "
    "coding task. You are skeptical, evidence-driven, and answer only in JSON."
)


def build_prompt(problem: str, gold: str, test_blocks: str) -> str:
    dims = "\n".join(f"  - {d}" for d in DIMENSIONS)
    return f"""\
Evaluate the FAIL-TO-PASS tests below. They are meant to grade a solver that
must implement the task on top of the unfixed code. Score each dimension 1-5
(5 = excellent), grounding every score in concrete evidence from the tests.

TASK / ISSUE:
{problem or "(none provided)"}

GOLD FIX (base -> merge), for reference only (the solver does NOT see this):
{gold}

THE F2P TESTS UNDER REVIEW:
{test_blocks}

DIMENSIONS:
{dims}

Also identify, concretely:
  - over_specific_assertions: assertions that would reject a DIFFERENT but
    correct implementation (exact message strings, dict/order details, private
    helpers, internal call counts, etc.). [] if none.
  - gameable_shortcuts: the cheapest WRONG change to the unfixed code that would
    still make these tests pass without truly solving the task. [] if none.
  - missing_coverage: behaviours the issue requires but the tests do not check.

Return ONLY this JSON (no prose, no fence):
{{
  "scores": {{ {", ".join(f'"{d}": <1-5>' for d in DIMENSIONS)} }},
  "overall": <1-5>,
  "verdict": "accept" | "revise" | "reject",
  "over_specific_assertions": ["..."],
  "gameable_shortcuts": ["..."],
  "missing_coverage": ["..."],
  "summary": "<2-3 sentences>"
}}
"""


def aggregate(samples: List[dict]) -> dict:
    if not samples:
        return {}
    agg_scores = {}
    for d in DIMENSIONS:
        vals = [float(s.get("scores", {}).get(d, 0) or 0) for s in samples]
        agg_scores[d] = round(statistics.median(vals), 1) if vals else 0
    overalls = [float(s.get("overall", 0) or 0) for s in samples]
    verdicts = [s.get("verdict", "revise") for s in samples]
    # union of concrete findings across samples (dedup, keep order)
    def union(key: str) -> List[str]:
        seen, out = set(), []
        for s in samples:
            for item in s.get(key, []) or []:
                if item not in seen:
                    seen.add(item); out.append(item)
        return out
    return {
        "scores": agg_scores,
        "overall_median": round(statistics.median(overalls), 1) if overalls else 0,
        "verdict_majority": Counter(verdicts).most_common(1)[0][0],
        "verdict_votes": dict(Counter(verdicts)),
        "over_specific_assertions": union("over_specific_assertions"),
        "gameable_shortcuts": union("gameable_shortcuts"),
        "missing_coverage": union("missing_coverage"),
        "summaries": [s.get("summary", "") for s in samples],
    }


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Multi-dimension LLM-judge QC for F2P tests (self-consistency).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--tests", "-t", nargs="+", required=True, type=Path)
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge")
    p.add_argument("--problem", type=Path, default=BUNDLE_ROOT / "problem_statement.md")
    p.add_argument("--samples", type=int, default=3, help="self-consistency samples")
    p.add_argument("--provider", default="auto", choices=["auto", "anthropic", "openai"])
    p.add_argument("--model", default=None)
    p.add_argument("--base-url", default=None)
    p.add_argument("--temperature", type=float, default=0.3)
    p.add_argument("--accept-threshold", type=float, default=4.0,
                   help="min median overall to PASS the soft gate")
    p.add_argument("--json-out", type=Path, default=None)
    args = p.parse_args(argv)

    tests = [t.resolve() for t in args.tests]
    for t in tests:
        if not t.is_file():
            p.error(f"test file not found: {t}")
    try:
        provider = resolve_provider(args.provider)
    except LLMError as e:
        p.error(str(e))
    cfg = LLMConfig(provider=args.provider, model=args.model, base_url=args.base_url)

    problem = read_text(args.problem) if args.problem.is_file() else ""
    files = changed_files(args.base, args.merge, list(DEFAULT_EXCLUDES))
    gold = gold_diff(args.base, args.merge, files) if files else ""
    test_blocks = "\n\n".join(
        f"=== {t.name} ===\n{read_text(t) or ''}" for t in tests)

    prompt = build_prompt(problem, gold, test_blocks)
    samples: List[dict] = []
    print(f"provider: {provider}   samples: {args.samples}")
    for i in range(args.samples):
        try:
            reply = complete(prompt, cfg, temperature=args.temperature,
                             system=JUDGE_SYSTEM)
            samples.append(extract_json(reply))
            print(f"  [sample {i}] verdict={samples[-1].get('verdict')} "
                  f"overall={samples[-1].get('overall')}")
        except LLMError as e:
            print(f"  [sample {i}] failed: {e}")

    if not samples:
        print("no judge samples succeeded (check API key / model / network)")
        return 2

    agg = aggregate(samples)
    print("\nAggregate (median scores):")
    for d in DIMENSIONS:
        print(f"  {d:<28} {agg['scores'][d]}")
    print(f"  {'OVERALL (median)':<28} {agg['overall_median']}")
    print(f"  verdict (majority)         : {agg['verdict_majority']}  "
          f"{agg['verdict_votes']}")
    if agg["over_specific_assertions"]:
        print("\n  over-specific assertions:")
        for s in agg["over_specific_assertions"]:
            print(f"    - {s}")
    if agg["gameable_shortcuts"]:
        print("\n  gameable shortcuts:")
        for s in agg["gameable_shortcuts"]:
            print(f"    - {s}")
    if agg["missing_coverage"]:
        print("\n  missing coverage:")
        for s in agg["missing_coverage"]:
            print(f"    - {s}")

    soft_ok = (agg["overall_median"] >= args.accept_threshold
               and agg["verdict_majority"] != "reject")
    print(f"\nSOFT GATE: {'PASS' if soft_ok else 'REVIEW'} "
          f"(threshold overall>={args.accept_threshold})")

    if args.json_out:
        args.json_out.write_text(json.dumps(
            {"aggregate": agg, "samples": samples, "soft_ok": soft_ok}, indent=2))
        print(f"[json] {args.json_out}")
    return 0 if soft_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
