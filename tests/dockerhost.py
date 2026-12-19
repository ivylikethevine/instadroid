"""Stand-ins for `docker` and `sudo` on PATH, answering from the state a test stages: what
scripts/system-docker.sh, devtools/new_profile.py and the host scripts see of a Docker host. Nothing here runs
Docker or sudo.

The docker stand-in answers `info` with the staged security options (failing when none are staged: no daemon),
`inspect` with whether the named container runs, `stats` with redroid's memory, and `compose ps --status running
--services` with the running services; every other `compose` call is logged and exits with the staged status.
sudo logs its command line and runs it."""

from collections.abc import Iterable
from pathlib import Path
from typing import Unpack

from devtools.new_profile import HostState

from tests.profilecli import HostChanges, host_state
from tests.support import stub_commands

ROOTED: str = '["name=seccomp,profile=builtin","name=cgroupns"]'
ROOTLESS: str = '["name=seccomp,profile=builtin","name=rootless","name=cgroupns"]'
SUDO_DOCKER: tuple[str, ...] = ("sudo", "env", "-u", "DOCKER_HOST", "-u", "DOCKER_CONTEXT", "docker")

_DOCKER: str = """#!/bin/sh
state="{state}"
case "$1" in
info) [ -e "$state/security" ] || exit 1; cat "$state/security" ;;
inspect) for container; do :; done; cat "$state/$container.running" ;;
stats) cat "$state/mem" ;;
compose)
  if [ "$*" = "compose ps --status running --services" ]; then cat "$state/services"; exit; fi
  echo "$*" >>"$state/compose.log"
  exit "$(cat "$state/compose.exit")" ;;
*) exit 1 ;;
esac
"""
_SUDO: str = """#!/bin/sh
echo "sudo $*" >>"{state}/sudo.log"
exec "$@"
"""


class DockerHost:
    def __init__(self, folder: Path) -> None:
        self.state: Path = folder / "state"
        self.state.mkdir(parents=True)
        self.bin: Path = stub_commands(
            folder / "bin",
            {"docker": _DOCKER.format(state=self.state), "sudo": _SUDO.format(state=self.state)},
        )
        self.meminfo: Path = self.state / "meminfo"
        self.stage()

    def stage(
        self,
        security: str | None = ROOTED,
        services: Iterable[str] = (),
        compose_exit: int = 0,
        **changes: Unpack[HostChanges],
    ) -> None:
        """A host whose daemon reports `security` (None: unreachable) and whose containers are as
        profilecli.host_state(**changes) has them: healthy unless changed."""
        host: HostState = host_state(**changes)
        files: dict[str, str] = {
            "ig-redroid.running": "true" if host.redroid_running else "false",
            "ig-app.running": "true" if host.app_running else "false",
            "mem": f"{host.redroid_mem}\n",
            "meminfo": f"MemAvailable: {host.host_available_mib * 1024} kB\n",
            "services": "".join(f"{s}\n" for s in services),
            "compose.exit": str(compose_exit),
        }
        name: str
        text: str
        for name, text in files.items():
            (self.state / name).write_text(text)
        for name in ("security", "compose.log", "sudo.log"):
            (self.state / name).unlink(missing_ok=True)
        if security is not None:
            (self.state / "security").write_text(f"{security}\n")

    def compose_calls(self) -> list[list[str]]:
        """The arguments of each logged `docker compose` call, in order."""
        log: Path = self.state / "compose.log"
        return [line.split() for line in log.read_text().splitlines()] if log.exists() else []

    def sudo_calls(self) -> list[str]:
        log: Path = self.state / "sudo.log"
        return log.read_text().splitlines() if log.exists() else []
