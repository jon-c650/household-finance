#!/usr/bin/env bash
# Update the running stack on the VM from this checkout.
#
#   scripts/deploy.sh user@vm-address [/opt/stacks/household-finance]
#
# Steps: confirm an existing deployment, take an encrypted database backup on the VM,
# copy the code (never .env, backups or local data), rebuild, and wait until every
# service reports healthy. The backup uses the password set in Admin > Backups; AGE_RECIPIENT
# (an age public key) is only a fallback. SKIP_BACKUP=1 deploys without one (not recommended).
set -euo pipefail
cd "$(dirname "$0")/.."

host="${1:?Usage: scripts/deploy.sh user@vm-address [stack-directory]}"
stack="${2:-/opt/stacks/household-finance}"

if [[ "${SKIP_TESTS:-}" != 1 ]]; then
  echo "==> Running tests"
  python="${PYTHON:-.venv/bin/python}"
  if ! "$python" -m unittest discover -s tests >/tmp/household-tests.log 2>&1; then
    tail -20 /tmp/household-tests.log >&2
    echo "Tests failed, so nothing was deployed. Fix them (or set SKIP_TESTS=1 if you really must)." >&2
    exit 1
  fi
  tail -1 /tmp/household-tests.log
fi

echo "==> Checking $host:$stack"
ssh "$host" "test -f '$stack/.env' && test -f '$stack/compose.yaml'" || {
  echo "No existing deployment with a .env in $stack. For a first install, run install.sh on the server (see docs/install.md)." >&2
  exit 1
}

if [[ "${SKIP_BACKUP:-}" != 1 ]]; then
  echo "==> Encrypted backup of the live database"
  # The app's own backup, locked with the password from Admin > Backups. Before one is set (or on a
  # version of the app without backups), fall back to an age key if AGE_RECIPIENT is given.
  if ! ssh "$host" "cd '$stack' && docker compose exec -T web flask --app household backup --kind before-deploy --keep-days 30"; then
    : "${AGE_RECIPIENT:?The app could not make a backup (set a backup password in Admin > Backups), and no AGE_RECIPIENT fallback was given. Use SKIP_BACKUP=1 to deploy anyway.}"
    ssh "$host" "cd '$stack' && mkdir -p backups && ./scripts/backup.sh '$AGE_RECIPIENT' '$stack/backups'"
  fi
fi

echo "==> Copying code"
rsync -rlptz --human-readable --itemize-changes \
  --exclude '.env' --exclude '.env.*' --exclude '.git/' --exclude '.venv/' --exclude 'dev/' \
  --exclude 'backups/' --exclude '*.log' --exclude '.claude/' --exclude '.DS_Store' \
  --exclude '__pycache__/' --exclude '*.sqlite3' --exclude 'household-root.crt' \
  --exclude 'household-backup-key.txt' --exclude 'HANDOFF.md' \
  ./ "$host:$stack/"

echo "==> Rebuilding and restarting"
# Built from the code just copied, not the published image, so what's deployed is exactly this checkout.
compose="docker compose -f compose.yaml -f compose.build.yaml"
ssh "$host" "cd '$stack' && $compose config --quiet && $compose up -d --build --wait && $compose ps"

echo "==> Health check"
ssh "$host" "cd '$stack' && docker compose exec -T web python -c \"import os,urllib.request; r=urllib.request.Request('http://127.0.0.1:8000/health',headers={'Host':os.environ['APP_HOST']}); print(urllib.request.urlopen(r,timeout=5).read().decode().strip())\""
echo "Deployed."
