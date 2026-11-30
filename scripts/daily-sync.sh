#!/usr/bin/env bash
# Nightly bank sync (same as pressing "Sync now" for every connection), meant for cron on the VM:
#   0 13 * * * /opt/stacks/household-finance/scripts/daily-sync.sh >> /opt/stacks/household-finance/backups/sync.log 2>&1
# Failures are also recorded on the connection, so they show up in the Inbox.
set -euo pipefail
cd "$(dirname "$0")/.."
echo "$(date -Is) starting sync"
if docker compose exec -T web flask --app household sync; then
  echo "$(date -Is) done"
else
  status=$?
  echo "$(date -Is) sync failed (exit $status)" >&2
  exit "$status"
fi
