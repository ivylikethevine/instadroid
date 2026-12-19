"""Retention: pruning old posts, expired stories, orphaned media, and the media size cap."""

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from instadroid import config, db, retention
from shared import sqlrows

from tests.support import insert_post, insert_slide, insert_story, sql_column

MIB: int = 2**20

type Insert = Callable[[sqlite3.Connection, str, float, str], None]


def _post(con: sqlite3.Connection, post_id: str, days_old: float, media_file: str) -> None:
    insert_post(con, post_id, days_old=days_old, media_file=media_file)


def _story(con: sqlite3.Connection, story_id: str, days_old: float, media_file: str) -> None:
    scraped_at: str = (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
    insert_story(con, story_id, scraped_at, media_file=media_file)


KINDS: pytest.MarkDecorator = pytest.mark.parametrize(
    ("insert", "prune", "table", "folder"),
    [
        (_post, retention.prune_old_posts, "posts", ""),
        (_story, retention.prune_expired_stories, "stories", "stories/"),
    ],
    ids=["posts", "stories"],
)


@KINDS
def test_pruning_deletes_rows_and_media_past_retain_days(
    con: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    insert: Insert,
    prune: Callable[[sqlite3.Connection], None],
    table: str,
    folder: str,
) -> None:
    media: Path = config.MEDIA_DIR
    monkeypatch.setattr(config, "RETAIN_DAYS", 30)
    insert(con, "old", 45, f"{folder}old.jpg")
    insert(con, "new", 1, f"{folder}new.jpg")

    prune(con)

    assert set(sql_column(con.execute(f"SELECT id FROM {table}"))) == {"new"}
    assert not (media / f"{folder}old.jpg").exists()
    assert (media / f"{folder}new.jpg").exists()


@KINDS
def test_pruning_is_off_when_retain_days_is_zero(
    con: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    insert: Insert,
    prune: Callable[[sqlite3.Connection], None],
    table: str,
    folder: str,
) -> None:
    monkeypatch.setattr(config, "RETAIN_DAYS", 0)
    insert(con, "ancient", 9999, f"{folder}ancient.jpg")

    prune(con)

    assert sqlrows.scalar(con.execute(f"SELECT COUNT(*) FROM {table}")) == 1
    assert (config.MEDIA_DIR / f"{folder}ancient.jpg").exists()


def test_orphan_sweep_covers_both_media_formats(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    media: Path = config.MEDIA_DIR
    monkeypatch.setattr(config, "RETAIN_DAYS", 0)
    insert_post(con, "old", days_old=1, media_file="old.jpg")
    insert_post(con, "new", days_old=1, media_file="new.webp")
    (media / "orphan.jpg").write_bytes(b"x")
    (media / "orphan.webp").write_bytes(b"x")
    (media / "notes.txt").write_bytes(b"x")  # not media: never touched

    retention.prune_old_posts(con)

    assert {f.name for f in media.iterdir()} == {"old.jpg", "new.webp", "notes.txt"}


def test_the_orphan_sweep_leaves_a_missing_media_directory_alone(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing: Path = config.MEDIA_DIR / "missing"
    monkeypatch.setattr(config, "MEDIA_DIR", missing)
    retention.prune_old_posts(con)  # a run that captured nothing: no media directory yet
    assert not missing.exists()


def test_prune_old_posts_also_removes_extra_carousel_media(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    media: Path = config.MEDIA_DIR
    monkeypatch.setattr(config, "RETAIN_DAYS", 30)
    insert_post(con, "old", days_old=45, media_file="old.jpg")
    insert_slide(con, "old", 1, "old_1.jpg")

    retention.prune_old_posts(con)

    assert sqlrows.scalar(con.execute("SELECT COUNT(*) FROM posts WHERE id='old'")) == 0
    assert sqlrows.scalar(con.execute("SELECT COUNT(*) FROM media WHERE post_id='old'")) == 0
    assert not (media / "old.jpg").exists()
    assert not (media / "old_1.jpg").exists()


def test_the_orphan_sweep_covers_avatars_and_stories_and_nothing_else(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    media: Path = config.MEDIA_DIR
    monkeypatch.setattr(config, "RETAIN_DAYS", 0)
    folder: str
    for folder in ("avatars", "stories", "stories/sub", "other"):
        (media / folder).mkdir()
    db.upsert_account(con, "someone", "avatars/someone.webp")
    _story(con, "kept", 1, "stories/kept.jpg")
    files: list[str] = [
        "avatars/someone.webp",
        "avatars/someone.jpg",  # its old format: no row names it
        "stories/kept.jpg",
        "stories/tmp_someone_1.jpg",  # a capture never stored
        "stories/notes.txt",  # not a media file
        "stories/sub/deep.jpg",  # below the media folders
        "other/stray.jpg",  # not a media folder
    ]
    name: str
    for name in files:
        (media / name).write_bytes(b"x")

    retention.prune_old_posts(con)

    assert [n for n in files if (media / n).exists()] == [
        "avatars/someone.webp",
        "stories/kept.jpg",
        "stories/notes.txt",
        "stories/sub/deep.jpg",
        "other/stray.jpg",
    ]


def test_size_cap_disabled_when_media_max_mb_is_zero(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MEDIA_MAX_MB", 0)
    insert_post(con, "a", days_old=1, media_file="a.jpg", media=b"x" * MIB)

    retention.prune_old_posts(con)

    assert sqlrows.scalar(con.execute("SELECT COUNT(*) FROM posts")) == 1


# A fresh database is well under 1 MiB, so with these files a 2 MiB cap is reached only by dropping the
# 3 MiB post.


def test_size_cap_removes_oldest_posts_first_when_over_budget(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    media: Path = config.MEDIA_DIR
    monkeypatch.setattr(config, "MEDIA_MAX_MB", 2)
    insert_post(con, "older", days_old=5, media_file="older.jpg", media=b"x" * 3 * MIB)
    insert_post(con, "newer", days_old=1, media_file="newer.jpg", media=b"x" * (MIB // 2))

    retention.prune_old_posts(con)

    assert set(sql_column(con.execute("SELECT id FROM posts"))) == {"newer"}
    assert not (media / "older.jpg").exists()
    assert (media / "newer.jpg").exists()


def test_size_cap_stops_when_no_posts_remain(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MEDIA_MAX_MB", 0.0000001)  # unreachable even with zero posts
    insert_post(con, "only", days_old=1, media_file="only.jpg")

    retention.prune_old_posts(con)  # must terminate rather than spin

    assert sqlrows.scalar(con.execute("SELECT COUNT(*) FROM posts")) == 0


def test_size_cap_counts_a_media_file_that_is_already_gone_as_empty(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MEDIA_MAX_MB", 2)
    insert_post(con, "gone", days_old=3, media_file="gone.jpg", media=None)  # e.g. removed by hand
    insert_post(con, "big", days_old=1, media_file="big.jpg", media=b"x" * 3 * MIB)

    retention.prune_old_posts(con)  # "gone" frees nothing, so "big" has to go too

    assert sql_column(con.execute("SELECT id FROM posts")) == []


def test_size_cap_leaves_everything_alone_while_under_budget(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MEDIA_MAX_MB", 10_000)
    insert_post(con, "a", days_old=1, media_file="a.jpg")

    retention.prune_old_posts(con)

    assert sql_column(con.execute("SELECT id FROM posts")) == ["a"] and (config.MEDIA_DIR / "a.jpg").exists()
