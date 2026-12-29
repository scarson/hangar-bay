# shellcheck shell=bash
# ABOUTME: Shared by update.sh and restore.sh: fetches the wanted release and installs it.
# ABOUTME: The site runs the local `installed` tags, which move only after a migration has succeeded.

registry=ghcr.io/scarson/hangar-bay
project=${COMPOSE_PROJECT_NAME:-hangar-bay}
version=$(sed -n 's/^HANGAR_BAY_VERSION=//p' .env | tail -1)
version=${version:-release}

label() { docker image inspect --format "{{index .Config.Labels \"$2\"}}" "$1" 2>/dev/null || true; }

lock_or_exit() { # lock_or_exit <exit status if something else holds the lock>
  exec 9>.update.lock
  flock -n 9 || { echo "another update or restore is running" >&2; exit "$1"; }
}

# Sets `commit`. Returns 1 if the two images do not belong together yet, and ends the script if they
# cannot be downloaded: bash ignores `set -e` in a function that is called as a condition.
fetch_release() {
  if [ "${SKIP_PULL:-}" != yes ]; then
    docker pull --quiet "$registry-api:$version" >/dev/null || exit 1
    docker pull --quiet "$registry-web:$version" >/dev/null || exit 1
  fi
  commit=$(label "$registry-api:$version" org.opencontainers.image.revision)
  if [ -z "$commit" ] || [ "$commit" != "$(label "$registry-web:$version" org.opencontainers.image.revision)" ]; then
    echo "the two images are from different commits, so a release is still being published; try again later"
    return 1
  fi
  local wanted
  wanted=$(label "$registry-api:$version" hangar-bay.compose-sha256)
  if [ -n "$wanted" ] && [ "$wanted" != "$(sha256sum compose.yml | cut -d' ' -f1)" ]; then
    echo "$commit was built for another version of compose.yml, so it is not installed. Run:" >&2
    echo "  git fetch origin && git checkout --detach $commit && ./update.sh" >&2
    exit 1
  fi
}

# On its own and before install_release: `docker compose up` replaces the containers before it runs a
# migration they depend on, so one that failed there would leave the site down (DEPLOY-11).
migrate_with_release() {
  HANGAR_BAY_MIGRATION_IMAGE=$registry-api:$version docker compose run --rm migrate
}

install_release() {
  docker tag "$registry-api:$version" "$project-api:installed"
  docker tag "$registry-web:$version" "$project-web:installed"
  start_site
}

start_site() {
  docker compose up --detach --remove-orphans
  for _ in $(seq 1 60); do
    if site_works; then
      echo "running $commit"
      return
    fi
    sleep 2
  done
  echo "$commit is installed, but the site or its tunnel did not come up within two minutes." >&2
  echo "See: docker compose logs --tail 100 api cloudflared" >&2
  exit 1
}

site_works() {
  docker compose ps --status running --services | grep -qx cloudflared \
    && curl -fsS --max-time 5 http://127.0.0.1:8080/api/v1/ready 2>/dev/null | grep -q "\"commit\":\"$commit\""
}
