# F2P Test QC — Annotator Rubric & Metrics Guide

This guide explains **what each QC check measures, why it
matters, how it is scored, and how to act on the result**. It is meant for
annotators/reviewers signing off on agent-generated **FAIL-TO-PASS (F2P)** tests.

---

## 1. Background: what these tests are for

Each task bundle has three folders:

| Folder | What it is | Shared with solver? |
|---|---|---|
| `base/` | the repo **before** the fix (buggy / missing feature) | yes — the solver works here |
| `merge/` | the repo **after** the gold fix (the correct reference) | **no** — gold oracle, never shared |
| `tests/` | the agent-generated F2P tests we are grading | — |

A **FAIL-TO-PASS (F2P) test** is a test that:
- **FAILS** on `base/` (proving the bug/missing feature exists), and
- **PASSES** on `merge/` (proving the gold fix resolves it).

These tests are the *grader* for a coding task: a solver's patch is judged
correct if it makes the F2P tests pass. So a bad test set means we grade solvers
incorrectly — we might **accept wrong fixes** or **reject correct ones**. QC
exists to catch that before the task ships.

---

## 2. How to run it & read the verdict

```bash
export OPENAI_API_KEY=...      # enables the LLM tiers (3, 4, 5)
python scripts/qc_all.py --tests tests/<the_test_file>.py
```

It prints a **scorecard** (one line per tier) and a **DETAILS** block (the
specific findings). 
---

## 3. The tiers

| Tier | Name | Kind | One-line question |
|---|---|---|---|
| 1 | fail@base / pass@merge | hard | Do the tests actually fail on the bug and pass on the fix? |
| 2 | deterministic gates | hard | Are the tests sane, stable, on-target, and not cheating? |
| 3 | robustness | hard | Do the tests accept *any* correct fix (not just the gold one)? |
| 4 | LLM rubric | soft | Quality review across 6 dimensions (relevance, scope, etc.) |
| 5 | requirement coverage | soft | Is every part of the task description tested? |

Tiers 1–3 are **execution-based ground truth** (we actually run code). Tiers
4–5 are **LLM-as-judge** opinions — useful signal, but advisory.

---

## Tier 1 — fail@base / pass@merge  *(hard)*

**What it measures.** Runs the tests against `base/` and `merge/` and confirms
the F2P contract: every test fails on base and passes on merge.

**Why required.** This is the definition of a valid grading test. A test that
passes on base proves nothing (the bug was already "passing"); a test that fails
on merge would reject the *correct* gold fix.

**Metric you'll see.** `N F2P tests` — the number of tests that satisfy the
contract. DETAILS lists each test name.

**How to act.** Must be `PASS`. If `FAIL`, the DETAILS show which tests don't
fail@base or don't pass@merge — those tests are broken and must be fixed.

---

## Tier 2 — deterministic gates  *(hard)*

Four cheap, objective sub-checks. **All four must pass.** DETAILS prints one
line each, prefixed `[x]` (ok) or `[FAIL]`.

### 2.1 failure-reason
- **Measures:** *why* each test fails on base — it must be a legitimate
  behavioural failure (an assertion fired, or the feature/symbol doesn't exist
  yet), **not** a broken-test crash (syntax error, bad import, collection error),
  and merge must be clean.
- **Why:** a test that "fails on base" only because it's itself broken is not
  testing anything. We want the failure to be about the *missing fix*.
- **How to act:** `FAIL` here usually means the test file has an error or a
  whole-file collection crash. Fix the test, not the code.

### 2.2 flakiness
- **Measures:** runs the suite multiple times (default 3) on base and merge with
  randomized `PYTHONHASHSEED` and shuffled test order; the pass/fail verdict
  must be **identical every time**.
- **Why:** a flaky test grades solvers nondeterministically — sometimes a
  correct fix fails, sometimes a wrong fix passes. Unacceptable for a grader.
