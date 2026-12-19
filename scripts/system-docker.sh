# shellcheck shell=bash
# The Docker daemon redroid runs under, for the host scripts and devtools/new_profile.py. redroid needs a
# daemon that runs as root (a privileged container with the host's binder). Where `docker` reaches a
# rootless one, docker calls go to the system's through sudo instead; on any other host they run as
# they are, with no sudo.
#
# Sourced by a host script: it moves to the repository root ($root), and its docker calls reach that
# daemon. $docker_cmd is the command to print in a message, and $docker_security the account's
# `docker info` security options (empty when that daemon can't be reached).
#
#   bash scripts/system-docker.sh --print   # the command, one word a line, for a caller in another language
# shellcheck disable=SC2034 # read by the sourcing script
docker_security="$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null || true)"
docker_words=(docker)
case "$docker_security" in
*name=rootless*)
  # Without the variables that point the client at the account's own daemon, whatever sudo keeps.
  docker_words=(sudo env -u DOCKER_HOST -u DOCKER_CONTEXT docker)
  ;;
esac

# `return` succeeds only in a sourced file.
if ! (return 0 2>/dev/null); then
  [ "${1:-}" = --print ] || {
    echo "usage: bash scripts/system-docker.sh --print   (or source it from a host script)" >&2
    exit 2
  }
  printf '%s\n' "${docker_words[@]}"
  exit 0
fi

docker_cmd=docker
if [ "${#docker_words[@]}" -gt 1 ]; then
  docker_cmd="sudo docker"
  docker() { "${docker_words[@]}" "$@"; }
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root" || exit 2

# service_running <service>: whether that compose service has a running container
service_running() {
  docker compose ps --status running --services 2>/dev/null | grep -x -- "$1" >/dev/null
}
