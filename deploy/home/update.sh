#!/usr/bin/env bash
# ABOUTME: Installs the published release if it differs from what is running, and checks that it works.
# ABOUTME: Run by hand for the first start, then every five minutes by hangar-bay-update.timer.
set -euo pipefail
cd "$(dirname "$0")"

exec 9>.update.lock
flock -n 9 || { echo "another update or restore is running"; exit 0; }

docker compose pull --quiet api web

images=$(docker compose config --images)
api_image=$(grep -m1 '/hangar-bay-api:' <<<"$images")
web_image=$(grep -m1 '/hangar-bay-web:' <<<"$images")
revision() { docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$1"; }
commit=$(revision "$api_image")
if [ "$commit" != "$(revision "$web_image")" ]; then
  echo "the two images are from different commits, so a release is still being published; trying again later"
  exit 0
fi

running_commit() {
  local id
  id=$(docker compose ps --quiet "$1")
  [ -z "$id" ] || docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$id"
}
running=$(running_commit api)

is_ready() {
  curl -fsS --max-time 5 http://127.0.0.1:8080/api/v1/ready 2>/dev/null | grep -q "\"commit\":\"$commit\""
}

if [ "$running" = "$commit" ] && [ "$(running_commit web)" = "$commit" ]; then
  is_ready && exit 0
  echo "$commit is installed but not ready; see: docker compose logs api" >&2
  exit 1
fi

echo "installing $commit (running: ${running:-nothing})"
# Named after the commit, so a release that keeps failing makes one backup and not one per attempt.
if [ -n "$(docker compose ps --quiet postgres)" ]; then
  ./backup.sh "before-$commit"
fi

# On its own, before anything is replaced: `up` recreates the site's containers first and only then
# runs migrations, so a migration that failed there would leave the site down.
docker compose run --rm migrate
docker compose up --detach --remove-orphans

for _ in $(seq 1 60); do
  if is_ready; then
    echo "running $commit"
    docker image prune --force >/dev/null
    exit 0
  fi
  sleep 2
done
echo "installed $commit, but it did not report ready within two minutes; see: docker compose logs api" >&2
exit 1
