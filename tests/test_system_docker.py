"""scripts/system-docker.sh, which the host scripts source: plain `docker` on a host whose daemon runs as
root, and the system's daemon through sudo where `docker` reaches a rootless one. docker and sudo are
tests/dockerhost.py's stand-ins; nothing here runs Docker or sudo."""

import subprocess

import pytest
from devtools import ROOT
from devtools.new_profile import SYSTEM_DOCKER

from tests.dockerhost import ROOTED, ROOTLESS, SUDO_DOCKER, DockerHost
from tests.support import path_first, source_and_run


@pytest.fixture(scope="module")
def host(tmp_path_factory: pytest.TempPathFactory) -> DockerHost:
    """The stand-ins, written once; each test stages the host it needs."""
    return DockerHost(tmp_path_factory.mktemp("docker-host"))


def _print(host: DockerHost) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SYSTEM_DOCKER), "--print"],
        env=path_first(host.bin),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    ("security", "docker_cmd", "sudo"),
    [
        (ROOTED, "docker", []),
        (None, "docker", []),
        (ROOTLESS, "sudo docker", ["sudo env -u DOCKER_HOST -u DOCKER_CONTEXT docker compose ps"]),
    ],
    ids=["rooted", "unreachable", "rootless"],
)
def test_sourced_its_docker_calls_reach_the_daemon_redroid_needs(
    host: DockerHost, security: str | None, docker_cmd: str, sudo: list[str]
) -> None:
    host.stage(security)
    snippet: str = 'echo "$docker_cmd"; docker compose ps'
    assert source_and_run(SYSTEM_DOCKER, snippet, path_first(host.bin)) == [docker_cmd]
    assert host.compose_calls() == [["compose", "ps"]]
    assert host.sudo_calls() == sudo


@pytest.mark.parametrize(
    ("security", "words"), [(ROOTED, ["docker"]), (ROOTLESS, list(SUDO_DOCKER))], ids=["rooted", "rootless"]
)
def test_print_gives_the_command_one_word_a_line(host: DockerHost, security: str, words: list[str]) -> None:
    host.stage(security)
    assert _print(host).stdout.splitlines() == words


def test_run_without_print_is_a_usage_error(host: DockerHost) -> None:
    host.stage()
    done: subprocess.CompletedProcess[str] = subprocess.run(
        ["bash", str(SYSTEM_DOCKER)], env=path_first(host.bin), capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 2


def test_service_running_reads_compose(host: DockerHost) -> None:
    host.stage(services=["app"])
    snippet: str = "service_running app && echo app; service_running redroid || echo no-redroid; pwd"
    assert source_and_run(SYSTEM_DOCKER, snippet, path_first(host.bin)) == [
        "app",
        "no-redroid",
        str(ROOT),  # the repository root, whatever the caller's folder
    ]
