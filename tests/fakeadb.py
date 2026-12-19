"""A stand-in for the adb CLI (instadroid.adbcli), which conftest puts in place for every test, so no test
reaches a real adb or a live redroid. A test marked `real_adb` gets the real functions.

Every call is recorded in `calls` as its adb arguments (`connect` as ["connect", <addr>]). `replies` maps
a command prefix (the arguments joined by spaces) to its answer: stdout with exit 0, a CompletedProcess
for any other result, or an exception to raise; a list answers one entry per call, its last repeating.
Unmatched commands answer "" with exit 0; by default Android has finished booting. `exec-out` writes
`archive` to its file, a `push` keeps the file's bytes in `pushed`, and `after` sees the arguments of every
call that didn't raise (a test hook, as FakeDevice.install is)."""

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import IO

from tests.support import scripted_reply

type AdbReply = str | Exception | subprocess.CompletedProcess[str]


class FakeAdb:
    def __init__(self) -> None:
        self.replies: dict[str, AdbReply | list[AdbReply]] = {"shell getprop sys.boot_completed": "1"}
        self.calls: list[list[str]] = []
        self.archive: bytes = b""
        self.pushed: dict[str, bytes] = {}
        self.after: Callable[[list[str]], object] | None = None

    def _answer(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[0] == "push":
            self.pushed[args[2]] = Path(args[1]).read_bytes()
        reply: AdbReply = scripted_reply(self.replies, " ".join(args), "")
        if isinstance(reply, Exception):
            raise reply
        if self.after is not None:
            _ = self.after(args)
        if isinstance(reply, str):
            return subprocess.CompletedProcess(["adb", *args], 0, reply, "")
        return reply

    def shells(self) -> list[str]:
        """The command of every `adb shell <command>` call, in order."""
        return [c[1] for c in self.calls if c[0] == "shell"]

    # --- instadroid.adbcli --------------------------------------------------------------------
    def call(self, args: list[str], addr: str, timeout: float) -> subprocess.CompletedProcess[str]:
        return self._answer(args)

    def to_file(
        self, args: list[str], addr: str, timeout: float, out: IO[bytes]
    ) -> subprocess.CompletedProcess[bytes]:
        done: subprocess.CompletedProcess[str] = self._answer(args)
        _ = out.write(self.archive)
        return subprocess.CompletedProcess(["adb", *args], done.returncode, None, done.stderr.encode())

    def connect(self, addr: str, timeout: float = 15) -> None:
        _ = self._answer(["connect", addr])