- **How to act:** `FAIL` means the result changed between runs. Look for
  ordering dependence, reliance on dict/set ordering, time, or unseeded random.

### 2.3 coverage-tethering
- **Measures:** at `merge/`, what fraction of the **gold-changed lines** the
  tests actually execute. Reported as `executed/changed (XX%)`. Default gate:
  **must be ≥ 25%** (`--min-coverage-ratio`).
- **Why:** confirms the tests flip base→merge **because they exercise the fix**,
  not for an unrelated reason (an import side effect, a different code path).
  Touching 0 changed lines is highly suspicious.
- **Reading the %:** the denominator is *every* line the gold diff changed
  (often both functions, helpers, and branches only hit on specific inputs), so
  a healthy suite is usually well below 100%. The 25% floor is a sanity bar, not
  a coverage target — it asks "do the tests meaningfully touch the fix?"
- **How to act:** `FAIL` (below 25% or 0%) means the tests barely run the
  changed code; the fix may be under-tested or the tests may be passing for the
  wrong reason.

### 2.4 static / anti-cheat
- **Measures:** an AST scan of the test file(s). Requires **≥1 real assertion**
  (`assert` / `pytest.raises` / `pytest.warns`); flags `@skip`/`xfail`,
  `assert True`, network/`sleep`/`subprocess` imports, unseeded randomness, and
  any **leakage of the gold solution** (e.g. importing from `merge/`).
- **Why:** catches tests that look like they test something but don't, or that
  cheat by reaching for the gold answer.
- **Metric you'll see:** `N assertion-points, no anti-cheat flags`.
- **How to act:** `FAIL` lists the offending pattern; remove it.

---

## Tier 3 — robustness  *(hard)*

**What it measures.** Generates several **alternative correct** implementations
of the fix (different code, same behaviour) and checks that the F2P tests
**still pass** on each one.

**Why required.** A grader must accept *any* correct solution, not only the gold
one. If a test fails on a valid alternative implementation, it is
**over-specific** — it's asserting an implementation detail (an exact message
string, dict ordering, a private helper name) rather than the actual contract.
That would wrongly reject correct solver patches.

**How candidates are made trustworthy (so a FAIL here means the *tests*, not a
bad candidate):** each candidate goes through a 3-step gate before it's used —
1. an LLM **equivalence judge** (is it the same behaviour?),
2. an adversarial **verify judge** that hunts for an input where it diverges
   from gold (catches subtle bugs the first judge rubber-stamps),
3. **repair** — if a divergence is found, the candidate is regenerated using
   that insight and re-checked. Candidates that are still wrong are discarded.

**Metrics you'll see.**
- `M/N candidates robust` — how many alternative implementations passed all tests.
- `cell pass-rate XX%` — across the full (test × candidate) grid, the share of
  cells that passed. 100% = perfectly robust.
- `OVER-SPECIFIC: <test> fails on equivalent candidate(s): <name>` — a specific
  brittle test, if any.

**How to act.** `FAIL` → open the flagged test. Either **loosen** it (assert the
observable behaviour, not the exact wording/structure), or confirm the flagged
candidate is genuinely correct. (Because of the verify+repair gate, a flagged
candidate is very likely a real over-specificity in your test.)

---

## Tier 4 — LLM rubric  *(soft / advisory)*

An LLM reviews the **tests themselves** against six quality dimensions, modeled
on the human review rubric used for SWE-bench Verified. Each dimension is scored
**1–5** (5 = excellent). The judge is run **K times** (default 3) and the scores
are **median-aggregated** for stability.

> This tier never blocks. Treat low scores as **"a human should look"**, not
> auto-reject.

### The six dimensions

#### relevance — *do the tests verify the behaviour the issue describes?*
- **Why:** tests should grade the task that was asked, not something tangential.
- **5:** every test targets behaviour the issue explicitly requires.
- **3:** mostly on-topic, but some tests check tangential/unrelated behaviour.
- **1:** tests don't verify the described behaviour at all.

