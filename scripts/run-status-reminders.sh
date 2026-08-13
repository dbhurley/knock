#!/usr/bin/env bash
# Bounded production runner for client status reminder emails.

set -euo pipefail

cd /opt/knock

if [[ -f .env ]]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

exec python3 scripts/status_reminders.py \
    --send \
    --limit "${STATUS_REMINDER_BATCH_LIMIT:-20}" \
    --lookback-hours "${STATUS_REMINDER_LOOKBACK_HOURS:-24}"
