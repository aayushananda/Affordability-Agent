#!/usr/bin/env bash
# Build code.zip for submission.
#
#   ./package_submission.sh
#
# Includes the runnable solution, prompts, README, and the required evaluation/
# folder. Excludes the dataset corpus, virtualenvs, caches, build artifacts, and
# anything that could carry a credential.

set -euo pipefail
cd "$(dirname "$0")"

ZIP_NAME="code.zip"
rm -f "$ZIP_NAME"

# Refuse to package if a credential is anywhere inside the payload.
if grep -rIl --exclude-dir=__pycache__ -E 'gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}' code/ 2>/dev/null | grep -q .; then
  echo "ABORT: a credential-shaped string was found inside code/." >&2
  exit 1
fi

zip -r "$ZIP_NAME" code/ \
  -x '*/__pycache__/*' \
  -x '*.pyc' \
  -x '*/.venv/*' \
  -x '*/.env' \
  > /dev/null

echo "built $ZIP_NAME"
unzip -l "$ZIP_NAME" | tail -n +4 | head -n -2 | awk '{print "  " $4}'
echo
echo "size: $(du -h "$ZIP_NAME" | cut -f1)"
echo
echo "Submission checklist:"
echo "  code.zip        -> this file"
echo "  output.csv      -> $(wc -l < output.csv) lines (250 rows + header expected)"
echo "  chat_transcript -> log.txt"
echo
echo "Submit at:"
echo "  https://www.hackerrank.com/contests/hackerrank-orchestrate-september26/challenges/buy-or-wait/submission"
