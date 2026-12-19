"""The feed server under test: it reads its settings from the environment at import, so each test
sets the environment and imports a fresh copy. Tests change its database between requests with hand-written
SQL: these are the older schemas the server has to keep reading. A database with the scraper's own schema
comes from conftest's `con` fixture, served by conftest's `scraper_app`."""

import sqlite3
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from PIL import Image
from shared.sqlrows import SqlValue

TOKEN: str = "s3cret-token"
FRSS: str = "https://freshrss.org/opml"  # the namespace of FreshRSS's OPML attributes

# The legacy posts table: no updated_at, and no media, accounts or stories tables beside it.
POSTS_TABLE: str = """
CREATE TABLE posts (id TEXT PRIMARY KEY, username TEXT, kind TEXT, posted_date TEXT, caption TEXT,
    media_file TEXT, scraped_at TEXT, hash TEXT, url TEXT, place TEXT, posted_at TEXT);
"""
# Two posts, scraped in the order a run actually finds them (newest post first), so scraped_at DESC would
# get the order backwards; posted_at DESC must recover the true chronological order.
TWO_POSTS: str = (
    POSTS_TABLE
    + """
INSERT INTO posts VALUES ('ABC', 'someone', 'photo', '2 days ago', 'Hi <there>', 'ABC.jpg',
    '2026-09-08T08:00:00+00:00', 'h1', 'https://www.instagram.com/p/ABC/', 'Anytown',
    '2026-09-08T09:00:00+00:00');
INSERT INTO posts VALUES ('h2', 'other', 'video', 'August 1', '', NULL,
    '2026-09-08T10:00:00+00:00', 'h2', NULL, NULL, '2026-09-07T09:00:00+00:00');
"""
)
# The posts table once updated_at was added, and the tables added beside it; a seed adds their rows.
POSTS_UPDATED_AT: str = """
CREATE TABLE posts (id TEXT PRIMARY KEY, username TEXT, kind TEXT, posted_date TEXT, caption TEXT,
    media_file TEXT, scraped_at TEXT, hash TEXT, url TEXT, place TEXT, posted_at TEXT, updated_at TEXT);
"""
MEDIA_TABLE: str = "CREATE TABLE media (post_id TEXT, idx INTEGER, file TEXT);\n"
STORIES_TABLE: str = """
CREATE TABLE stories (id TEXT PRIMARY KEY, username TEXT, media_file TEXT, kind TEXT,
    posted_date TEXT, scraped_at TEXT);
"""
ACCOUNTS_TABLE: str = (
    "CREATE TABLE accounts (username TEXT PRIMARY KEY, avatar_file TEXT, avatar_updated_at TEXT);\n"
)


def make_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed: str = TWO_POSTS,
    tz: str = "",
    public_url: str | None = "http://feed.test",
    token: str | None = None,
) -> TestClient:
    """A fresh feed server over tmp_path/posts.sqlite, created by the SQL script `seed` ("" leaves the
    database as it is, or an empty file with no tables), with TZ set to `tz`, PUBLIC_URL to `public_url`
    (None leaves it unset) whatever the environment has, and FEED_TOKEN to `token` when given."""
    db: Path = tmp_path / "posts.sqlite"
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    if public_url is None:
        monkeypatch.delenv("PUBLIC_URL", raising=False)
    else:
        monkeypatch.setenv("PUBLIC_URL", public_url)
    monkeypatch.setenv("TZ", tz)
    if token is not None:
        monkeypatch.setenv("FEED_TOKEN", token)
    con: sqlite3.Connection = sqlite3.connect(db)
    con.executescript(seed)
    con.close()
    # Forget every feedserver module, so this import reads the environment again.
    name: str
    for name in [n for n in sys.modules if n == "feedserver" or n.startswith("feedserver.")]:
        del sys.modules[name]
    import feedserver

    return TestClient(feedserver.app)


def shared_app(folder: Path, seed: str = TWO_POSTS, token: str | None = None) -> TestClient:
    """make_app() over `folder` for a module's read-only tests, built once: the environment it read is
    restored at once, and the app keeps the settings it read. A test that changes the database or the media
    builds its own."""
    mp: pytest.MonkeyPatch
    with pytest.MonkeyPatch.context() as mp:
        return make_app(folder, mp, seed, token=token)


def bearer(token: str = TOKEN) -> dict[str, str]:
    """The headers that carry `token` as a bearer token."""
    return {"Authorization": f"Bearer {token}"}


def feed_sql(tmp_path: Path, *statements: str | tuple[str, Sequence[SqlValue]]) -> None:
    """Run each statement (SQL, or SQL and its parameters) on make_app's database, and commit."""
    con: sqlite3.Connection
    statement: str | tuple[str, Sequence[SqlValue]]
    with closing(sqlite3.connect(tmp_path / "posts.sqlite")) as con:
        for statement in statements:
            if isinstance(statement, str):
                con.execute(statement)
            else:
                con.execute(statement[0], statement[1])
        con.commit()


def etag_changes(client: TestClient, path: str, change: Callable[[], object]) -> Response:
    """What `path` serves once `change` has run, asked with the ETag it served before: a 200 under a new
    ETag."""
    etag: str = client.get(path).headers["etag"]
    _ = change()
    second: Response = client.get(path, headers={"if-none-match": etag})
    assert second.status_code == 200
    assert second.headers["etag"] != etag
    return second


def opml_category(text: str | bytes) -> ET.Element:
    """The first category outline of an OPML document (an /opml answer has one, a groups file aside)."""
    category: ET.Element | None = ET.fromstring(text).find("./body/outline")
    assert category is not None
    return category


def opml_urls(r: Response) -> list[str | None]:
    """The feed URLs of an /opml answer, in outline order."""
    return [o.get("xmlUrl") for o in opml_category(r.text).findall("outline")]


# The device columns of a legacy runs table; a table without them is older still.
DEVICE_COLUMNS: tuple[str, ...] = ("android_release TEXT", "android_sdk TEXT", "device_product TEXT")


def run_ago(minutes: float, duration: float = 5, **columns: SqlValue) -> dict[str, SqlValue]:
    """A runs row for add_runs(): started `minutes` ago and took `duration` minutes, with `columns`."""
    started: datetime = datetime.now(UTC) - timedelta(minutes=minutes)
    return {
        "started_at": started.isoformat(),
        "finished_at": (started + timedelta(minutes=duration)).isoformat(),
        **columns,
    }


def add_runs(
    tmp_path: Path, runs: Sequence[Mapping[str, SqlValue]], columns: Sequence[str] = DEVICE_COLUMNS
) -> None:
    """Rows, each {column: value}, in make_app's database's legacy runs table: its first columns plus
    `columns`, created if it isn't there yet."""
    feed_sql(
        tmp_path,
        "CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,"
        f" finished_at TEXT NOT NULL, new_posts INTEGER, error TEXT{''.join(f', {c}' for c in columns)})",
        *(
            (f"INSERT INTO runs ({', '.join(run)}) VALUES ({', '.join('?' * len(run))})", tuple(run.values()))
            for run in runs
        ),
    )


def write_image(path: Path, size: tuple[int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "blue").save(path)
