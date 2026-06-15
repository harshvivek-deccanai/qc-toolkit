#!/usr/bin/env python3
"""gen_candidates.py - generate alternative *correct* implementations of a fix.

Pipeline position
-----------------
This is the generator that feeds ``robustness_check.py``. For one task bundle
(``base/`` + ``merge/``) it:

  1. Diffs ``base`` -> ``merge`` to find the files the gold fix touched.
  2. Asks an LLM to produce N *semantics-preserving refactors* of those files
     (vary internal structure; never change observable behavior / public API).
  3. Writes each refactor as an overlay candidate under ``--out``.
  4. Runs an LLM *equivalence judge* (gold diff vs candidate diff), then a
     second *adversarial verify judge* that tries to find a concrete diverging
     input; a candidate counts as equivalent only if the judge says yes AND the
     verifier finds no divergence.
  5. If the verifier finds a divergence, it feeds that concrete insight (the
     diverging input + expected gold behaviour) back to the generator to REPAIR
     the candidate, then re-judges/re-verifies (up to ``--repair-attempts``
     times). Verdicts are recorded per candidate in ``manifest.json``. With
     ``--strict``, candidates still non-equivalent after repair are quarantined.
     Disable the second pass with ``--no-verify`` and repair with
     ``--repair-attempts 0``.

It is fully generic across the 50 task repos (same ``/base /merge /tests``
template) and language-agnostic: it only relies on file diffs, never on repo
specifics. Stdlib only; LLM access via the provider-agnostic ``llm_client``.

Usage
-----
    # auto-detect provider from env (ANTHROPIC_API_KEY / OPENAI_API_KEY)
    python scripts/gen_candidates.py --n 6

    # explicit, against any bundle
    python scripts/gen_candidates.py \
        --base /repos/foo/base --merge /repos/foo/merge \
        --out  /repos/foo/candidates --n 8 \
        --provider openai --model gpt-4o

Then probe the generated candidates:

    python scripts/robustness_check.py \
        --candidates-dir /repos/foo/candidates \
        --tests /repos/foo/tests/test_x.py
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import json
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from llm_client import LLMConfig, LLMError, complete, extract_json, resolve_provider  # noqa: E402

DEFAULT_EXCLUDES = [
    "*.md", "*.rst", "CHANGELOG*", "LICENSE*", "*.lock", "*.cfg",
    ".DS_Store", "*.png", "*.jpg", "*.gif", "*.ico", "*.pdf",
    "docs/*", "**/__pycache__/*", "*.pyc",
]

GEN_SYSTEM = (
    "You are a meticulous senior engineer. You rewrite code so it is "
    "behaviourally identical but structurally different. You never change "
    "observable behaviour, public signatures, return values, raised "
    "exceptions, or emitted warnings."
)

JUDGE_SYSTEM = (
    "You are a strict code reviewer judging whether two patches are "
    "behaviourally equivalent. You answer only in JSON."
)

VERIFY_SYSTEM = (
    "You are an adversarial verifier. Another reviewer claims two patches are "
    "behaviourally equivalent; your job is to DISPROVE that by finding a "
    "concrete input where their observable behaviour differs. You are skeptical "
    "and precise. You answer only in JSON."
)


# --------------------------------------------------------------------------- #
# Diffing base -> merge
# --------------------------------------------------------------------------- #
def is_excluded(rel: str, excludes: List[str]) -> bool:
    return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat)
               for pat in excludes)


def read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None  # binary or unreadable -> skip


def changed_files(base: Path, merge: Path, excludes: List[str]) -> List[str]:
    """Return repo-relative paths that differ (added or modified) in merge."""
    changed: List[str] = []
    for mf in sorted(merge.rglob("*")):
        if not mf.is_file():
            continue
        rel = str(mf.relative_to(merge))
        if is_excluded(rel, excludes):
            continue
        if "/.git/" in f"/{rel}" or rel.startswith(".git/"):
            continue
        merge_text = read_text(mf)
        if merge_text is None:
            continue
        bf = base / rel
        base_text = read_text(bf) if bf.is_file() else None
        if base_text != merge_text:
            changed.append(rel)
    return changed


def unified(a: str, b: str, path: str, a_label: str, b_label: str) -> str:
    return "".join(difflib.unified_diff(
        a.splitlines(keepends=True), b.splitlines(keepends=True),
        fromfile=f"{a_label}/{path}", tofile=f"{b_label}/{path}",
    ))


def gold_diff(base: Path, merge: Path, files: List[str]) -> str:
    chunks = []
    for rel in files:
        a = read_text(base / rel) or ""
        b = read_text(merge / rel) or ""
        chunks.append(unified(a, b, rel, "base", "merge"))
    return "\n".join(chunks)


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #
def build_gen_prompt(problem: str, files: List[str], merge: Path,
                     gold: str, variant_hint: str) -> str:
    file_blocks = []
    for rel in files:
        content = read_text(merge / rel) or ""
        file_blocks.append(
            f"=== FILE: {rel} ===\n{content}\n=== END FILE: {rel} ==="
        )
    files_joined = "\n\n".join(file_blocks)
    return f"""\
