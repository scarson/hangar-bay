#!/usr/bin/env bash
# ABOUTME: Installs the published release if it differs from the installed one, and checks that it works.
# ABOUTME: Run by hand for the first start, then every five minutes by hangar-bay-update.timer.
set -euo pipefail
cd "$(dirname "$0")"
. ./release.sh

lock_or_exit 0
fetch_release || exit 0

installed=$(label "$project-api:installed" org.opencontainers.image.revision)
if [ "$installed" = "$commit" ] && [ "$(label "$project-web:installed" org.opencontainers.image.revision)" = "$commit" ]; then
  site_works || start_site
  exit 0
fi

echo "installing $commit (installed: ${installed:-nothing})"
# The marker says that the backup for this release exists and that its migration may have run. After
# an interruption in between, a second backup would replace the good one with migrated data.
if [ -n "$installed" ] && [ "$(cat .installing 2>/dev/null)" != "$commit" ]; then
  docker compose up --detach --wait postgres
  ./backup.sh "before-$commit"
  echo "$commit" > .installing
fi
# A failed migration is undone as a whole, so the next attempt may take a fresh backup.
migrate_with_release || { rm -f .installing; exit 1; }
install_release
rm -f .installing
docker image prune --force >/dev/null
