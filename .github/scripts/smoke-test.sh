#!/usr/bin/env bash
# CI smoke test for a built app image (ci.yml and publish.yml): the scraper imports, and the feed
# server starts and passes the image's own HEALTHCHECK (a 2xx from /health). Usage:
# .github/scripts/smoke-test.sh <image>
set -euo pipefail

image="${1:?usage: $0 <image>}"
docker run --rm "$image" python -c "import scraper; print('import ok')"
# network=host: the feed binds 127.0.0.1 by default, same as the compose service. The healthcheck runs
# every second here rather than every 30.
docker run --rm -d --name app --network host --health-interval=1s --health-start-period=0s "$image"
trap 'docker rm -f app >/dev/null' EXIT
status=""
for _ in $(seq 1 30); do
  status="$(docker inspect -f '{{.State.Health.Status}}' app)"
  [ "$status" = healthy ] && exit 0
  sleep 1
done
echo "the feed server's healthcheck didn't pass within 30s (status: $status)" >&2
docker logs app >&2
exit 1