We are quality-checking auto-generated FAIL-TO-PASS tests for a coding task.
The reference ("gold") fix is shown below. We need an ALTERNATIVE correct
implementation that solves the SAME task a DIFFERENT way, to confirm the tests
accept any valid solution (not just the gold one).

TASK / PROBLEM STATEMENT:
{problem or "(none provided)"}

GOLD FIX (base -> merge), for context:
{gold}

CURRENT (merge / gold) VERSIONS OF THE CHANGED FILES:
{files_joined}

YOUR JOB:
Rewrite the changed file(s) so they are BEHAVIOURALLY IDENTICAL to the gold
version but structurally different. {variant_hint}

HARD RULES (violating any makes the candidate useless):
- Preserve every public function/class/method name, parameter name, parameter
  order, and default value EXACTLY.
- Preserve all return values, raised exceptions, and emitted warnings
  (same types/categories, same conditions). Message text MAY differ.
- Do not change behaviour for any input, including edge cases / None.
- Only change the files listed above; output their FULL new contents.

OUTPUT FORMAT:
Return ONLY a JSON object (no prose, no markdown fence):
{{"files": {{"<repo/relative/path>": "<full new file contents>", ...}}}}
"""


def build_judge_prompt(problem: str, gold: str, cand: str) -> str:
    return f"""\
Decide whether a CANDIDATE patch is behaviourally equivalent to the GOLD patch
for the same task. Equivalent means: for every possible input, identical
observable behaviour - same return values, same raised exceptions, same emitted
warnings (categories + conditions), same public API. Internal structure, naming
of locals, and warning *message text* may differ.

TASK:
{problem or "(none provided)"}

GOLD PATCH (base -> merge):
{gold}

CANDIDATE PATCH (merge -> candidate):
{cand}

Answer ONLY with JSON:
{{"equivalent": true|false, "confidence": 0.0-1.0, "reason": "<one sentence>"}}
"""


def build_verify_prompt(problem: str, gold: str, cand: str) -> str:
    return f"""\
A first reviewer claimed the CANDIDATE patch is behaviourally EQUIVALENT to the
GOLD patch. Your job is to DISPROVE that: find ONE concrete input for which the
OBSERVABLE behaviour genuinely differs.

What COUNTS as a divergence (observable behaviour):
- a different return value or output structure
- a different raised exception TYPE, or one version raises/crashes while the
  other does not
- a warning emitted under a different CONDITION, or a different warning CATEGORY
  (e.g. FutureWarning vs UserWarning), or one warns while the other does not
- a different public API (names, parameters, order, defaults)

