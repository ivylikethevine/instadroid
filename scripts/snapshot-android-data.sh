#!/usr/bin/env bash
# Snapshot redroid's /data volume (local/data/android): the logged-in Instagram session, installed
# apps and Android's own state, i.e. the expensive thing to lose. Take one before changing the redroid
# image or replacing Instagram, or before a risky recovery step from CLAUDE.md or docs/INCIDENTS.md.
#
#   scripts/snapshot-android-data.sh            # writes local/data/backups/android-<utc>.tar.gz
#   scripts/snapshot-android-data.sh --keep 3   # and keeps only the 3 newest snapshots
#
# redroid must be stopped (`docker compose stop redroid app`): copying a live /data would capture
# half-written databases. The files are owned by Android's uids, so the archive is written from a
# throwaway root container of the app image rather than by the host user. Restore by stopping
# redroid, moving local/data/android aside, and extracting the archive into local/data.
set -euo pipefail

keep=0
if [ "${1:-}" = "--keep" ]; then
  keep="${2:?--keep needs a number}"
fi

# shellcheck source=system-docker.sh
. "$(dirname "$0")/system-docker.sh"

if service_running redroid; then
  echo "redroid is running; stop it first: $docker_cmd compose stop redroid app" >&2
  exit 1
fi
if [ ! -d local/data/android ]; then
  echo "no local/data/android to snapshot" >&2
  exit 1
fi

name="android-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
echo "writing local/data/backups/$name (this can take a few minutes)"
parts=(android)
[ ! -e local/data/android.image ] || parts+=(android.image)
# local/data is root-owned (the init service creates it), so backups/ is made in the container too, and
# with --keep the snapshots past the newest $keep are removed in the same container.
# shellcheck disable=SC2016 # expanded by the container's sh, from its arguments
docker compose run --rm --no-deps --user 0:0 --entrypoint sh -v "$root/local/data:/data" init -c '
  n="$1" keep="$2"
  shift 2
  mkdir -p /data/backups && tar -czf "/data/backups/$n" -C /data "$@" || exit
  [ "$keep" -gt 0 ] || exit 0
  ls -1t /data/backups/android-*.tar.gz | tail -n +"$((keep + 1))" | while read -r old; do
    echo "removing old snapshot local/data/backups/${old##*/}"
    rm -f "$old"
  done' sh "$name" "$keep" "${parts[@]}"
ls -lh "local/data/backups/$name"
