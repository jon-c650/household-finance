#!/usr/bin/env bash
set -euo pipefail
psql --username "$POSTGRES_USER" --dbname postgres --no-psqlrc --set ON_ERROR_STOP=1 \
  --set app_password="$HOUSEHOLD_DB_PASSWORD" <<'SQL'
CREATE ROLE household WITH LOGIN PASSWORD :'app_password';
CREATE DATABASE household OWNER household;
REVOKE CONNECT ON DATABASE household FROM PUBLIC;
SQL
