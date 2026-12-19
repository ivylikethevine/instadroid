#!/usr/bin/env bash
# Runs the scraper loop and the feed server as two processes in one container. If either dies,
# both are torn down and the container exits with its status, so a restart policy actually
# restarts a clean pair instead of leaving one half running alone.
set -euo pipefail

# Signal one of this shell's own jobs: refuse a PID of 1 or less (a group, every process, init)
# and any PID not in `jobs -p`, which `wait` drops once it has reaped that job and its number is
# free for another process to take.
stop_pid() {
  local pid="$1" job
  [[ "$pid" =~ ^[0-9]+$ ]] && ((pid > 1)) || return 1
  for job in $(jobs -p); do
    if [[ "$job" == "$pid" ]]; then
      kill "$pid" 2>/dev/null || true
      return 0
    fi
  done
  return 1
}

# Signal every job still running.
stop_jobs() {
  local job
  for job in $(jobs -p); do
    stop_pid "$job" || true
  done
}

main() {
  uvicorn feedserver:app --host "${FEED_HOST:-127.0.0.1}" --port "${FEED_PORT:-8000}" &
  python -u scraper.py &

  trap stop_jobs TERM INT

  local code=0
  wait -n || code=$?
  stop_jobs
  exit "$code"
}

# `return` succeeds only in a sourced file, which is how the tests load the functions above.
if ! (return 0 2>/dev/null); then
  main
fi
