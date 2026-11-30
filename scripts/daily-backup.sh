#!/usr/bin/env bash
# Nightly encrypted backup with retention, meant for cron on the VM:
#   30 2 * * * /opt/stacks/household-finance/scripts/daily-backup.sh age1... >> /opt/stacks/household-finance/backups/backup.log 2>&1
# Keeps the last KEEP_DAYS days of backups (default 30) and never deletes the newest one.
set -euo pipefail
cd "$(dirname "$0")/.."
recipient="${1:?Usage: scripts/daily-backup.sh AGE_PUBLIC_RECIPIENT}"
keep="${KEEP_DAYS:-30}"
dir="$PWD/backups"
echo "$(date -Is) starting backup"
file="$(./scripts/backup.sh "$recipient" "$dir")"
[[ -s "$file" ]] || { echo "$(date -Is) backup file is empty: $file" >&2; exit 1; }
find "$dir" -maxdepth 1 -name 'household-*.dump.age' -mtime +"$keep" ! -path "$file" -print -delete
echo "$(date -Is) done: $file ($(du -h "$file" | cut -f1))"
