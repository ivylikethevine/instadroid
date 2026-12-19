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


def _stub_env(tmp_path: Path, security: str | None) -> dict[str, str]:
    """PATH with stand-ins for docker and sudo: `docker info` answers `security` (fails for None),
    `docker compose ps` lists app as running, and anything else echoes its command line."""
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    info: str = f"echo '{security}'" if security is not None else "exit 1"
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\nif [ "$1" = info ]; then {info}; exit; fi\n'
        'case "$*" in "compose ps --status running --services") echo app; exit ;; esac\n'
        'echo "docker $*"\n'
    )
    (bin_dir / "sudo").write_text('#!/bin/sh\necho "sudo $*"\n')
    stub: Path
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def _bash(args: list[str], env: dict[str, str]) -> list[str]:
    done: subprocess.CompletedProcess[str] = subprocess.run(
        args, env=env, capture_output=True, text=True, timeout=30, check=True
    )
    return done.stdout.splitlines()


def run_sourced(tmp_path: Path, security: str | None) -> list[str]:
    """Source the file with stand-ins for docker and sudo, run `docker compose ps`, and give what the
    script printed: $docker_cmd, then the command line each stand-in got."""
    script: str = f'. "{ROOT}/scripts/system-docker.sh"; echo "$docker_cmd"; docker compose ps'
    return _bash(["bash", "-euo", "pipefail", "-c", script], _stub_env(tmp_path, security))


@pytest.mark.parametrize("security", [ROOTED, None], ids=["rooted", "unreachable"])
def test_a_rooted_host_runs_docker_as_it_is(tmp_path: Path, security: str | None) -> None:
    assert run_sourced(tmp_path, security) == ["docker", "docker compose ps"]


def test_a_rootless_daemon_sends_the_calls_through_sudo(tmp_path: Path) -> None:
    assert run_sourced(tmp_path, ROOTLESS) == [
        "sudo docker",
        "sudo env -u DOCKER_HOST -u DOCKER_CONTEXT docker compose ps",
    ]


@pytest.mark.parametrize(
    ("security", "words"),
    [
        (ROOTED, ["docker"]),
        (ROOTLESS, ["sudo", "env", "-u", "DOCKER_HOST", "-u", "DOCKER_CONTEXT", "docker"]),
    ],
    ids=["rooted", "rootless"],
)
def test_print_gives_the_command_one_word_a_line(tmp_path: Path, security: str, words: list[str]) -> None:
    env: dict[str, str] = _stub_env(tmp_path, security)
    assert _bash(["bash", f"{ROOT}/scripts/system-docker.sh", "--print"], env) == words


def test_run_without_print_is_a_usage_error(tmp_path: Path) -> None:
    raised: pytest.ExceptionInfo[subprocess.CalledProcessError]
    with pytest.raises(subprocess.CalledProcessError) as raised:
        _bash(["bash", f"{ROOT}/scripts/system-docker.sh"], _stub_env(tmp_path, ROOTED))
    assert raised.value.returncode == 2


def test_service_running_reads_compose(tmp_path: Path) -> None:
    script: str = (
        f'. "{ROOT}/scripts/system-docker.sh"; service_running app && echo app;'
        " service_running redroid || echo no-redroid; pwd"
    )
    assert _bash(["bash", "-euo", "pipefail", "-c", script], _stub_env(tmp_path, ROOTED)) == [
        "app",
        "no-redroid",
        str(ROOT),  # the repository root, whatever the caller's folder
    ]
