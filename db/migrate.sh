#!/usr/bin/env bash
# Applies db/migrations/V*.sql in order, once each (tracked in bank.schema_migrations).
# Usage: COCKROACH_HOST=localhost:26257 ./db/migrate.sh   (HAProxy or any node)
set -euo pipefail
HOST="${COCKROACH_HOST:-localhost:26257}"
SQL=(cockroach sql --insecure --host="$HOST")
DIR="$(cd "$(dirname "$0")" && pwd)/migrations"

"${SQL[@]}" -e "CREATE DATABASE IF NOT EXISTS bank;
CREATE TABLE IF NOT EXISTS bank.schema_migrations (
  version    STRING PRIMARY KEY,
  applied_at TIMESTAMPTZ NOT NULL DEFAULT now());"

for f in $(ls "$DIR"/V*.sql | sort); do
  v="$(basename "$f" .sql)"
  n="$("${SQL[@]}" --format=csv -e "SELECT count(*) FROM bank.schema_migrations WHERE version='$v'" | tail -n1)"
  if [ "$n" = "0" ]; then
    echo ">> applying $v"
    "${SQL[@]}" -f "$f"
    "${SQL[@]}" -e "INSERT INTO bank.schema_migrations (version) VALUES ('$v')"
  else
    echo ">> skipping $v (already applied)"
  fi
done
echo "Migrations done."
