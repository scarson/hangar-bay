#!/usr/bin/env bash
# ABOUTME: Starts the stack with throwaway settings and checks the pages, the API and a backup and restore.
# ABOUTME: Usage: check-stack.sh <image tag>. For CI; it uses its own project, never a real installation's.
set -euo pipefail
cd "$(dirname "$0")"

if [ -e .env ]; then
  echo "there is a .env here, so this is a real installation; not touching it" >&2
  exit 2
fi
# Containers, volumes and image tags all carry this name. Without it, a run from a second copy of the
# repository would act on the real installation, and clean up by deleting its database.
export COMPOSE_PROJECT_NAME=hangar-bay-check
export SKIP_PULL=yes
umask 077
cat > .env <<SETTINGS
PUBLIC_ORIGIN=https://stack-check.invalid
TUNNEL_TOKEN=unused
POSTGRES_PASSWORD=$(openssl rand -hex 32)
METRICS_TOKEN=$(openssl rand -hex 32)
ESI_USER_AGENT=hangar-bay-stack-check
ESI_CLIENT_ID=stack-check
ESI_CLIENT_SECRET=stack-check
TOKEN_CIPHER_KEYS=$(openssl rand -base64 32 | tr '+/' '-_')
HANGAR_BAY_VERSION=$1
SETTINGS

finish() {
  status=$?
  [ $status = 0 ] || docker compose logs --tail 60 migrate api web || true
  docker compose down --volumes --timeout 5 >/dev/null 2>&1 || true
  docker image rm hangar-bay-check-api:installed hangar-bay-check-web:installed >/dev/null 2>&1 || true
  rm -rf .env .update.lock .installing backups check-override.yml
  exit $status
}
trap finish EXIT

# The tunnel needs a real token, so an idle container stands in for it.
cat > check-override.yml <<OVERRIDE
services:
  cloudflared: { image: "caddy:2-alpine", command: sleep infinity }
OVERRIDE
export COMPOSE_FILE=compose.yml:check-override.yml
export COMPOSE_PROGRESS=quiet

site=http://127.0.0.1:8080
expect() { # expect <status> <path>
  local got
  got=$(curl -s -o /dev/null -w '%{http_code}' "$site$2")
  [ "$got" = "$1" ] || { echo "$2 answered $got, expected $1" >&2; exit 1; }
}
./update.sh
expect 200 /
expect 200 /contracts/123
expect 404 /assets/missing.js
expect 200 "$(curl -fsS "$site/" | grep -o '/assets/[^"]*\.js' | head -1)"
expect 200 /api/v1/contracts/
expect 401 /api/v1/metrics

sql() { docker compose exec -T postgres psql -U hangar_bay -d hangar_bay -v ON_ERROR_STOP=1 -Atqc "$1"; }
sql "CREATE TABLE restore_check AS SELECT 1 AS present"
./backup.sh check
sql "DROP TABLE restore_check"
./restore.sh backups/check.dump --replace-everything
[ "$(sql "SELECT present FROM restore_check")" = 1 ]
echo "the stack works"
