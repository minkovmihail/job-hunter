#!/usr/bin/env bash
# Run the stage-1 collector pipeline (scripts/update_jobs.py).
#
# Sets JOB_HUNTER_ROOT to this repo's root (the directory containing this
# script) and forwards all arguments to scripts/update_jobs.py. The package
# must be installed once: pip install --user --break-system-packages -e .
#
# Usage:
#   ./run_update_jobs.sh                    # run all collectors
#   ./run_update_jobs.sh --list             # list collectors
#   ./run_update_jobs.sh --collector remotejobdaily
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export JOB_HUNTER_ROOT="$ROOT"

exec python3 "$ROOT/scripts/update_jobs.py" "$@"