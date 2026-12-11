#!/usr/bin/env bash
# Daily bank sync (same as pressing "Sync now" for every connection), meant for cron on the VM.
# 17:07 UTC is after SimpleFIN's own daily refresh from the banks (around 15:50 UTC), and off the top of the hour when SimpleFIN is busiest:
#   7 17 * * * /opt/stacks/household-finance/scripts/daily-sync.sh >> /opt/stacks/household-finance/backups/sync.log 2>&1
# SimpleFIN is sometimes briefly unreachable, so a failed sync is tried again twice, 10 minutes apart.
# Failures are also recorded on the connection, so they show up in the Inbox.
# Afterwards, whether or not the sync worked, the Business section checks for invoice payments and sends
# recurring invoices and late reminders that are due. Then reminder emails go to everyone who wants them
# (each reminder once), and on Mondays the weekly status.
set -uo pipefail
cd "$(dirname "$0")/.."
invoices() {
  docker compose exec -T web flask --app household invoices || echo "$(date -Is) invoices need a look (see above)" >&2
}
notify() {
  docker compose exec -T web flask --app household notify || echo "$(date -Is) reminder email needs a look (see above)" >&2
}
after() {
  invoices
  notify
}
trap after EXIT
attempts=3
for attempt in $(seq 1 "$attempts"); do
  echo "$(date -Is) starting sync (attempt $attempt of $attempts)"
  docker compose exec -T web flask --app household sync
  status=$?
  if [ "$status" -eq 0 ]; then
    echo "$(date -Is) done"
    exit 0
  fi
  echo "$(date -Is) sync failed (exit $status)" >&2
  [ "$attempt" -lt "$attempts" ] && sleep "${SYNC_RETRY_SECONDS:-600}"
done
exit "$status"
