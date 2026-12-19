"""app/entrypoint.sh: it signals only its own jobs still running, refuses any other target, and exits
with the status of the first process to end. uvicorn and python are stand-ins on PATH; `kill` is a
recording shell function wherever a test hands the helper a PID that is not its own child."""

import os
import subprocess
import time
from pathlib import Path

import pytest
from devtools import ROOT

ENTRYPOINT: Path = ROOT / "app" / "entrypoint.sh"


def run_bash(script: str, env: dict[str, str] | None = None) -> list[str]:
    """Run `script` in bash with the entrypoint sourced (its main not run) and give its lines."""
    done: subprocess.CompletedProcess[str] = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f'. "{ENTRYPOINT}"\n{script}'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return done.stdout.splitlines()


@pytest.mark.parametrize("target", ["-1", "0", "1", "", "abc", "$$"])
def test_stop_pid_refuses_what_is_not_its_own_job(target: str) -> None:
    script: str = (
        f'kill() {{ echo "kill $*"; }}\nif stop_pid "{target}"; then echo sent; else echo refused; fi'
    )
    assert run_bash(script) == ["refused"]


def test_stop_jobs_skips_the_job_wait_reaped() -> None:
    script: str = (
        "sleep 0 &\n"
        "sleep 10 &\n"
        "live=$!\n"
        "wait -n\n"
        'kill() { echo "kill $*"; }\n'
        "stop_jobs\n"
        'echo "live $live"\n'
        'command kill "$live"'
    )
    lines: list[str] = run_bash(script)
    live: str = lines[-1].removeprefix("live ")
    assert lines == [f"kill {live}", f"live {live}"]


def test_one_process_ending_stops_the_other_and_passes_its_status(tmp_path: Path) -> None:
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    ready: Path = tmp_path / "ready"
    stopped: Path = tmp_path / "stopped"
    # The feed server (`python -m feedserver`) ends with status 3 once the scraper (`python -u
    # scraper.py`) has its TERM trap in place.
    (bin_dir / "python").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$*" = "-m feedserver" ]; then\n'
        f'  for _ in $(seq 200); do [[ -e "{ready}" ]] && exit 3; sleep 0.05; done\n'
        "  exit 9\n"
        "fi\n"
        f"trap 'echo stopped >\"{stopped}\"; exit 0' TERM\n"
        f'touch "{ready}"\n'
        "for _ in $(seq 200); do sleep 0.05; done\n"
    )
    stub: Path
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    env: dict[str, str] = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    done: subprocess.CompletedProcess[str] = subprocess.run(
        ["bash", str(ENTRYPOINT)], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == 3
    deadline: float = time.monotonic() + 5
    while not stopped.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert stopped.read_text() == "stopped\n"
