#!/usr/bin/env bash
#
# qc_batch.sh - run the robustness QC across many task bundles at once.
#
# Each bundle is a directory matching the standard template:
#   <bundle>/base/  <bundle>/merge/  <bundle>/tests/
#
# Usage:
#   ./scripts/qc_batch.sh <bundles_parent_dir>
#
#   # also (re)generate candidates with the LLM before probing:
#   GEN=1 N=6 ./scripts/qc_batch.sh /repos/all_tasks
#
#   # strict generation (quarantine non-equivalent candidates):
#   GEN=1 STRICT=1 ./scripts/qc_batch.sh /repos/all_tasks
#
# Env knobs:
#   GEN=1        generate candidates via gen_candidates.py first (needs API key)
#   N=<int>      number of candidates to generate (default 6)
#   STRICT=1     pass --strict to the generator
#   PYTHON=...   interpreter (default python3)
#
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT="${1:?usage: $0 <bundles_parent_dir>}"
PY="${PYTHON:-python3}"
N="${N:-6}"

pass=0; fail=0; skip=0
declare -a FAILED=()

for bundle in "$PARENT"/*/; do
  bundle="${bundle%/}"
  name="$(basename "$bundle")"
  [[ -d "$bundle/base" && -d "$bundle/merge" && -d "$bundle/tests" ]] || { 
    echo "== $name: SKIP (not a base/merge/tests bundle)"; ((skip++)); continue; }

  # Collect F2P test files (skip conftest/__init__).
  mapfile -t tests < <(find "$bundle/tests" -maxdepth 1 -name '*.py' \
                         ! -name 'conftest.py' ! -name '__init__.py' | sort)
  [[ ${#tests[@]} -gt 0 ]] || { echo "== $name: SKIP (no test files)"; ((skip++)); continue; }

  # Tier 2: deterministic gates (no LLM, always run).
  echo "== $name: deterministic gates ..."
  if "$PY" "$SCRIPT_DIR/qc_deterministic.py" \
        --base "$bundle/base" --merge "$bundle/merge" --tests "${tests[@]}" \
        --json-out "$bundle/qc_deterministic.json" \
        > "$bundle/qc_deterministic.txt" 2>&1; then
    echo "== $name: deterministic OK"
  else
    echo "== $name: deterministic FAILED (see $bundle/qc_deterministic.txt)"
    FAILED+=("$name(det)"); ((fail++)); continue
  fi

  # Tier 4: LLM rubric (advisory; only if an API key is present).
  if [[ -n "${OPENAI_API_KEY:-}${ANTHROPIC_API_KEY:-}" ]]; then
    "$PY" "$SCRIPT_DIR/qc_judge.py" \
      --base "$bundle/base" --merge "$bundle/merge" --tests "${tests[@]}" \
      --samples "${SAMPLES:-3}" --json-out "$bundle/qc_judge.json" \
      > "$bundle/qc_judge.txt" 2>&1 \
      && echo "== $name: judge done (advisory; see $bundle/qc_judge.txt)" \
      || echo "== $name: judge REVIEW (advisory; see $bundle/qc_judge.txt)"

    # Tier 5: requirement coverage (advisory).
    if [[ -f "$bundle/problem_statement.md" ]]; then
      "$PY" "$SCRIPT_DIR/qc_requirements.py" \
        --base "$bundle/base" --merge "$bundle/merge" --tests "${tests[@]}" \
        --problem "$bundle/problem_statement.md" --samples "${SAMPLES:-3}" \
        --json-out "$bundle/qc_requirements.json" \
        > "$bundle/qc_requirements.txt" 2>&1 \
        && echo "== $name: requirements all covered (advisory)" \
        || echo "== $name: requirement GAPS (advisory; see $bundle/qc_requirements.txt)"
    fi
  fi

  cand_dir="$bundle/candidates"
  if [[ "${GEN:-0}" == "1" ]]; then
    echo "== $name: generating $N candidates ..."
    gen_args=(--base "$bundle/base" --merge "$bundle/merge" --out "$cand_dir" --n "$N" --fresh)
    [[ "${STRICT:-0}" == "1" ]] && gen_args+=(--strict)
    "$PY" "$SCRIPT_DIR/gen_candidates.py" "${gen_args[@]}" \
      || { echo "== $name: generation failed"; FAILED+=("$name(gen)"); ((fail++)); continue; }
  fi

  if [[ ! -d "$cand_dir" ]]; then
    echo "== $name: SKIP (no candidates/ - run with GEN=1 or add overlays)"; ((skip++)); continue
  fi

  echo "== $name: robustness check ..."
  if "$PY" "$SCRIPT_DIR/robustness_check.py" \
        --base "$bundle/base" --merge "$bundle/merge" \
        --candidates-dir "$cand_dir" --tests "${tests[@]}" \
        > "$bundle/robustness_report.txt" 2>&1; then
    echo "== $name: ROBUST  (report: $bundle/robustness_report.txt)"
    ((pass++))
  else
    echo "== $name: FLAGGED (over-specific / broken - see $bundle/robustness_report.txt)"
    FAILED+=("$name"); ((fail++))
  fi
done

echo
echo "================ QC BATCH SUMMARY ================"
echo "  robust : $pass"
echo "  flagged: $fail"
echo "  skipped: $skip"
[[ ${#FAILED[@]} -gt 0 ]] && printf '  needs review: %s\n' "${FAILED[*]}"
echo "================================================="
[[ $fail -eq 0 ]]
