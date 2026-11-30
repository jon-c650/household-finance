#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $# != 2 || ! -f "$1" || ! -f "$2" ]]; then
  echo "Usage: scripts/restore-check.sh AGE_IDENTITY ENCRYPTED_BACKUP" >&2
  exit 2
fi
scratch="restore_check_$(date +%s)_${RANDOM}"
docker compose exec -T db createdb -U postgres "$scratch"
trap 'docker compose exec -T db dropdb -U postgres --if-exists "$scratch"' EXIT
age -d -i "$1" "$2" |
  docker compose exec -T db pg_restore -U postgres -d "$scratch" --exit-on-error --no-owner --no-acl
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d "$scratch" -c \
  "SELECT (SELECT count(*) FROM spouse) AS spouses, (SELECT count(*) FROM account) AS accounts, (SELECT count(*) FROM entry) AS transactions;"
