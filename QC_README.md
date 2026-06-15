# F2P Test QC — `qc_oneshot.py`

Quality control for agent-generated **FAIL-TO-PASS (F2P)** tests, in a single
self-contained file. It runs five QC tiers and prints one scorecard.

`qc_oneshot.py` is **stdlib-only** (no `pip install`) and **repo/language-
agnostic**, so it works unchanged on any task bundle that follows the template:

```
<bundle>/base/      # repo @ base  (unfixed; the solver's workspace)
<bundle>/merge/     # repo @ merge (gold fix; never shown to the solver)
<bundle>/tests/     # the agent-generated F2P test file(s) you're checking
<bundle>/scripts/qc_oneshot.py
```

## Run it

```bash
# exec-only tiers (no API key needed) — fast sanity check
python scripts/qc_oneshot.py --tests tests/test_x.py --no-llm

# full run, all five tiers (needs an API key for tiers 3/4/5)
export OPENAI_API_KEY=...          # or ANTHROPIC_API_KEY=...
python scripts/qc_oneshot.py --tests tests/test_x.py
```

Defaults assume the bundle layout above (`base/`, `merge/`,
`problem_statement.md` next to the script). Override with `--base`, `--merge`,
`--problem` for any other location. Per-tier JSON is written to
`<bundle>/qc_artifacts/`.

## What you get

```
QC SUMMARY  (my-task-bundle)
  Tier  Check                      Kind  Result   Detail
  1     fail@base / pass@merge     hard  PASS     10 F2P tests
  2     deterministic gates        hard  PASS     4/4 gates
  3     robustness (alt-correct)   hard  PASS     3/3 candidates robust
  4     LLM rubric                 soft  OK       overall 5.0/5, accept
  5     requirement coverage       soft  OK       4/4 covered
  READY - all hard gates passed
```

A **DETAILS** block under the table lists the specific findings to act on
(failed gates, over-specific tests, uncovered requirements, rubric scores).

- **Result**: `PASS`/`FAIL` for hard tiers, `OK`/`REVIEW` for soft tiers,
  `SKIP` when an LLM tier ran without an API key.
- **Verdict**: `READY` (all hard gates passed), `NEEDS WORK` (a hard gate
  failed), or `PARTIAL` (hard gates passed but some were skipped). Soft tiers
  flag for review but never block.
- **Exit code**: `0` only if every hard gate that ran passed.

## The five tiers


| Tier | Name | Kind | One-line question |
|---|---|---|---|
| 1 | fail@base / pass@merge | hard | Do the tests actually fail on the bug and pass on the fix? |
| 2 | deterministic gates | hard | Are the tests sane, stable, on-target, and not cheating? |
| 3 | robustness | hard | Do the tests accept *any* correct fix (not just the gold one)? |
| 4 | LLM rubric | soft | Quality review across 6 dimensions (relevance, scope, etc.) |
| 5 | requirement coverage | soft | Is every part of the task description tested? |

Tier 1 is necessary but not sufficient. Tiers 2-3 are **deterministic ground
truth** (an LLM only generates candidate fixes; execution verifies them). Tiers
4-5 are **advisory** — they inform your review but never auto-reject.

## Metric glossary

| Metric | Tier | Means |
|---|---|---|
| `N F2P tests` | 1 | tests that fail@base and pass@merge |
| `failure-reason` | 2 | base failures are legitimate, not test crashes |
| `flakiness` | 2 | verdict stable across repeated, shuffled runs |
| `coverage-tethering XX%` | 2 | % of gold-changed lines the tests execute (gate ≥25%) |
| `assertion-points` | 2 | count of real assertions found in the tests |
| `candidates robust` | 3 | alternative-correct implementations that still pass |
| `cell pass-rate` | 3 | share of (test × candidate) cells that pass; 100% = robust |
| `OVER-SPECIFIC` | 3 | a test that rejects a valid alternative fix |
| `relevance` | 4 | tests target the issue's behaviour (1–5) |
| `scope_fit` | 4 | asserts the contract, not over/under-specific (1–5) |
| `gameability_resistance` | 4 | resistance to a cheap wrong change passing (1–5) |
| `expected_value_correctness` | 4 | asserted outputs correct per spec (1–5) |
| `solution_independence` | 4 | passable from the issue alone, no gold coupling (1–5) |
| `clarity` | 4 | readability (1–5) |
| `overall` / `verdict` | 4 | holistic 1–5 / accept-revise-reject |
| `covered / partial / uncovered` | 5 | per-requirement test coverage |
