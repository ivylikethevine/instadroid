"""app/entrypoint.sh: it signals only its own jobs still running, refuses any other target, and exits
with the status of the first process to end. python is a stand-in on PATH; `kill` is a recording shell
function wherever a test hands the helper a PID that is not its own child."""

import os
import subprocess
import time
from pathlib import Path

from devtools import ROOT

from tests.support import path_first, source_and_run, stub_commands

ENTRYPOINT: Path = ROOT / "app" / "entrypoint.sh"


def test_stop_pid_refuses_what_is_not_its_own_job() -> None:
    script: str = (
        'kill() { echo "kill $*"; }\n'
        'for t in -1 0 1 "" abc "$$"; do if stop_pid "$t"; then echo "$t sent"; else echo "$t refused"; fi; done'
    )
    lines: list[str] = source_and_run(ENTRYPOINT, script)
    assert len(lines) == 6 and all(line.endswith(" refused") for line in lines), lines  # and no kill line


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
    lines: list[str] = source_and_run(ENTRYPOINT, script)
    live: str = lines[-1].removeprefix("live ")
    assert lines == [f"kill {live}", f"live {live}"]


def test_one_process_ending_stops_the_other_and_passes_its_status(tmp_path: Path) -> None:
    ready: Path = tmp_path / "ready"
    os.mkfifo(ready)
    stopped: Path = tmp_path / "stopped"
    # The feed server (`python -m feedserver`) ends with status 3 once the scraper (`python -u scraper.py`)
    # has its TERM trap in place; the scraper then waits on a child of its own until the entrypoint stops it.
    bin_dir: Path = stub_commands(
        tmp_path / "bin",
        {
            "python": (
                "#!/usr/bin/env bash\n"
                f'if [ "$*" = "-m feedserver" ]; then read -r _ <"{ready}"; exit 3; fi\n'
                f'trap \'kill "$s"; echo stopped >"{stopped}"; exit 0\' TERM\n'
                "sleep 10 >/dev/null 2>&1 &\n"
                "s=$!\n"
                f'echo go >"{ready}"\n'
                'wait "$s"\n'
            )
        },
    )
    done: subprocess.CompletedProcess[str] = subprocess.run(
        ["bash", str(ENTRYPOINT)],
        env=path_first(bin_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 3
    deadline: float = time.monotonic() + 5
    while not stopped.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stopped.read_text() == "stopped\n"
