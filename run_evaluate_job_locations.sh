#!/usr/bin/env bash
# Run the stage-2 location evaluator (scripts/evaluate_job_locations.py).
#
# Sets JOB_HUNTER_ROOT to this repo's root (the directory containing this
# script) and forwards all arguments to scripts/evaluate_job_locations.py.
# The package must be installed once: pip install --user --break-system-packages -e .
#
# Usage:
#   ./run_evaluate_job_locations.sh
#   ./run_evaluate_job_locations.sh --skip-download --reevaluate
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export JOB_HUNTER_ROOT="$ROOT"

exec python3 "$ROOT/scripts/evaluate_job_locations.py" "$@"