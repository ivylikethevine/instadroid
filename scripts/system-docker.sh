# shellcheck shell=bash
# Sourced by the host scripts, not run. redroid needs a Docker daemon that runs as root (a privileged
# container with the host's binder). Where `docker` reaches a rootless daemon, the sourcing script's
# docker calls go to the system's through sudo instead; on any other host they run as they are, with
# no sudo. $docker_cmd is the command to print in a message.
# shellcheck disable=SC2034 # read by the sourcing script
docker_cmd=docker
case "$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null || true)" in
*name=rootless*)
  docker_cmd="sudo docker"
  # Without the variables that point the client at the account's own daemon, whatever sudo keeps.
  docker() { sudo env -u DOCKER_HOST -u DOCKER_CONTEXT docker "$@"; }
  ;;
esac
