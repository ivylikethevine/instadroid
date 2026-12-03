"""scripts/system-docker.sh, which the host scripts source: plain `docker` on a host whose daemon runs as
root, and the system's daemon through sudo where `docker` reaches a rootless one. Both commands are
stand-ins on PATH; nothing here runs Docker or sudo."""

import os
import subprocess
from pathlib import Path

import pytest
from devtools import ROOT

ROOTED: str = '["name=seccomp,profile=builtin","name=cgroupns"]'
ROOTLESS: str = '["name=seccomp,profile=builtin","name=rootless","name=cgroupns"]'


def run_sourced(tmp_path: Path, security: str | None) -> list[str]:
    """Source the file with stand-ins for docker and sudo, run `docker compose ps`, and give what the
    script printed: $docker_cmd, then the command line each stand-in got."""
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    info: str = f"echo '{security}'" if security is not None else "exit 1"
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\nif [ "$1" = info ]; then {info}; exit; fi\necho "docker $*"\n'
    )
    (bin_dir / "sudo").write_text('#!/bin/sh\necho "sudo $*"\n')
    stub: Path
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    script: str = f'. "{ROOT}/scripts/system-docker.sh"; echo "$docker_cmd"; docker compose ps'
    env: dict[str, str] = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    done: subprocess.CompletedProcess[str] = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return done.stdout.splitlines()


@pytest.mark.parametrize("security", [ROOTED, None], ids=["rooted", "unreachable"])
def test_a_rooted_host_runs_docker_as_it_is(tmp_path: Path, security: str | None) -> None:
    assert run_sourced(tmp_path, security) == ["docker", "docker compose ps"]


def test_a_rootless_daemon_sends_the_calls_through_sudo(tmp_path: Path) -> None:
    assert run_sourced(tmp_path, ROOTLESS) == [
        "sudo docker",
        "sudo env -u DOCKER_HOST -u DOCKER_CONTEXT docker compose ps",
    ]
