"""scraper.py's subcommands, run the way `python scraper.py ...` runs them, with the device, the scrape and
the installer replaced so nothing reaches a real device."""

import re
import runpy
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import igprofiles
import pytest
from instadroid import config, db, device, loginbackup, navigation, scrape, tune

from tests.deviceflows import install_records
from tests.fakeadb import FakeAdb
from tests.fakedevice import FakeDevice
from tests.support import dump_stems, insert_post, record_run_ago, run_scraper

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("scraper_cli")


def test_scraper_py_runs_as_a_script(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`python scraper.py ...`: the `__main__` block hands the command line to main()."""
    monkeypatch.setattr(sys, "argv", ["scraper.py", "compat"])
    _ = runpy.run_module(
        "scraper", run_name="__main__"
    )  # top-level: no re-import warning, unlike a package's
    assert "(no runs that reached the device yet)" in capsys.readouterr().out


def test_profiles_lists_what_each_covers_and_the_default_install(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_scraper(monkeypatch, "profiles")
    out: str = capsys.readouterr().out
    assert "v424" in out and "covers Instagram 424 and newer" in out
    assert (
        "verified (confirmed by a run): 424.0.0.49.64, 440.1.0.46.86" in out
        and "verified (suspected, between confirmed builds): 425-439" in out
        and f"default install: {igprofiles.DEFAULT_BUILD}" in out
    )


def test_once_prints_the_run_and_exits_non_zero_when_it_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def good(con: sqlite3.Connection) -> tuple[scrape.RunStats, None]:
        return {"new": 2, "metrics": {"new_stories": 1}}, None

    monkeypatch.setattr(scrape, "run_recorded", good)
    run_scraper(monkeypatch, "once")
    assert "2 new posts, 1 new stories" in capsys.readouterr().out

    def bad(con: sqlite3.Connection) -> tuple[dict[str, int], Exception]:
        return {}, RuntimeError("adb offline")

    monkeypatch.setattr(scrape, "run_recorded", bad)
    with pytest.raises(SystemExit, match="run failed: RuntimeError"):
        run_scraper(monkeypatch, "once")


def test_once_refuses_past_the_daily_run_budget(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MAX_RUNS_PER_DAY", 1)
    record_run_ago(con, 30)
    ran: list[int] = []

    def run(con: sqlite3.Connection) -> tuple[scrape.RunStats, None]:
        ran.append(1)
        return {"new": 0, "metrics": {}}, None

    monkeypatch.setattr(scrape, "run_recorded", run)
    with pytest.raises(SystemExit, match="1 runs already started in the last 24h"):
        run_scraper(monkeypatch, "once")
    assert ran == []
    monkeypatch.setattr(config, "MAX_RUNS_PER_DAY", 0)
    run_scraper(monkeypatch, "once")
    assert ran == [1]


def test_login_stops_instagram_afterwards_even_when_it_raises(
    scraper_cli: FakeDevice, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def logged_in(d: FakeDevice) -> None:
        pass

    def challenge(d: FakeDevice) -> None:
        raise RuntimeError("Instagram wants a human")

    stop: str = f"am force-stop {config.IG_PKG}"
    monkeypatch.setattr(navigation, "ensure_logged_in", logged_in)
    run_scraper(monkeypatch, "login")
    assert "logged in" in capsys.readouterr().out
    assert scraper_cli.shell_calls.count(stop) == 1
    monkeypatch.setattr(navigation, "ensure_logged_in", challenge)
    with pytest.raises(RuntimeError):
        run_scraper(monkeypatch, "login")
    assert scraper_cli.shell_calls.count(stop) == 2


def test_install_passes_the_version_and_rejects_extra_arguments(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[str | None] = install_records(monkeypatch, "446.0.0.49.77")
    run_scraper(monkeypatch, "install")
    run_scraper(monkeypatch, "install", "444.0.0.46.85")
    assert asked == [None, "444.0.0.46.85"]
    assert "installed: 444.0.0.46.85" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run_scraper(monkeypatch, "install", "1", "2")


def test_dump_saves_the_current_screen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_scraper(monkeypatch, "dump")
    assert dump_stems(config.DEBUG_DIR) == ["manual"] and "wrote" in capsys.readouterr().out


def test_doctor_prints_the_report_over_plain_adb(
    fake_adb: FakeAdb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The report's only route to the device.
    fake_adb.replies[""] = subprocess.CompletedProcess(["adb"], 1, "", "error: device offline")
    run_scraper(monkeypatch, "doctor")
    out: str = capsys.readouterr().out
    assert re.search(r"^instadroid doctor ", out, re.M) and "no runs recorded yet" in out
    assert f"adb can't reach {config.ADB_ADDR} (no answer)" in out
    assert fake_adb.calls[0] == ["get-state"]


def test_compat_lists_run_pairs(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_scraper(monkeypatch, "compat")
    assert "(no runs that reached the device yet)" in capsys.readouterr().out
    snapshot: device.DeviceSnapshot = {
        "ig_version": "446.0.0.49.77",
        "redroid_image": "erstt/redroid:13",
        "selector_profile": "v424",
    }
    db.record_run(con, "2026-09-14T10:00:00+00:00", "2026-09-14T10:05:00+00:00", 3, None, snapshot)
    run_scraper(monkeypatch, "compat")
    assert "erstt/redroid:13 | 446.0.0.49.77 | v424 | 1 (1, 1) | 3 | 2026-09-14" in capsys.readouterr().out


def test_lock_unlock_and_scrape_now_write_the_control_files(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    control_dir: Path = config.CONTROL_DIR
    run_scraper(monkeypatch, "lock")
    assert (control_dir / "manual.lock").exists() and "locked: True" in capsys.readouterr().out
    run_scraper(monkeypatch, "unlock")
    assert not (control_dir / "manual.lock").exists() and "unlocked: False" in capsys.readouterr().out
    run_scraper(monkeypatch, "scrape-now")
    assert (control_dir / "scrape-now").exists() and "requested" in capsys.readouterr().out


def test_backup_writes_a_copy_now(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_scraper(monkeypatch, "backup")
    assert list(Path(config.BACKUP_DIR).glob("posts-*.sqlite"))
    assert "wrote" in capsys.readouterr().out


def test_login_backup_and_restore_print_where_the_data_went_and_exit_non_zero_on_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    restored: list[Path | None] = []

    def backup_login() -> Path:
        return Path("/backups/login-20261120T120000Z.tar.gz")

    def restore_login(path: Path | None = None) -> str:
        restored.append(path)
        return "/data/local/tmp/ig-aside"

    def refuse(*args: Path | None) -> NoReturn:
        raise loginbackup.LoginBackupError("the manual lock isn't held")

    monkeypatch.setattr(loginbackup, "backup_login", backup_login)
    monkeypatch.setattr(loginbackup, "restore_login", restore_login)
    run_scraper(monkeypatch, "login-backup")
    run_scraper(monkeypatch, "login-restore")
    run_scraper(monkeypatch, "login-restore", "old.tar.gz")
    out: str = capsys.readouterr().out
    assert "wrote /backups/login-20261120T120000Z.tar.gz" in out
    assert "restored; the data it replaced is in /data/local/tmp/ig-aside on the device" in out
    assert restored == [None, Path("old.tar.gz")]
    monkeypatch.setattr(loginbackup, "backup_login", refuse)
    monkeypatch.setattr(loginbackup, "restore_login", refuse)
    with pytest.raises(SystemExit, match="login backup failed: the manual lock isn't held"):
        run_scraper(monkeypatch, "login-backup")
    with pytest.raises(SystemExit, match="login restore failed: the manual lock isn't held"):
        run_scraper(monkeypatch, "login-restore")
    usage: list[str]
    for usage in (["login-backup", "extra"], ["login-restore", "a", "b"], ["login-restore", "--force"]):
        with pytest.raises(SystemExit):
            run_scraper(monkeypatch, *usage)
        assert "usage: scraper.py login-backup | scraper.py login-restore [FILE]" in capsys.readouterr().out


def test_rename_moves_history_and_checks_its_arguments(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    insert_post(con, "p1", username="old_name")
    run_scraper(monkeypatch, "rename", "old_name", "new_name")
    assert "moved 1 post(s) from 'old_name' to 'new_name'" in capsys.readouterr().out
    run_scraper(monkeypatch, "rename", "--dismiss", "old_name", "new_name")
    assert (
        "dismissed: 'old_name' is not 'new_name' (0 post(s) of evidence dropped)" in capsys.readouterr().out
    )
    with pytest.raises(SystemExit):
        run_scraper(monkeypatch, "rename", "only_one")
    with pytest.raises(SystemExit):
        run_scraper(monkeypatch, "rename", "--dismiss", "only_one")


def test_no_subcommand_runs_the_poll_loop_and_an_unknown_one_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[bool] = []

    def main() -> None:
        started.append(True)

    monkeypatch.setattr(scrape, "main", main)
    with pytest.raises(SystemExit, match="unknown subcommand 'onc'"):
        run_scraper(monkeypatch, "onc")
    assert started == []
    run_scraper(monkeypatch)
    assert started == [True]


def test_tune_forces_the_tuning_and_exits_non_zero_when_it_failed(
    monkeypatch: pytest.MonkeyPatch, scraper_cli: FakeDevice
) -> None:
    forced: list[tuple[FakeDevice, bool]] = []
    result: list[bool] = [True]

    def tune_device(d: FakeDevice, *, force: bool = False) -> bool:
        forced.append((d, force))
        return result[0]

    monkeypatch.setattr(tune, "tune_device", tune_device)
    run_scraper(monkeypatch, "tune")
    assert forced == []  # the connect tuned already: not a second time
    monkeypatch.setattr(tune, "_tuned", False)  # TUNE_ON_CONNECT off, or the connect's tuning failed
    run_scraper(monkeypatch, "tune")
    assert forced == [(scraper_cli, True)]
    result[0] = False
    with pytest.raises(SystemExit, match="tuning failed"):
        run_scraper(monkeypatch, "tune")
