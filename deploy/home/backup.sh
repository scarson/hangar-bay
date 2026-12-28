#!/usr/bin/env bash
# ABOUTME: Writes a compressed dump of the database to backups/ and deletes old ones.
# ABOUTME: Usage: backup.sh [name]. Without a name it is a dated daily backup.
set -euo pipefail
cd "$(dirname "$0")"

keep_days=14
name=${1:-daily-$(date -u +%Y-%m-%d)}
umask 077
mkdir -p backups
target=backups/$name.dump

# Written under another name first, so a dump that was cut short never looks like a good one.
trap 'rm -f "$target.partial"' EXIT
docker compose exec -T postgres pg_dump -U hangar_bay -d hangar_bay --format=custom > "$target.partial"
docker compose exec -T postgres pg_restore --list < "$target.partial" > /dev/null
mv "$target.partial" "$target"
echo "wrote $target ($(du -h "$target" | cut -f1))"

find backups -name '*.dump' -mtime "+$keep_days" -delete