#### scope_fit — *not over-specific, not under-specific*
- **Why:** the most important grading property. Over-specific tests reject valid
  alternative fixes (false negatives); under-specific tests accept wrong fixes
  (false positives). Good tests assert the **contract**, not implementation
  details.
- **5:** asserts observable behaviour; would pass any correct fix and fail wrong ones.
- **3:** some assertions tied to implementation details, **or** a gap that could
  let a wrong fix slip through.
- **1:** locked to gold's exact strings/structure, or so loose a wrong fix passes.

#### gameability_resistance — *can a lazy/wrong change pass without solving it?*
- **Why:** measures reward-hacking resistance. If a trivial hack passes the
  tests, solvers (or agents) will exploit it instead of fixing the real issue.
- **5:** no cheap wrong change passes; the task must actually be solved.
- **3:** a moderately hacky change could pass some tests.
- **1:** a trivial/degenerate change (hardcode a value, stub a function) passes.

#### expected_value_correctness — *are the asserted outputs actually correct?*
- **Why:** the values the test expects must be correct **per the spec**, not just
  numbers/strings that happen to match the gold implementation by coincidence.
- **5:** all expected values are demonstrably correct per the spec.
- **3:** mostly correct, but some assertions rely on coincidental/under-justified values.
- **1:** expected values are wrong or arbitrary.

#### solution_independence — *could a dev who only read the issue pass these?*
- **Why:** the solver never sees the gold patch. Tests must be writable from the
  **issue description alone**; if passing requires guessing gold's private
  choices, correct-but-different solvers fail unfairly.
- **5:** derivable from the issue alone; not coupled to gold internals.
- **3:** some coupling to gold-specific choices (exact names/messages) a solver
  couldn't reasonably guess.
- **1:** passing requires knowledge of gold's private implementation.

#### clarity — *are the tests readable?*
- **Why:** reviewers and future maintainers must understand what each test
  checks; unclear tests hide bugs.
- **5:** clear names and structure; intent is obvious.
- **3:** understandable with some effort.
- **1:** confusing or obscure.

### Other Tier-4 outputs (in DETAILS)
- **over_specific_assertions** — specific assertions that would reject a
  different-but-correct implementation. (Overlaps with, and is corroborated by,
  Tier 3.)
- **gameable_shortcuts** — the cheapest *wrong* change that would still pass.
- **missing_coverage** — behaviours the issue requires but the tests don't check.

### Overall score & verdict
- **overall** — the judge's 1–5 holistic score (median across samples).
- **verdict** — `accept` / `revise` / `reject` (majority across samples).
- **Soft-gate rule:** shows `OK` when **median overall ≥ 4.0** *and* the majority
  verdict is **not `reject`**; otherwise `REVIEW`.
- **How to act on `REVIEW`:** read `summary`, the flagged lists, and the
  per-dimension scores. A low single dimension tells you *what* to improve
  (e.g. low `scope_fit` → loosen/tighten assertions; low `gameability_resistance`
  → add a test that a hack would fail).

---

## Tier 5 — requirement coverage  *(soft / advisory)*

**What it measures.** Extracts the **main, high-level requirements** from the
problem statement (typically 3–8) and labels each as **covered / partial /
uncovered** by the tests. Run K times and majority-voted.

**Why required (as a signal).** Tier 2's coverage-tethering checks whether the
tests *run* the changed code; this checks whether they *test every behaviour the
task asked for*. A requirement with no test means solvers aren't graded on it.

**Metrics you'll see.**
- `X/Y covered` — requirements covered vs total.
- DETAILS lists each requirement with `[COVERED]` / `[PARTIAL]` / `[UNCOVERED]`.

**How to act.** Advisory. `PARTIAL`/`UNCOVERED` items are leads — e.g. "a
behaviour is tested for one function but not its sibling." Use them to decide
whether a missing test is a real gap or an acceptable omission. LLM requirement
extraction is fuzzy, so confirm against the issue before acting.
