"""The developer tools' command-line entry points (app/devtools/): export_openapi, promote_dump and
new_profile's subcommands, against tests/dockerhost.py's docker and sudo stand-ins, a scratch profile
directory and stdin; nothing touches docker or a device."""

import io
import runpy
import sys
import types
from pathlib import Path

import igprofiles
import pytest
from devtools import check_new_builds, export_openapi, new_profile, promote_dump, resource_ids

from tests.dockerhost import ROOTLESS, SUDO_DOCKER, DockerHost
from tests.support import FEED_445


@pytest.mark.parametrize(
    "module",
    [
        pytest.param(m, id=m.__name__.rpartition(".")[2])
        for m in (new_profile, promote_dump, check_new_builds, export_openapi, resource_ids)
    ],
)
def test_each_tool_runs_as_a_script(
    module: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Run as `python -m devtools.<tool> ...`, the `__main__` block hands the command line to main() and
    exits with its return code (--help exits 0 from argparse)."""
    monkeypatch.setattr(sys, "argv", [module.__name__, "--help"])
    exit_info: pytest.ExceptionInfo[SystemExit]
    with (
        pytest.warns(RuntimeWarning, match="found in sys.modules"),  # imported already, as it is here
        pytest.raises(SystemExit) as exit_info,
    ):
        runpy.run_module(module.__name__, run_name="__main__")
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith("usage: ")


# --- export_openapi -----------------------------------------------------------------------------


def test_export_openapi_check_passes_on_the_committed_spec() -> None:
    assert export_openapi.main(["--check"]) == 0


def test_export_openapi_writes_and_detects_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec: Path = tmp_path / "docs" / "openapi.json"
    spec.parent.mkdir()
    monkeypatch.setattr(export_openapi, "ROOT", tmp_path)
    monkeypatch.setattr(export_openapi, "SPEC", spec)
    assert export_openapi.main(["--check"]) == 1  # missing counts as out of date
    assert export_openapi.main([]) == 0 and spec.read_text().startswith("{")
    assert export_openapi.main(["--check"]) == 0
    spec.write_text("{}\n")
    assert export_openapi.main(["--check"]) == 1
    assert "is out of date" in capsys.readouterr().out


# --- promote_dump -------------------------------------------------------------------------------


def test_promote_dump_main_promotes_and_rerecords(
    scratch_profiles: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(promote_dump, "ROOT", tmp_path)
    new_profile.fork("499.0.0.34.72")  # a scratch profile for the fixture to land in
    promote_dump.main([str(FEED_445), "v499", "feed_499"])
    out: str = capsys.readouterr().out
    assert "wrote igprofiles/v499/fixtures/feed_499.xml (+ .expected.json):" in out
    assert "2 post(s)" in out and "Review before committing" in out
    expected: Path = scratch_profiles / "v499" / "fixtures" / "feed_499.expected.json"
    recorded: str = expected.read_text()
    expected.write_text("{}")
    promote_dump.main(["--update", "v499"])
    assert "wrote igprofiles/v499/fixtures/feed_499.expected.json" in capsys.readouterr().out
    assert expected.read_text() == recorded


def test_promote_dump_main_exits_with_the_scrubbing_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def promote(dump: Path, profile: str, name: str) -> promote_dump.Promoted:
        raise ValueError("pseudonymizing changed what the parsers find")

    monkeypatch.setattr(promote_dump, "promote", promote)
    with pytest.raises(SystemExit, match="pseudonymizing changed"):
        promote_dump.main([str(FEED_445), "v424", "feed_445"])


# --- new_profile --------------------------------------------------------------------------------


def test_read_host_state_asks_docker_and_proc(docker_host: DockerHost) -> None:
    docker_host.stage(redroid_mem="1.2GiB / 3GiB", host_available_mib=4096)
    state: new_profile.HostState = new_profile.read_host_state()
    assert (state.redroid_running, state.app_running, state.redroid_mem) == (True, False, "1.2GiB / 3GiB")
    assert (state.host_available_mib, state.docker) == (4096, new_profile.DOCKER)


def test_host_state_reaches_a_rootless_hosts_system_daemon_through_sudo(docker_host: DockerHost) -> None:
    docker_host.stage(ROOTLESS)
    state: new_profile.HostState = new_profile.read_host_state()
    assert state.docker == SUDO_DOCKER and state.redroid_running
    assert (
        docker_host.sudo_calls()[0]
        == f"sudo {' '.join(SUDO_DOCKER[1:])} inspect -f {{{{.State.Running}}}} ig-redroid"
    )


def test_host_state_falls_back_to_plain_docker_when_the_script_cannot_run(
    docker_host: DockerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(new_profile, "SYSTEM_DOCKER", tmp_path / "missing.sh")
    assert new_profile.read_host_state().docker == new_profile.DOCKER


def test_output_is_empty_when_the_command_cannot_run() -> None:
    assert new_profile._output(["/nonexistent/instadroid-test-binary"]) == ""
    assert new_profile._output(["sh", "-c", "echo hello"]) == "hello"


def test_run_logged_streams_and_appends_to_the_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log: Path = tmp_path / "baseline.log"
    assert new_profile._run_logged(["sh", "-c", "echo one; echo two"], log) == 0
    assert "one\ntwo" in capsys.readouterr().out
    assert log.read_text().endswith("one\ntwo\n") and log.read_text().startswith("$ sh -c")


@pytest.mark.usefixtures("dev_dirs")
def test_restore_refuses_without_a_device_asks_first_and_installs_the_default_build(
    docker_host: DockerHost, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    docker_host.stage(redroid_running=False, redroid_mem="")
    assert new_profile.restore(yes=True) == 1
    assert "redroid isn't running" in capsys.readouterr().out

    docker_host.stage()
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    assert new_profile.restore() == 1 and docker_host.compose_calls() == []  # declined
    assert new_profile.restore(yes=True) == 0
    assert docker_host.compose_calls()[0][-2:] == ["install", igprofiles.DEFAULT_BUILD]


@pytest.mark.usefixtures("dev_dirs", "scratch_profiles")
def test_new_profile_main_dispatches_and_reports_errors(
    docker_host: DockerHost, capsys: pytest.CaptureFixture[str]
) -> None:
    assert new_profile.main(["check", "445.0.0.45.83"]) == 1  # nothing captured
    assert "No captured screens" in capsys.readouterr().out
    assert new_profile.main(["promote", "445.0.0.45.83"]) == 1
    assert new_profile.main(["validate", "446.0.0.49.77"]) == 0  # already validated
    assert "already validated" in capsys.readouterr().out
    assert new_profile.main(["fork", "440.1.0.46.86"]) == 2  # v424 exists: an error, nothing written
    assert "error:" in capsys.readouterr().err
    docker_host.stage(app_running=True)
    assert new_profile.main(["baseline", "445.0.0.45.83", "--yes"]) == 1
    assert (
        new_profile.main(["restore", "--yes"]) == 1
    )  # the app service is running: refused before any install
    assert docker_host.compose_calls() == []
