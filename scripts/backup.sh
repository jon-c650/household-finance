#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
if [[ $# != 2 ]]; then
  echo "Usage: scripts/backup.sh AGE_PUBLIC_RECIPIENT BACKUP_DIRECTORY" >&2
  exit 2
fi
recipient="$1"
output="$2"
mkdir -p -- "$output"
tmp="$(mktemp "$output/.household.XXXXXX")"
trap 'rm -f -- "$tmp"' EXIT
docker compose exec -T db pg_dump -U household -d household --format=custom --no-owner --no-acl |
  age -r "$recipient" -o "$tmp"
final="$output/household-$(date -u +%Y%m%dT%H%M%SZ)-${tmp##*.}.dump.age"
mv -- "$tmp" "$final"
printf '%s\n' "$final"
