#!/usr/bin/env bash
# Nightly password-protected backup, meant for cron on the VM:
#   30 10 * * * /opt/stacks/household-finance/scripts/daily-backup.sh >> /opt/stacks/household-finance/backups/backup.log 2>&1
# The app writes the backup with the password set in Admin > Backups (it keeps only the public half of
# that key, so the server can lock backups but not open them). Automatic backups older than KEEP_DAYS
# (default 30) are removed; the newest is always kept. Download them from Admin > Backups.
#
# Until a backup password is set, an optional age public key (the old method) is used instead.
set -euo pipefail
cd "$(dirname "$0")/.."
keep="${KEEP_DAYS:-30}"
echo "$(date -Is) starting backup"
set +e
docker compose exec -T web flask --app household backup --kind nightly --keep-days "$keep"
code=$?
set -e
if [[ $code == 0 ]]; then
  # Old age-encrypted backups (from before Admin > Backups) age out on the same schedule.
  find "$PWD/backups" -maxdepth 1 -name 'household-*.dump.age' -mtime +"$keep" -print -delete 2>/dev/null || true
  echo "$(date -Is) done"
elif [[ $code == 3 && -n "${1:-}" ]]; then
  echo "$(date -Is) no backup password set in the app yet; using the age key instead"
  file="$(./scripts/backup.sh "$1" "$PWD/backups")"
  [[ -s "$file" ]] || { echo "$(date -Is) backup file is empty: $file" >&2; exit 1; }
  echo "$(date -Is) done: $file"
else
  echo "$(date -Is) backup FAILED (exit $code)" >&2
  exit 1
fi
