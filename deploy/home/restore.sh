#!/usr/bin/env bash
# ABOUTME: Replaces the database with the contents of a dump, then starts the site again.
# ABOUTME: Usage: restore.sh <file.dump> --replace-everything
set -euo pipefail
cd "$(dirname "$0")"

dump=${1:-}
if [ ! -s "$dump" ] || [ "${2:-}" != "--replace-everything" ]; then
  echo "usage: $0 <file.dump> --replace-everything" >&2
  echo "Everything in the current database is replaced. Give the dump as an absolute path or one from $PWD." >&2
  exit 2
fi

exec 9>.update.lock
flock -n 9 || { echo "an update is running; try again in a few minutes" >&2; exit 1; }

docker compose up --detach --wait postgres
docker compose exec -T postgres pg_restore --list < "$dump" > /dev/null

# Loaded beside the current database, so that one is still there if the dump turns out to be bad.
psql() { docker compose exec -T postgres psql -U hangar_bay -d postgres -v ON_ERROR_STOP=1 -qc "$1"; }
psql 'DROP DATABASE IF EXISTS hangar_bay_restored'
psql 'CREATE DATABASE hangar_bay_restored'
docker compose exec -T postgres pg_restore -U hangar_bay -d hangar_bay_restored \
  --no-owner --no-acl --single-transaction < "$dump"

docker compose stop api
psql 'DROP DATABASE hangar_bay WITH (FORCE)'
psql 'ALTER DATABASE hangar_bay_restored RENAME TO hangar_bay'
# Brings an older dump up to the schema of the installed version before the site starts.
docker compose up --detach
docker compose exec -T postgres vacuumdb -U hangar_bay -d hangar_bay --analyze-only --quiet
echo "restored $dump"
