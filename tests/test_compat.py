import sqlite3
from datetime import UTC, datetime

from instadroid import db, device

from tests.support import record_run_ago

IMAGE: str = "erstt/redroid:13.0.0_ndk_ChromeOS"


def _on(ig: str) -> device.DeviceSnapshot:
    return {"ig_version": ig, "redroid_image": IMAGE, "selector_profile": "v446"}


def _at(hour: int) -> datetime:
    return datetime(2026, 9, 14, hour, tzinfo=UTC)


def test_version_pairs_summarizes_runs_per_image_and_build(con: sqlite3.Connection) -> None:
    record_run_ago(con, 0, now=_at(10), snapshot=_on("445.0.0.45.83"), new_posts=2)
    record_run_ago(con, 0, now=_at(11), snapshot=_on("446.0.0.49.77"), new_posts=1, warning="memory guard")
    record_run_ago(con, 0, now=_at(12), snapshot=_on("446.0.0.49.77"), new_posts=6)
    record_run_ago(con, 0, "DeviceNotReady", now=_at(13), snapshot=_on("446.0.0.49.77"))
    record_run_ago(con, 0, "adb offline", now=_at(14))  # never reached the device

    pairs: list[db.VersionPair] = db.version_pairs(con)
    assert pairs == [
        {
            "redroid_image": IMAGE,
            "ig_version": "445.0.0.45.83",
            "selector_profile": "v446",
            "runs": 1,
            "clean_runs": 1,
            "ok_runs": 1,
            "new_posts": 2,
            "last_run": "2026-09-14T10:00:00+00:00",
        },
        {
            "redroid_image": IMAGE,
            "ig_version": "446.0.0.49.77",
            "selector_profile": "v446",
            "runs": 3,
            "clean_runs": 1,
            "ok_runs": 2,
            "new_posts": 7,
            "last_run": "2026-09-14T13:00:00+00:00",
        },
    ]
