import itertools
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import igprofiles
import pytest
from devtools import new_profile
from fastapi.testclient import TestClient
from instadroid import adbcli, capture, config, db, device, diagnostics, tune, versioning

from tests.deviceflows import connect_returns
from tests.dockerhost import DockerHost
from tests.fakeadb import FakeAdb
from tests.fakedevice import FakeDevice
from tests.feedclient import make_app
from tests.support import V424

_scratch_ids: Iterator[int] = itertools.count()


@pytest.fixture(autouse=True)
def profile_v424(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake screens were written against Instagram 445, which the root profile v424 covers, so the
    suite as a whole is the v424 regression suite: pin that profile unless a test selects another."""
    monkeypatch.setattr(versioning, "PROFILE", V424)
    monkeypatch.setattr(versioning, "PROFILE_WARNING", None)
    # Explicit rather than "": activate_profile() re-resolves the profile on every connect/install, and
    # an empty IG_PROFILE follows the installed version, which a future profile could claim.
    monkeypatch.setattr(config, "IG_PROFILE", "v424")
    monkeypatch.setattr(config, "IG_APK_VERSION", "")


@pytest.fixture(autouse=True)
def fake_adb(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> FakeAdb:
    """The adb CLI, which the boot wait, the failure logcat, the install and the login backup run, answered
    by a fake: on a developer host the real one could reach a live redroid. A test marked `real_adb` keeps
    the real CLI. Connecting doesn't tune the device again (tests/test_tune.py resets `_tuned`)."""
    fake: FakeAdb = FakeAdb()
    if "real_adb" not in request.keywords:
        monkeypatch.setattr(adbcli, "adb_call", fake.call)
        monkeypatch.setattr(adbcli, "adb_to_file", fake.to_file)
        monkeypatch.setattr(adbcli, "adb_connect", fake.connect)
    monkeypatch.setattr(tune, "_tuned", True)
    return fake


@pytest.fixture(scope="session")
def scratch_base(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("isolated")


@pytest.fixture(autouse=True)
def isolated_settings(scratch_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the environment says: nothing a run writes outside the database reaches /db, nothing is
    delivered, and the checks a test turns back on are off."""
    scratch: Path = scratch_base / str(next(_scratch_ids))
    (scratch / "control").mkdir(parents=True)
    (scratch / "backups").mkdir()
    monkeypatch.setattr(config, "BACKUP_DIR", str(scratch / "backups"))  # database backups at a run's end
    monkeypatch.setattr(config, "CONTROL_DIR", scratch / "control")  # the lock and scrape-now files
    monkeypatch.setattr(config, "ALERT_URL", "")  # no real alert or heartbeat
    monkeypatch.setattr(config, "HEARTBEAT_URL", "")
    monkeypatch.delenv("FEED_TOKEN", raising=False)  # a test needing a token sets it
    monkeypatch.delenv("FEED_TOKEN_FILE", raising=False)
    monkeypatch.setattr(config, "DEVICE_TIMEZONE", "")  # the device's timezone is UTC
    monkeypatch.setattr(config, "PROFILE_CAPTURE_DIR", "")  # capture mode off, with a fresh per-screen count
    monkeypatch.setattr(diagnostics, "_captured", {})
    # Flow tests seed stored hash-id posts without expecting a Copy link attempt on them; the backfill tests
    # (test_permalink_backfill.py) turn it back on.
    monkeypatch.setattr(config, "PERMALINK_BACKFILL_PER_RUN", 0)
    # No test machine has redroid's /data snapshots; test_snapshot_check.py turns the check back on.
    monkeypatch.setattr(config, "SNAPSHOT_MAX_DAYS", 0)


@pytest.fixture(autouse=True)
def close_databases(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tests open databases with db_init() and leave them to the test's end; close each one at teardown
    rather than when it's garbage-collected, which warns ResourceWarning."""
    opened: list[sqlite3.Connection] = []
    real_init: Callable[[], sqlite3.Connection] = db.db_init

    def tracked_init() -> sqlite3.Connection:
        con: sqlite3.Connection = real_init()
        opened.append(con)
        return con

    monkeypatch.setattr(db, "db_init", tracked_init)
    yield
    con: sqlite3.Connection
    for con in opened:
        con.close()


@pytest.fixture
def fast_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The device-flow setup: databases and files under tmp_path, test credentials, and no pauses: a sleep
    returns at once and moves time.time() on by its seconds instead, so a wait on the clock ends as it
    would. Device-flow modules turn it on for every test with
    `pytestmark = pytest.mark.usefixtures("fast_offline")`."""
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "posts.sqlite"))
    monkeypatch.setattr(config, "MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(config, "DEBUG_DIR", tmp_path / "debug")
    monkeypatch.setattr(config, "APK_CACHE_DIR", tmp_path / "apk")
    monkeypatch.setattr(config, "IG_APK_VERSION", "latest")  # the top-level cache layout
    slept: list[float] = [0.0]
    real_time: Callable[[], float] = time.time

    def no_pause(lo: float = 1.0, hi: float = 3.0) -> None:
        pass

    def no_sleep(seconds: float) -> None:
        slept[0] += seconds

    def clock() -> float:
        return real_time() + slept[0]

    monkeypatch.setattr(device, "human_pause", no_pause)
    monkeypatch.setattr(time, "sleep", no_sleep)
    monkeypatch.setattr(time, "time", clock)
    monkeypatch.setattr(config, "IG_USERNAME", "me")
    monkeypatch.setattr(config, "IG_PASSWORD", "hunter2")
    capture.reset_last_url(FakeDevice({}, "launcher"))  # an empty clipboard: no link handed out yet
    monkeypatch.setattr(config, "CLIPBOARD_TIMEOUT", 0.01)
    return tmp_path


@pytest.fixture(scope="session")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A database db_init() created, which each `con` starts as a copy of rather than building the schema
    and running every migration again."""
    folder: Path = tmp_path_factory.mktemp("schema")
    mp: pytest.MonkeyPatch
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "DB_PATH", str(folder / "posts.sqlite"))
        mp.setattr(config, "MEDIA_DIR", folder / "media")
        db.db_init().close()
    return folder / "posts.sqlite"


@pytest.fixture
def db_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """config.DB_PATH at the returned tmp_path/posts.sqlite, which doesn't exist yet, with an empty media
    directory tmp_path/media (config.MEDIA_DIR)."""
    media: Path = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "posts.sqlite"))
    monkeypatch.setattr(config, "MEDIA_DIR", media)
    return tmp_path / "posts.sqlite"


