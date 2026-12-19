"""The adb CLI, for what must not depend on the uiautomator2 connection, which is often exactly what
failed."""

import subprocess
from typing import IO

from . import config


def adb_call(args: list[str], addr: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """`adb -s <addr> <args>`. Raises OSError when adb can't run, TimeoutExpired when it hangs."""
    return subprocess.run(
        ["adb", "-s", addr, *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def adb_to_file(
    args: list[str], addr: str, timeout: float, out: IO[bytes]
) -> subprocess.CompletedProcess[bytes]:
    """adb_call() with its stdout written to `out` as bytes (an archive, say) rather than kept."""
    return subprocess.run(
        ["adb", "-s", addr, *args], stdout=out, stderr=subprocess.PIPE, timeout=timeout, check=False
    )


def adb_connect(addr: str, timeout: float = 15) -> None:
    """`adb connect <addr>`, whatever it answers: the command after it tells whether it took. Raises
    OSError when adb can't run, TimeoutExpired when it hangs."""
    _: subprocess.CompletedProcess[bytes] = subprocess.run(
        ["adb", "connect", addr], capture_output=True, timeout=timeout, check=False
    )


def adb_run(args: list[str]) -> str | None:
    """`adb -s ADB_ADDR <args>`'s stdout; None when adb can't run or the device doesn't answer."""
    try:
        out: subprocess.CompletedProcess[str] = adb_call(args, config.ADB_ADDR, config.LOGCAT_TIMEOUT)
    except OSError, subprocess.TimeoutExpired:
        return None
    return out.stdout if out.returncode == 0 else None
