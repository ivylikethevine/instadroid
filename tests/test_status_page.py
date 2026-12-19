"""/status: the plain-HTML page of recent runs, the device and per-account totals."""

import os
import re
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from instadroid import config, db
from shared import control as files

from tests.feedclient import add_runs, make_app, run_ago
from tests.support import insert_story, record_run_ago


def test_status_page_with_no_runs_yet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    r: Response = client.get("/status")
    assert r.status_code == 200
    assert "No scrape runs recorded yet" in r.text
    assert "no successful run yet" in r.text


def test_status_page_shows_latest_ok_run_and_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    add_runs(
        tmp_path,
        [
            run_ago(
                2, duration=2, new_posts=2, error=None,
                android_release="13", android_sdk="33", device_product="redroid_x86_64",
            )
        ],
    )  # fmt: skip

    body: str = client.get("/status").text
    assert "Android 13" in body
    assert "API 33" in body
    assert "redroid_x86_64" in body
    assert "OK" in body
    assert "2m 0s" in body
    assert "2 new post(s)" in body
    assert "someone" in body and "other" in body  # per-account totals from the seeded posts


def test_status_page_flags_an_error_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    add_runs(
        tmp_path,
        [
            {
                "started_at": "2026-09-08T08:00:00+00:00",
                "finished_at": "2026-09-08T08:00:30+00:00",
                "new_posts": 0,
                "error": "RuntimeError('login failed')",
            }
        ],
    )

    body: str = client.get("/status").text
    assert "ERROR" in body
    assert "login failed" in body


def test_status_page_shows_no_duration_for_unreadable_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    # A hand-edited row.
    add_runs(
        tmp_path, [{"started_at": "2026-09-08T08:00:00+00:00", "finished_at": "garbage", "new_posts": 1}]
    )

    body: str = client.get("/status").text
    assert "finished garbage (—)" in body
    assert "<td>2026-09-08T08:00:00+00:00</td><td>—</td><td>1</td>" in body


def test_status_page_shows_the_manual_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTROL_DIR", str(tmp_path / "control"))
    client: TestClient = make_app(tmp_path, monkeypatch)
    assert client.post("/control/lock").status_code == 200
    body: str = client.get("/status").text
    assert "Manual lock in place: scheduled runs are held." in body
    assert "control('DELETE', '/control/lock')\">Unlock</button>" in body


def test_status_page_shows_link_failure_counts(con: sqlite3.Connection, scraper_app: TestClient) -> None:
    record_run_ago(con, 1, link_sheet_failures=2, link_clipboard_failures=3)
    assert "2 sheet / 3 clipboard" in scraper_app.get("/status").text


def test_status_page_shows_new_stories_column(con: sqlite3.Connection, scraper_app: TestClient) -> None:
    record_run_ago(con, 1, new_stories=4)
    insert_story(con, "s1", datetime.now(UTC).isoformat(), username="alice", media_file="stories/s1.jpg")

    body: str = scraper_app.get("/status").text
    assert "1 story stored" in body
    # the runs table row's own new_stories value, distinct from the currently-active count above
    assert "<td>4</td>" in body


def _schedule(client: TestClient) -> str:
    body: str = client.get("/status").text
    return body[body.index("<h2>Schedule and storage</h2>") : body.index("<h2>Recent runs</h2>")]


def test_status_shows_the_next_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control: Path = tmp_path / "control"
    monkeypatch.setenv("CONTROL_DIR", str(control))
    client: TestClient = make_app(tmp_path, monkeypatch)
    assert "Next run: not scheduled yet" in _schedule(client)
    files.set_next_run(control, datetime.now(UTC) + timedelta(hours=2, minutes=5, seconds=30))
    assert re.search(r"Next run: \d{4}-\d\d-\d\d \d\d:\d\d UTC \(in 2h 05m\)", _schedule(client))
    files.set_next_run(control, datetime.now(UTC) + timedelta(minutes=12, seconds=30))
    assert "(in 12m)" in _schedule(client)
    files.set_next_run(control, datetime.now(UTC) - timedelta(minutes=1))
    assert "Next run: starting now, or in progress" in _schedule(client)
    files.set_lock(control, True)
    assert "Next run: held while locked" in _schedule(client)


def test_status_counts_down_the_daily_run_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_DAY", "3")
    client: TestClient = make_app(tmp_path, monkeypatch)
    now: datetime = datetime.now(UTC)
    earlier: list[datetime] = [now - timedelta(hours=30), now - timedelta(hours=5)]
    add_runs(tmp_path, [{"started_at": t.isoformat(), "finished_at": t.isoformat()} for t in earlier], ())
    assert "Runs: 2 of 3 left in the last 24h" in _schedule(client)
    add_runs(
        tmp_path,
        [
            {"started_at": (now - timedelta(hours=h)).isoformat(), "finished_at": now.isoformat()}
            for h in (4, 3)
        ],
        (),
    )
    allowed: str = (now + timedelta(hours=19)).strftime("%Y-%m-%d %H:")
    schedule: str = _schedule(client)
    assert "Runs: 0 of 3 left in the last 24h; the next is allowed at " + allowed in schedule
    monkeypatch.setenv("MAX_RUNS_PER_DAY", "0")
    assert "no daily run limit" in _schedule(make_app(tmp_path, monkeypatch, seed=""))


def test_status_shows_the_allowlist_and_a_held_refresh(
    con: sqlite3.Connection, scraper_app: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "Allowlist: not in use" in _schedule(scraper_app)
    db.store_following(con, ["a", "b"])
    today: str = datetime.now(UTC).strftime("%Y-%m-%d")
    assert re.search(
        rf"Allowlist: 2 account\(s\), refreshed {today} \d\d:\d\d UTC(<br>|</)", _schedule(scraper_app)
    )
    monkeypatch.setattr(config, "FOLLOWING_SHRINK_PERCENT", 75)
    assert db.store_following(con, ["a"]) == (1, 2)
    assert "a refresh that found 1 is held back" in _schedule(scraper_app)


class Disk(NamedTuple):
    total: int
    used: int
    free: int


def test_status_shows_disk_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    media: Path = tmp_path / "media"
    (media / "stories").mkdir(parents=True)
    path: Path
    size: int
    for path, size in ((media / "a.webp", 3 * 2**20), (media / "stories" / "b.webp", 2**20)):
        path.touch()
        os.truncate(path, size)  # sparse: the page reads sizes, not contents
    (media / "gone.webp").symlink_to(media / "missing")  # unreadable, left out
    wal: Path = tmp_path / "posts.sqlite-wal"
    wal.touch()
    os.truncate(wal, 2**20)

    def disk_usage(path: Path) -> Disk:
        return Disk(10 * 2**30, 5 * 2**30, 5 * 2**30)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    assert "Disk: media 4 MiB (2 file(s)), database 1 MiB, 5.0 GiB free" in _schedule(client)
