"""The filtered logcat saved after a device failure (diagnostics.save_failure_logcat)."""

import os
import subprocess
from pathlib import Path

import adbutils
import pytest
from instadroid import (
    config,
    diagnostics,
    scrape,
)

from tests.deviceflows import StopLoop, connect_raises, stop_at_first_wait
from tests.fakeadb import AdbReply, FakeAdb

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("fast_offline")
LOGCAT_ARGS: list[str] = ["logcat", "-d", "-v", "threadtime"]

# --- failure logcat -------------------------------------------------------------------------------

LOGCAT: str = """\
09-14 17:16:39.100  1234  1250 I ActivityManager: Start proc 5678:com.instagram.android
09-14 17:16:39.200  1234  1250 D Something: chatter
09-14 17:16:40.000   512   530 E AndroidRuntime: FATAL EXCEPTION IN SYSTEM PROCESS: main
09-14 17:16:40.010   512   530 F libc    : Fatal signal 6 (SIGABRT)
09-14 17:16:41.000   400   400 I lowmemorykiller: Kill 'com.android.settings' (8123), uid 1000
09-14 17:16:42.000   512   540 W Watchdog: *** WATCHDOG KILLING SYSTEM PROCESS: Blocked in handler
"""


def test_filter_logcat_keeps_errors_fatals_and_known_signatures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "LOGCAT_TAIL_LINES", 2000)
    kept: list[str] = diagnostics._filter_logcat(LOGCAT)
    assert [line.split(": ", 1)[0].split()[-1] for line in kept] == [
        "AndroidRuntime",
        "libc",
        "lowmemorykiller",
        "Watchdog",
    ]
    monkeypatch.setattr(config, "LOGCAT_TAIL_LINES", 2)
    assert len(diagnostics._filter_logcat(LOGCAT)) == 2  # the tail, not the head
    assert "WATCHDOG KILLING" in diagnostics._filter_logcat(LOGCAT)[-1]


def test_save_failure_logcat_writes_a_filtered_file(fake_adb: FakeAdb) -> None:
    fake_adb.replies["logcat"] = LOGCAT
    path: Path | None = diagnostics.save_failure_logcat(
        "DeviceNotReady('could not bring com.instagram.android to the foreground')"
    )
    assert path is not None
    assert fake_adb.calls == [LOGCAT_ARGS]
    assert path.parent == config.DEBUG_DIR and path.name.startswith("logcat_") and path.suffix == ".txt"
    text: str = path.read_text()
    assert text.startswith("# run failed: DeviceNotReady('could not bring")
    assert "FATAL EXCEPTION" in text and "Something: chatter" not in text
    fixes: dict[str, str] = diagnostics.CRASH_SIGNATURES
    assert f"# seen 'WATCHDOG KILLING': {fixes['WATCHDOG KILLING']}" in text  # the fix diagnose.sh prints
    assert "Idmap" not in text


def test_crash_signatures_load_from_the_table_diagnose_sh_reads() -> None:
    signatures: dict[str, str] = diagnostics.load_crash_signatures()
    assert list(signatures)[:2] == ["WATCHDOG KILLING", "FATAL EXCEPTION"]
    assert "Can't downgrade database" in signatures and "Bad operation #" in signatures
    assert all(fix for fix in signatures.values())
    assert "reset-resource-cache.sh" in signatures["Version mismatch in Idmap"]


def test_crash_signature_table_skips_comments_and_blank_lines(tmp_path: Path) -> None:
    table: Path = tmp_path / "signatures.tsv"
    table.write_text("# signature\tfix\n\nOne thing\tdo this\nBare signature\n")
    assert diagnostics.load_crash_signatures(table) == {"One thing": "do this", "Bare signature": ""}


@pytest.mark.parametrize(
    ("failure", "logged"),
    [
        (FileNotFoundError("adb"), "FileNotFoundError('adb')"),
        (subprocess.TimeoutExpired(["adb"], config.LOGCAT_TIMEOUT), "TimeoutExpired("),
        (subprocess.CompletedProcess(["adb"], 1, "", "error: device offline"), "error: device offline"),
    ],
    ids=["missing", "hanging", "nonzero-exit"],
)
def test_save_failure_logcat_tolerates_an_unreachable_device_or_adb(
    fake_adb: FakeAdb,
    capsys: pytest.CaptureFixture[str],
    failure: AdbReply,
    logged: str,
) -> None:
    fake_adb.replies["logcat"] = failure
    assert diagnostics.save_failure_logcat("AdbError('offline')") is None
    assert f"could not read logcat after the failure: {logged}" in capsys.readouterr().out
    assert not config.DEBUG_DIR.exists()


def test_save_failure_logcat_tolerates_an_unwritable_debug_dir(
    fake_adb: FakeAdb, fast_offline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker: Path = fast_offline / "blocker"
    blocker.write_text("a file where DEBUG_DIR's parent should be")
    monkeypatch.setattr(config, "DEBUG_DIR", blocker / "debug")
    fake_adb.replies["logcat"] = LOGCAT
    assert diagnostics.save_failure_logcat("AdbError('offline')") is None
    assert "WARN: could not write the failure logcat: NotADirectoryError(" in capsys.readouterr().out


def test_main_saves_a_logcat_only_for_device_failures(
    fake_adb: FakeAdb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_adb.replies["logcat"] = LOGCAT
    stop_at_first_wait(monkeypatch)
    monkeypatch.setattr(config, "SCRAPE_ON_STARTUP", True)  # the second main() runs at once too
    connect_raises(monkeypatch, adbutils.AdbError("device 127.0.0.1:5555 not online"))
    with pytest.raises(StopLoop):
        scrape.main()
    assert fake_adb.calls == [LOGCAT_ARGS]
    assert next(config.DEBUG_DIR.glob("logcat_*.txt")).read_text().startswith("# run failed: AdbError(")
    connect_raises(monkeypatch, RuntimeError("Instagram wants a human"))
    with pytest.raises(StopLoop):
        scrape.main()
    assert fake_adb.calls == [LOGCAT_ARGS]  # a login challenge isn't a device failure


def test_failure_logcats_are_pruned_like_other_debug_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "DEBUG_KEEP", 2)
    config.DEBUG_DIR.mkdir(parents=True)
    i: int
    for i in range(4):
        f: Path = config.DEBUG_DIR / f"logcat_2026091{i}T000000Z.txt"
        f.write_text("x")
        os.utime(f, (1_800_000_000 + i, 1_800_000_000 + i))
    monkeypatch.setattr(config, "DEBUG_RETAIN_DAYS", 0)
    diagnostics.prune_debug_dumps()
    assert sorted(f.name for f in config.DEBUG_DIR.iterdir()) == [
        "logcat_20260912T000000Z.txt",
        "logcat_20260913T000000Z.txt",
    ]
