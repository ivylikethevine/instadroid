"""The login backup and restore, against a fake adb: what goes over the wire and what lands on disk."""

import gzip
import io
import json
import os
import stat
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

import pytest
from instadroid import adbcli, config, control, loginbackup

from tests.fakeadb import FakeAdb

NOW: datetime = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
PKG: str = config.IG_PKG


def _tar(*names: str) -> bytes:
    """A tar holding each name as a small file (a name ending in / as a directory)."""
    buf: io.BytesIO = io.BytesIO()
    tar: tarfile.TarFile
    with tarfile.open(fileobj=buf, mode="w") as tar:
        name: str
        for name in names:
            info: tarfile.TarInfo = tarfile.TarInfo(name.rstrip("/"))
            if name.endswith("/"):
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                data: bytes = b"x"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


APP_TAR: bytes = _tar(
    f"{PKG}/", f"{PKG}/shared_prefs/", f"{PKG}/shared_prefs/session.xml", f"{PKG}/databases/a.db"
)


VERSION: str = f"shell dumpsys package {PKG}"


def _installed(version: str) -> str:
    """`dumpsys package`'s answer with Instagram `version` installed."""
    return f"  versionName={version}\n"


def _no_sleep(_seconds: float) -> None:
    pass


@pytest.fixture
def adb(fake_adb: FakeAdb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeAdb:
    """The fake adb against a rooted device with Instagram 450.0.0.1.1 installed, the manual lock held, and
    backups under tmp_path."""
    fake_adb.archive = APP_TAR
    fake_adb.replies |= {
        "shell id -u": "0",
        VERSION: _installed("450.0.0.1.1"),
        "shell getprop ro.build.version.release": "13",
        "shell getprop ro.build.version.sdk": "33",
        f"shell stat -c %u:%g /data/data/{PKG}": "10123:10123",
    }
    monkeypatch.setattr(loginbackup.time, "sleep", _no_sleep)
    monkeypatch.setattr(config, "BACKUP_DIR", str(tmp_path / "backups"))
    control.set_lock(True)
    return fake_adb


def test_backup_writes_an_owner_only_archive_and_what_it_came_from(adb: FakeAdb) -> None:
    path: Path = loginbackup.backup_login(now=NOW)
    assert path.name == "login-20261120T120000Z.tar.gz"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600  # a logged-in session
    gz: gzip.GzipFile
    with gzip.GzipFile(path, "rb") as gz:
        assert gz.read() == APP_TAR
    meta: Path = path.with_name("login-20261120T120000Z.json")
    assert json.loads(meta.read_text()) == {
        "instagram": "450.0.0.1.1",
        "android_release": "13",
        "android_sdk": "33",
    }
    assert stat.S_IMODE(meta.stat().st_mode) == 0o600
    assert not list(path.parent.glob("*.part"))
    # As root, with Instagram stopped, leaving out what Android and the APK rebuild.
    assert adb.calls[0] == ["root"]
    assert f"am force-stop {PKG}" in adb.shells()
    copy: list[str] = next(c for c in adb.calls if c[0] == "exec-out")
    assert copy[1] == (
        f"tar -cf - -C /data/data --exclude={PKG}/cache --exclude={PKG}/code_cache --exclude={PKG}/lib {PKG}"
    )
    assert loginbackup.backups() == [path]


def test_both_directions_refuse_without_the_manual_lock(adb: FakeAdb) -> None:
    control.set_lock(False)
    with pytest.raises(loginbackup.LoginBackupError, match="scraper.py lock"):
        loginbackup.backup_login(now=NOW)
    with pytest.raises(loginbackup.LoginBackupError, match="no login backup"):
        loginbackup.restore_login()
    assert adb.calls == []


def test_backup_refuses_without_instagram_or_root(adb: FakeAdb) -> None:
    adb.replies[VERSION] = ""
    with pytest.raises(loginbackup.LoginBackupError, match="isn't installed"):
        loginbackup.backup_login(now=NOW)
    adb.replies[VERSION], adb.replies["shell id -u"] = _installed("450.0.0.1.1"), "2000"
    with pytest.raises(loginbackup.LoginBackupError, match="uid 2000"):
        loginbackup.backup_login(now=NOW)
    assert not any(c[0] == "exec-out" for c in adb.calls)


@pytest.mark.parametrize(
    ("archive", "problem"),
    [
        (b"not a tar", "readable tar"),
        (_tar(f"{PKG}/databases/a.db"), "no com.instagram.android/shared_prefs"),
        (_tar(f"{PKG}/shared_prefs/", "etc/passwd"), "outside"),
        (_tar(f"{PKG}/shared_prefs/", f"{PKG}/../x"), "outside"),
    ],
)
def test_backup_refuses_an_archive_that_isn_t_the_app_s_data(
    adb: FakeAdb, archive: bytes, problem: str
) -> None:
    adb.archive = archive
    with pytest.raises(loginbackup.LoginBackupError, match=problem):
        loginbackup.backup_login(now=NOW)
    assert not list(Path(config.BACKUP_DIR).iterdir())  # nothing half-written left behind


def test_restore_moves_the_current_data_aside_then_extracts_chowns_and_relabels(adb: FakeAdb) -> None:
    backup: Path = loginbackup.backup_login(now=NOW)
    adb.calls.clear()
    aside: str = loginbackup.restore_login(now=NOW)
    assert aside == "/data/local/tmp/instadroid-login-before-20261120T120000Z"
    pushed: str = "/data/local/tmp/instadroid-login-20261120T120000Z.tar"
    assert adb.pushed == {pushed: APP_TAR}
    shells: list[str] = adb.shells()
    move: str = next(s for s in shells if s.startswith("mkdir"))
    assert aside in move and "grep -v -e '^cache$' -e '^code_cache$' -e '^lib$'" in move and "rm " not in move
    extract: int = shells.index(f"tar -xf {pushed} -C /data/data && rm {pushed}")
    assert shells.index(move) < extract
    assert shells[extract + 1] == f"chown -R 10123:10123 /data/data/{PKG} && restorecon -R /data/data/{PKG}"
    assert not list(backup.parent.glob("*.part"))


def test_restore_takes_a_named_file_and_refuses_a_newer_build_s_backup(adb: FakeAdb, tmp_path: Path) -> None:
    backup: Path = loginbackup.backup_login(now=NOW)
    adb.replies[VERSION] = _installed("449.0.0.1.1")
    with pytest.raises(loginbackup.LoginBackupError, match=r"newer than the installed 449\.0\.0\.1\.1"):
        loginbackup.restore_login(backup)
    assert not adb.pushed
    adb.replies[VERSION] = _installed("451.0.0.1.1")  # a newer install opens an older build's databases
    loginbackup.restore_login(backup, now=NOW)
    assert adb.pushed
    with pytest.raises(loginbackup.LoginBackupError, match="no such file"):
        loginbackup.restore_login(tmp_path / "missing.tar.gz")


def test_restore_of_a_corrupt_backup_changes_nothing_on_the_device(adb: FakeAdb) -> None:
    broken: Path = Path(config.BACKUP_DIR) / "login-20261120T120000Z.tar.gz"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not gzip")
    with pytest.raises(loginbackup.LoginBackupError, match="can't be read"):
        loginbackup.restore_login()
    assert not adb.pushed
    assert not any(s.startswith(("mkdir", "tar", "chown")) for s in adb.shells())
    assert sorted(p.name for p in broken.parent.iterdir()) == [broken.name]


def test_root_is_retried_while_adbd_restarts(adb: FakeAdb) -> None:
    adb.replies["shell id -u"] = ["2000", "2000", "0"]
    assert loginbackup.backup_login(now=NOW).exists()
    assert adb.shells().count("id -u") == 3


def test_root_is_retried_while_the_shell_is_unreachable(adb: FakeAdb) -> None:
    offline: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
        ["adb"], 1, "", "error: device offline"
    )
    adb.replies["shell id -u"] = [offline, "0"]
    assert loginbackup.backup_login(now=NOW).exists()
    assert adb.shells().count("id -u") == 2


