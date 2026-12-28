#!/usr/bin/env bash
# ABOUTME: Replaces the database with the contents of a dump, then installs the version named in .env.
# ABOUTME: Usage: restore.sh <file.dump> --replace-everything
set -euo pipefail
cd "$(dirname "$0")"

dump=${1:-}
if [ ! -s "$dump" ] || [ "${2:-}" != "--replace-everything" ]; then
  echo "usage: $0 <file.dump> --replace-everything" >&2
  echo "Everything in the current database is replaced. Give the dump as an absolute path or one from $PWD." >&2
  echo "To undo a release, first set HANGAR_BAY_VERSION in .env to the commit before it." >&2
  exit 2
fi
. ./release.sh

lock_or_exit 1
fetch_release

docker compose up --detach --wait postgres
docker compose exec -T postgres pg_restore --list < "$dump" > /dev/null

# Loaded beside the current database, so that one is still there if the dump turns out to be bad.
psql() { docker compose exec -T postgres psql -U hangar_bay -d postgres -v ON_ERROR_STOP=1 -qc "$1"; }
psql 'DROP DATABASE IF EXISTS hangar_bay_restored'
psql 'CREATE DATABASE hangar_bay_restored'
docker compose exec -T postgres pg_restore -U hangar_bay -d hangar_bay_restored \
  --no-owner --no-acl --single-transaction < "$dump"

docker compose stop api
psql 'DROP DATABASE IF EXISTS hangar_bay WITH (FORCE)'
psql 'ALTER DATABASE hangar_bay_restored RENAME TO hangar_bay'
rm -f .installing
echo "loaded $dump; starting $commit"
# Its migrations also bring an older dump up to date.
migrate_with_release
install_release
docker compose exec -T postgres vacuumdb -U hangar_bay -d hangar_bay --analyze-only --quiet