@pytest.fixture
def con(db_paths: Path, schema_template: Path) -> sqlite3.Connection:
    """A fresh database (db_init()) at config.DB_PATH, in db_paths' layout. Its writes skip the sync to disk,
    which no test needs. A module needing more settings overrides it:
    `def con(con: sqlite3.Connection, monkeypatch) -> ...`."""
    shutil.copyfile(schema_template, db_paths)
    opened: sqlite3.Connection = db.db_init()
    opened.execute("PRAGMA synchronous = OFF")
    return opened


@pytest.fixture
def scraper_app(con: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The feed server over `con`'s database, the scraper's own schema: rows written through `con` are what
    it serves."""
    return make_app(tmp_path, monkeypatch, seed="")


@pytest.fixture
def poll_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixed 3h poll interval, retries after 2 and then 5 minutes, and a startup wait."""
    monkeypatch.setattr(config, "POLL_MIN_H", 3.0)
    monkeypatch.setattr(config, "POLL_MAX_H", 3.0)
    monkeypatch.setattr(config, "TIME_DISTRIBUTION", "uniform")
    monkeypatch.setattr(config, "RETRY_DELAYS_MINUTES", [2.0, 5.0])
    monkeypatch.setattr(config, "SCRAPE_ON_STARTUP", False)


@pytest.fixture
def scraper_cli(con: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDevice:
    """For support.run_scraper: `con`'s database, a scratch debug directory, and a fake device for whatever
    connects."""
    monkeypatch.setattr(config, "DEBUG_DIR", tmp_path / "debug")
    fake: FakeDevice = FakeDevice({"home": ""}, "home")
    connect_returns(monkeypatch, fake)
    return fake


@pytest.fixture
def docker_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DockerHost:
    """docker and sudo stand-ins first on PATH, staged as a healthy host (tests/dockerhost.py), and
    new_profile reading the host's free memory from it."""
    host: DockerHost = DockerHost(tmp_path / "docker-host")
    monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(new_profile, "MEMINFO", host.meminfo)
    return host


@pytest.fixture
def dev_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """new_profile's repository root at tmp_path, so its per-build directories are under the returned one."""
    monkeypatch.setattr(new_profile, "ROOT", tmp_path)
    return tmp_path / new_profile.DEV_SUBDIR


@pytest.fixture
def ready_baseline(dev_dirs: Path, docker_host: DockerHost) -> DockerHost:
    """A baseline on a healthy host, with new_profile's root under tmp_path."""
    return docker_host


@pytest.fixture
def scratch_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory ahead of app/igprofiles on the package's path: profiles written or forked there are
    found and imported as igprofiles.vXYZ next to the real ones, and a new profile lands there."""
    root: Path = tmp_path / "igprofiles"
    root.mkdir()
    monkeypatch.setattr(igprofiles, "__path__", [str(root), *igprofiles.__path__])
    yield root
    name: str
    for name in [n for n in sys.modules if n.startswith("igprofiles.v")]:
        if (sys.modules[name].__file__ or "").startswith(str(root)):
            del sys.modules[name]