What does NOT count (allowed refactoring - do NOT report these):
- different warning/error MESSAGE TEXT (only the category + condition matter)
- different internal/local variable names or helper function names
- different but equivalent idioms, control-flow shape, or dict/literal ordering
- comments, formatting, whitespace

Look ESPECIALLY hard for subtle, easy-to-miss REAL divergences introduced by the
refactor:
- operator-precedence changes from added/removed parentheses
  (e.g. `a and b or c` is NOT `a and (b or c)`)
- off-by-one / slicing differences (e.g. name[:6] vs name[:7], <= vs <)
- short-circuit, None, empty, zero, or boundary inputs that now crash or skip a
  branch (e.g. calling a string method on None)
- changed default values, dropped edge-case handling, swapped/renamed fields
- a warning now emitted (or suppressed) under a different condition

TASK:
{problem or "(none provided)"}

GOLD PATCH (base -> merge):
{gold}

CANDIDATE PATCH (merge -> candidate):
{cand}

Trace the specific input through BOTH versions before answering. If the only
differences are message text / naming / structure (the allowed list above),
report divergence_found=false. Only report divergence_found=true for a genuine
OBSERVABLE behaviour difference, with the exact input and both behaviours.

Answer ONLY with JSON:
{{"divergence_found": true|false, "input": "<concrete input, or n/a>",
  "gold_behavior": "<short>", "candidate_behavior": "<short>",
  "confidence": 0.0-1.0}}
"""


def files_blocks(files: Dict[str, str]) -> str:
    return "\n\n".join(
        f"=== FILE: {rel} ===\n{content}\n=== END FILE: {rel} ==="
        for rel, content in files.items()
    )


def build_repair_prompt(problem: str, gold: str, current: Dict[str, str],
                        divergence: dict) -> str:
    return f"""\
A candidate refactor of the gold fix is ALMOST correct, but a verifier found
exactly ONE behavioural divergence from the gold version. Fix ONLY that
divergence so the candidate becomes behaviourally IDENTICAL to gold for every
input, while keeping it a valid refactor (different internal structure, same
observable behaviour).

DIVERGENCE THE VERIFIER FOUND (this is what you must fix):
- input            : {divergence.get('input')}
- GOLD behaviour   : {divergence.get('gold_behavior')}   <- correct, match this
- CANDIDATE (WRONG): {divergence.get('candidate_behavior')}

TASK / PROBLEM STATEMENT:
{problem or "(none provided)"}

GOLD FIX (base -> merge), the behaviour to match exactly:
{gold}

CURRENT CANDIDATE FILES (fix these):
{files_blocks(current)}

HARD RULES (unchanged):
- Preserve every public function/class/method name, parameter name, parameter
  order, and default value EXACTLY.
- Preserve all return values, raised exceptions, and emitted warnings
  (same types/categories, same conditions). Message text MAY differ.
- Do not change behaviour for ANY input, including edge cases / None / empty.
- Keep the refactor structurally different from gold; only correct the divergence.
- Output the FULL new contents of every file.

