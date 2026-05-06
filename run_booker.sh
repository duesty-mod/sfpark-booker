#!/bin/bash
# Wrapper invoked by the launchd scheduled job.
# Activates the project environment and runs the booking handler.
# Pass --debug as $1 to run in debug mode (no payment).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

mkdir -p logs

exec /opt/homebrew/bin/uv run python sf_parks_booking_handler.py --max_attempts 10 "$@" \
  >> logs/scheduler.log 2>&1
