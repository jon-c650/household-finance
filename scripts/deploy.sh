#!/usr/bin/env bash
# Update the running stack on the VM from this checkout.
#
#   scripts/deploy.sh user@vm-address [/opt/stacks/household-finance]
#
# Steps: confirm an existing deployment, take an encrypted database backup on the VM,
# copy the code (never .env, backups or local data), rebuild, and wait until every
# service reports healthy. Set AGE_RECIPIENT to your age public key for the backup,
# or SKIP_BACKUP=1 to deploy without one (not recommended).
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
  echo "No existing deployment with a .env in $stack. For a first install, follow 'Deploy on the VM' in README.md." >&2
  exit 1
}

if [[ "${SKIP_BACKUP:-}" != 1 ]]; then
  : "${AGE_RECIPIENT:?Set AGE_RECIPIENT=age1... to back up first, or SKIP_BACKUP=1 to skip}"
  echo "==> Encrypted backup of the live database"
  ssh "$host" "cd '$stack' && mkdir -p backups && ./scripts/backup.sh '$AGE_RECIPIENT' '$stack/backups'"
fi

echo "==> Copying code"
rsync -rlptz --human-readable --itemize-changes \
  --exclude '.env' --exclude '.env.*' --exclude '.git/' --exclude '.venv/' --exclude 'dev/' \
  --exclude 'backups/' --exclude '*.log' --exclude '.claude/' --exclude '.DS_Store' \
  --exclude '__pycache__/' --exclude '*.sqlite3' --exclude 'household-root.crt' \
  --exclude 'household-backup-key.txt' \
  ./ "$host:$stack/"

echo "==> Rebuilding and restarting"
ssh "$host" "cd '$stack' && docker compose config --quiet && docker compose up -d --build --wait && docker compose ps"

echo "==> Health check"
ssh "$host" "cd '$stack' && docker compose exec -T web python -c \"import os,urllib.request; r=urllib.request.Request('http://127.0.0.1:8000/health',headers={'Host':os.environ['APP_HOST']}); print(urllib.request.urlopen(r,timeout=5).read().decode().strip())\""
echo "Deployed."