OUTPUT FORMAT:
Return ONLY a JSON object (no prose, no markdown fence):
{{"files": {{"<repo/relative/path>": "<full new file contents>", ...}}}}
"""


def judge_and_verify(cfg: "LLMConfig", problem: str, gold: str, cand: str,
                     do_verify: bool) -> Tuple[bool, dict, Optional[dict]]:
    """Return (equivalent_final, judge_verdict, verify_verdict_or_None)."""
    jreply = complete(build_judge_prompt(problem, gold, cand), cfg,
                      temperature=0.0, system=JUDGE_SYSTEM)
    verdict = extract_json(jreply)
    equiv = bool(verdict.get("equivalent"))
    print(f"  [judge] equivalent={equiv} "
          f"(conf={verdict.get('confidence')}): {verdict.get('reason')}")
    vv: Optional[dict] = None
    if equiv and do_verify:
        vreply = complete(build_verify_prompt(problem, gold, cand), cfg,
                          temperature=0.0, system=VERIFY_SYSTEM)
        vv = extract_json(vreply)
        if bool(vv.get("divergence_found")):
            equiv = False
            print(f"  [verify] DIVERGENCE on input {vv.get('input')!r}: "
                  f"gold={vv.get('gold_behavior')!r} vs "
                  f"candidate={vv.get('candidate_behavior')!r}")
        else:
            print(f"  [verify] no divergence found "
                  f"(conf={vv.get('confidence')}) - confirmed equivalent")
    return equiv, verdict, vv


# --------------------------------------------------------------------------- #
# Generation + judging
# --------------------------------------------------------------------------- #
VARIANT_HINTS = [
    "Inline any small helper functions and use different but equivalent idioms.",
    "Extract helpers, use a dict()/constructor style, and reorder independent statements.",
    "Use a different control-flow shape (guard clauses, comprehensions, or loops).",
    "Reorder dict/collection literals and rename internal locals.",
    "Prefer early returns and combine/split conditionals differently.",
    "Use the standard library differently (e.g. regex vs str methods) where equivalent.",
]


def write_overlay(out_dir: Path, name: str, files: Dict[str, str]) -> List[str]:
    cdir = out_dir / name
    if cdir.exists():
        shutil.rmtree(cdir)
    written = []
    for rel, content in files.items():
        rel = rel.lstrip("/")
        dst = cdir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        written.append(rel)
    return written


def candidate_diff(merge: Path, files: Dict[str, str]) -> str:
    chunks = []
    for rel, content in files.items():
        a = read_text(merge / rel) or ""
        chunks.append(unified(a, content, rel, "merge", "candidate"))
    return "\n".join(chunks)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Generate alternative-correct implementation candidates for a "
                    "base/merge task and judge their equivalence to the gold fix.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--base", type=Path, default=BUNDLE_ROOT / "base")
    p.add_argument("--merge", type=Path, default=BUNDLE_ROOT / "merge")
    p.add_argument("--out", type=Path, default=HERE / "candidates",
                   help="Output directory of candidate overlays.")
    p.add_argument("--problem", type=Path, default=BUNDLE_ROOT / "problem_statement.md",
                   help="Optional problem statement for extra context.")
    p.add_argument("--n", type=int, default=6, help="Number of candidates to generate.")
    p.add_argument("--exclude", nargs="*", default=DEFAULT_EXCLUDES,
                   help="Glob(s) of changed files to ignore (docs/changelogs/etc.).")
    p.add_argument("--provider", default="auto", choices=["auto", "anthropic", "openai"])
    p.add_argument("--model", default=None, help="Override model (else provider default / LLM_MODEL).")
    p.add_argument("--base-url", default=None, help="Override API base URL (Azure/vLLM/OpenRouter).")
    p.add_argument("--temperature", type=float, default=0.7)
    p.add_argument("--strict", action="store_true",
                   help="Quarantine candidates the judge deems non-equivalent.")
    p.add_argument("--no-judge", action="store_true",
                   help="Skip the equivalence judge (generate only).")
    p.add_argument("--no-verify", action="store_true",
                   help="Skip the adversarial verify pass (second-opinion judge).")
    p.add_argument("--repair-attempts", type=int, default=1,
                   help="Times to feed a verifier-found divergence back to the "
                        "generator to repair the candidate (0 disables).")
    p.add_argument("--fresh", action="store_true",
                   help="Wipe --out before generating.")
    args = p.parse_args(argv)

    for label, d in (("base", args.base), ("merge", args.merge)):
        if not Path(d).is_dir():
            p.error(f"--{label} directory not found: {d}")

    try:
        provider = resolve_provider(args.provider)
    except LLMError as e:
        p.error(str(e))
    cfg = LLMConfig(provider=args.provider, model=args.model, base_url=args.base_url)

    problem = read_text(args.problem) if args.problem and args.problem.is_file() else ""
    files = changed_files(args.base, args.merge, args.exclude)
    if not files:
        p.error("no changed (non-excluded) files between base and merge - "
                "nothing to refactor. Check --exclude.")

    print(f"provider     : {provider}")
    print(f"changed files: {', '.join(files)}")
    print(f"candidates   : {args.n}  -> {args.out}")

    gold = gold_diff(args.base, args.merge, files)
    if args.fresh and args.out.exists():
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True, exist_ok=True)

    manifest: List[dict] = []
    rejected_dir = args.out / "_rejected"

    for i in range(args.n):
        name = f"gen_{i:02d}"
        hint = VARIANT_HINTS[i % len(VARIANT_HINTS)]
        temp = round(min(0.95, args.temperature + 0.05 * i), 2)
        print(f"\n[gen] {name} (temp={temp}) ...")
        try:
            prompt = build_gen_prompt(problem, files, args.merge, gold, hint)
            reply = complete(prompt, cfg, temperature=temp, system=GEN_SYSTEM)
            obj = extract_json(reply)
            gen_files = obj.get("files") or {}
            if not gen_files:
                raise LLMError("model returned no files")
        except LLMError as e:
            print(f"  [skip] generation failed: {e}")
            manifest.append({"name": name, "status": "gen_failed", "error": str(e)})
            continue

        written = write_overlay(args.out, name, gen_files)
        print(f"  wrote overlay: {', '.join(written)}")

        entry = {"name": name, "status": "generated", "files": written,
                 "temperature": temp}

        if not args.no_judge:
            try:
                equiv = True
                # judge -> verify -> (repair using the verifier's insight)* loop
                for attempt in range(args.repair_attempts + 1):
                    cand = candidate_diff(args.merge, gen_files)
                    equiv, verdict, vv = judge_and_verify(
                        cfg, problem, gold, cand, do_verify=not args.no_verify)
                    entry["judge"] = verdict
                    if vv is not None:
                        entry["verify"] = vv

                    if equiv or attempt >= args.repair_attempts:
                        break
                    # Only repair when the verifier handed us a concrete divergence.
                    if not (vv and vv.get("divergence_found")):
                        break

                    print(f"  [repair {attempt + 1}/{args.repair_attempts}] "
                          f"fixing divergence on input {vv.get('input')!r} ...")
                    rprompt = build_repair_prompt(problem, gold, gen_files, vv)
                    robj = extract_json(complete(rprompt, cfg, temperature=0.2,
                                                 system=GEN_SYSTEM))
                    fixed = robj.get("files") or {}
                    if not fixed:
                        print("  [repair] model returned no files - keeping prior version")
                        break
                    gen_files = fixed
                    written = write_overlay(args.out, name, gen_files)
                    entry["files"] = written
                    entry["repaired"] = entry.get("repaired", 0) + 1
                    print(f"  rewrote overlay: {', '.join(written)}")

                entry["equivalent_final"] = equiv
                if not equiv and args.strict:
                    rejected_dir.mkdir(parents=True, exist_ok=True)
                    if (rejected_dir / name).exists():
                        shutil.rmtree(rejected_dir / name)
                    shutil.move(str(args.out / name), str(rejected_dir / name))
                    entry["status"] = "quarantined_non_equivalent"
                    print(f"  [strict] quarantined -> {rejected_dir / name}")
            except LLMError as e:
                print(f"  [warn] judge/verify/repair failed: {e}")
                entry["judge"] = {"error": str(e)}

        manifest.append(entry)

    (args.out / "manifest.json").write_text(
        json.dumps({"changed_files": files, "candidates": manifest}, indent=2),
        encoding="utf-8",
    )
    usable = [m for m in manifest if m["status"] == "generated"]
    print(f"\nDone. {len(usable)} usable candidate(s) in {args.out}")
    print(f"Manifest: {args.out / 'manifest.json'}")
    print("Next: python scripts/robustness_check.py --candidates-dir "
          f"{args.out} --tests <your F2P test file>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