FAKE_ADB: str = """#!/bin/sh
echo "$*" >> "{calls}"
case "$3" in
  fail) echo "error: device offline" >&2; exit 1 ;;
  hang) exec sleep 5 ;;
esac
printf 'out of %s' "$3"
"""


@pytest.fixture
def adb_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An adb first on PATH, ahead of any real one, that logs its arguments to the returned file, fails on
    `fail` and hangs on `hang`."""
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    calls: Path = tmp_path / "calls"
    script: Path = bin_dir / "adb"
    _ = script.write_text(FAKE_ADB.replace("{calls}", str(calls)))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.defpath}")
    monkeypatch.setattr(config, "ADB_ADDR", "127.0.0.1:5555")
    return calls


@pytest.mark.real_adb
def test_adb_runs_the_cli_against_the_device_and_returns_or_writes_its_output(
    adb_cli: Path, tmp_path: Path
) -> None:
    assert loginbackup._adb(["shell", "id -u"]) == "out of shell"
    archive: Path = tmp_path / "out.bin"
    f: IO[bytes]
    with archive.open("wb") as f:
        assert loginbackup._adb(["exec-out", "tar"], out=f) == ""
    assert archive.read_bytes() == b"out of exec-out"
    adbcli.adb_connect(config.ADB_ADDR)
    assert adb_cli.read_text().splitlines() == [
        "-s 127.0.0.1:5555 shell id -u",
        "-s 127.0.0.1:5555 exec-out tar",
        "connect 127.0.0.1:5555",
    ]


@pytest.mark.real_adb
def test_adb_that_fails_hangs_or_is_missing_is_a_login_backup_error(
    adb_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(loginbackup.LoginBackupError, match="adb fail now exited 1: error: device offline"):
        _ = loginbackup._adb(["fail", "now"])
    with pytest.raises(loginbackup.LoginBackupError, match="adb hang: .*timed out"):
        _ = loginbackup._adb(["hang"], timeout=0.01)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))  # no adb at all, the host's included
    with pytest.raises(loginbackup.LoginBackupError, match="adb root: .*No such file"):
        _ = loginbackup._adb(["root"])
