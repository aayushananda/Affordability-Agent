#!/usr/bin/env bash
# Build code.zip as a COMPLETE, self-contained submission.
#
#   ./package_submission.sh
#
# There is one submission slot, so the zip must carry everything that can be
# scored: predictions, source, the evidence cache the no-key reproduction
# depends on, the usage report, the decision record, and the transcript.
#
# The contest dataset/ folder is deliberately EXCLUDED — the submission rules
# say to exclude it. README.md tells a judge where to drop it to re-run.

set -euo pipefail
cd "$(dirname "$0")"

ZIP_NAME="code.zip"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG="$STAGE/submission"
mkdir -p "$PKG"

# --- top level: the graded artifacts a judge opens first -------------------
cp output.csv          "$PKG/"     # 30 points on its own; no separate slot
cp README.md           "$PKG/"
cp requirements.txt    "$PKG/"
cp decisions.md        "$PKG/"
cp INTERVIEW_BRIEF.md  "$PKG/"
# problem_statement.md is deliberately NOT bundled: it is the organiser's own
# file and adds nothing a judge does not already have.
[ -f log.txt ] && cp log.txt "$PKG/"          # chat transcript

# --- source, including the evidence cache and usage report -----------------
mkdir -p "$PKG/code"
rsync -a --exclude='__pycache__' --exclude='*.pyc' --exclude='.venv' \
      --exclude='.env' code/ "$PKG/code/"

# problem_statement.md line 244 and AGENTS.md section 6.5 both name the required
# path exactly as `evaluation/usage_report.md`, relative to the zip root - which
# assumes the zip is made from inside code/. This package keeps code/ as a
# directory so the run commands in README.md work verbatim, so the report is
# ALSO mirrored at the spec's literal path. One submission slot: satisfy both
# readings rather than bet on one.
mkdir -p "$PKG/evaluation"
cp code/evaluation/usage_report.md "$PKG/evaluation/usage_report.md"

# --- refuse to ship a credential -------------------------------------------
if grep -rIlE 'gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}' "$PKG" 2>/dev/null | grep -q .; then
  echo "ABORT: credential-shaped string found in the staged package." >&2
  grep -rIlE 'gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}' "$PKG" >&2
  exit 1
fi
for forbidden in .env .git __pycache__ dataset; do
  if find "$PKG" -name "$forbidden" -print -quit | grep -q .; then
    echo "ABORT: '$forbidden' present in the staged package." >&2
    exit 1
  fi
done

# --- required-file gate ----------------------------------------------------
REQUIRED=(
  "output.csv" "README.md" "requirements.txt" "decisions.md" "INTERVIEW_BRIEF.md"
  "code/main.py" "code/test_guardrails.py" "code/loaders.py" "code/financial_state.py"
  "code/recurrence.py" "code/forecast.py" "code/evidence.py" "code/prompts.py"
  "code/planner.py" "code/validators.py"
  "code/evaluation/score_samples.py" "code/evaluation/extract_evidence.py"
  "code/evaluation/evidence_cache.json" "code/evaluation/usage_report.md"
  "evaluation/usage_report.md"          # spec-literal path, see note above
  "log.txt"
)
missing=0
for f in "${REQUIRED[@]}"; do
  [ -f "$PKG/$f" ] || { echo "ABORT: missing required file $f" >&2; missing=1; }
done
[ "$missing" -eq 0 ] || exit 1

rows=$(( $(wc -l < "$PKG/output.csv") - 1 ))
[ "$rows" -eq 250 ] || { echo "ABORT: output.csv has $rows rows, expected 250" >&2; exit 1; }

# --- build -----------------------------------------------------------------
rm -f "$ZIP_NAME"
( cd "$PKG" && zip -rq "$OLDPWD/$ZIP_NAME" . )

echo "built $ZIP_NAME  ($(du -h "$ZIP_NAME" | cut -f1))"
echo "output.csv rows: $rows"
echo
echo "CONTENTS:"
unzip -Z1 "$ZIP_NAME" | sort | sed 's/^/  /'
