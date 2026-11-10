#!/usr/bin/env sh
# Local quality gate (same checks as CI): lint, unit tests, JavaScript syntax.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
"$PY" -m ruff check --select E9,F,B,W605,PLE --ignore B008,B905,B023 .
"$PY" -m pytest -q
"$PY" scripts/check_js.py
echo "All checks passed."
