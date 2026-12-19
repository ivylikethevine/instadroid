"""Typed reads of what the tests get back, JSON bodies and SQLite rows (json.loads and sqlite3 both hand
back Any; the row reads build on shared.sqlrows), database seeding, scripted replies for the fakes, fake
urlopen() and subprocess.run(), stand-in commands on PATH and shell scripts run by bash, files aged on disk,
running scraper.py's command line, and the root profile with its feed fixture, shared across test modules."""

import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Self, TypeIs, Unpack

import igprofiles
import pytest
import scraper
from httpx2 import Response
from igprofiles import BaseProfile
from instadroid import config, db, device, diagnostics
from shared import sqlrows
from shared.jsonvalues import JSON as Json
from shared.jsonvalues import loads
from shared.sqlrows import SqlValue

V424: BaseProfile = igprofiles.load("v424")
FEED_445: Path = igprofiles.fixture("v424", "feed_445.xml")
FEED_445_XML: str = FEED_445.read_text()


def stub_commands(folder: Path, scripts: dict[str, str]) -> Path:
    """Stand-in executables, each script written into `folder` (made if missing) and made runnable; put the
    folder first on PATH to use them."""
    folder.mkdir(parents=True, exist_ok=True)
    name: str
    body: str
    for name, body in scripts.items():
        path: Path = folder / name
        path.write_text(body)
        path.chmod(0o755)
    return folder


def path_first(folder: Path) -> dict[str, str]:
    """The environment with `folder` first on PATH."""
    return {**os.environ, "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}"}


def source_and_run(script: Path, snippet: str, env: dict[str, str] | None = None) -> list[str]:
    """Source `script` in bash (strict mode), run `snippet` after it, and give the lines it printed."""
    done: subprocess.CompletedProcess[str] = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f'. "{script}"\n{snippet}'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return done.stdout.splitlines()


def backdate(path: Path, days: float) -> Path:
    """Set `path`'s modification time `days` ago."""
    at: float = time.time() - days * 86400
    os.utime(path, (at, at))
    return path


def dump_stems(directory: Path) -> list[str]:
    """The names of the hierarchy dumps in `directory`, without their suffix, sorted."""
    suffix: str = diagnostics.HIERARCHY_SUFFIX
    return sorted(p.name.removesuffix(suffix) for p in directory.glob(f"*{suffix}"))


def json_body(r: Response) -> Json:
    """A response's JSON body (what r.json() returns, but typed)."""
    return loads(r.content)


def json_object(r: Response) -> dict[str, Json]:
    """A response's JSON body, which must be an object."""
    body: Json = json_body(r)
    assert isinstance(body, dict), body
    return body


def json_items(r: Response) -> list[Json]:
    """A JSON Feed response's items."""
    items: Json = json_object(r)["items"]
    assert isinstance(items, list)
    return items


def json_at(value: Json, *path: str) -> Json:
    """value[path[0]][path[1]]..., where every step must be an object."""
    key: str
    for key in path:
        assert isinstance(value, dict), f"expected an object at {key!r}, got {value!r}"
        value = value[key]
    return value


def fetch_row(cur: sqlite3.Cursor) -> sqlite3.Row:
    """The cursor's next row, which must exist."""
    row: sqlite3.Row | None = sqlrows.fetch_one(cur)
    assert row is not None, "the query returned no rows"
    return row


def row_dict(row: sqlite3.Row) -> dict[str, SqlValue]:
    """A row as {column: value}."""
    return dict(zip(row.keys(), sqlrows.values(row), strict=True))


def sql_column(cur: sqlite3.Cursor) -> list[SqlValue]:
    """The first column of every remaining row."""
    return [sqlrows.cell(row, 0) for row in sqlrows.fetch_all(cur)]


def sql_strs(cur: sqlite3.Cursor) -> list[str]:
    """The first column of every remaining row, which must be text."""
    return [sqlrows.must_str(row, 0) for row in sqlrows.fetch_all(cur)]


def sql_rows(cur: sqlite3.Cursor) -> list[tuple[SqlValue, ...]]:
    """Every remaining row as a tuple."""
    return [sqlrows.values(row) for row in sqlrows.fetch_all(cur)]


def post_row(con: sqlite3.Connection, post_id: str) -> sqlite3.Row:
    """The stored post `post_id`, which must exist."""
    return fetch_row(con.execute("SELECT * FROM posts WHERE id = ?", (post_id,)))


def legacy_db(columns: str = "") -> sqlite3.Connection:
    """A database from before the migrations at config.DB_PATH (conftest's `db_paths`), open for seeding:
    a posts table without posted_at or updated_at, unless `columns` adds them."""
    con: sqlite3.Connection = sqlite3.connect(config.DB_PATH)
    con.execute(
        f"""CREATE TABLE posts (
            id TEXT PRIMARY KEY, username TEXT NOT NULL, kind TEXT, posted_date TEXT,
            caption TEXT, media_file TEXT, scraped_at TEXT NOT NULL,
            hash TEXT, url TEXT, place TEXT{columns}
        )"""
    )
    return con


def reopen_at(con: sqlite3.Connection, migration: Callable[[sqlite3.Connection], None]) -> sqlite3.Connection:
    """Close `con` as a database that has run every migration before `migration`, and open it again with
    db_init(), which runs that one and every later one."""
    con.execute(f"PRAGMA user_version = {db.MIGRATIONS.index(migration)}")
    con.commit()
    con.close()
    return db.db_init()


def fully_migrated(con: sqlite3.Connection) -> bool:
    return sqlrows.scalar(con.execute("PRAGMA user_version")) == len(db.MIGRATIONS)


def _is_queue[T](reply: T | list[T]) -> TypeIs[list[T]]:
    return isinstance(reply, list)


def scripted_reply[T, D](replies: dict[str, T | list[T]], command: str, default: D) -> T | D:
    """What a fake answers `command` with: the reply of the first prefix in `replies` it starts with ("" matches
    every command), else `default`. A list holds one reply per call, its last one repeating."""
    prefix: str
    reply: T | list[T]
    for prefix, reply in replies.items():
        if command.startswith(prefix):
            if not _is_queue(reply):
                return reply
            return reply.pop(0) if len(reply) > 1 else reply[0]
    return default


def record_run_ago(
    con: sqlite3.Connection,
    minutes: float,
    error: str | None = None,
    *,
    now: datetime | None = None,
    new_posts: int = 0,
    snapshot: device.DeviceSnapshot | None = None,
    **stats: Unpack[db.RunMetrics],
) -> None:
    """A runs row that started and finished `minutes` before `now` (default: the current time); by
    default with no device snapshot and no new posts."""
    at: str = ((now or datetime.now(UTC)) - timedelta(minutes=minutes)).isoformat()
    db.record_run(con, at, at, new_posts, error, snapshot or {}, **stats)


def record_drift_baseline(con: sqlite3.Connection, runs: int = 5) -> None:
    """`runs` successful runs, the baseline a selector-drift check compares a run with."""
    for _ in range(runs):
        record_run_ago(con, 0, cards_per_screen=4.0, share_captioned=0.8, share_complete=0.9)


def _write_media(media_file: str | None, media: bytes | None) -> None:
    """MEDIA_DIR/`media_file` with the bytes `media`, parent directories included; nothing when either is
    None."""
    if media_file and media is not None:
        path: Path = config.MEDIA_DIR / media_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(media)


def insert_post(
    con: sqlite3.Connection,
    post_id: str,
    *,
    username: str = "u",
    kind: str = "photo",
    caption: str | None = "cap",
    posted_date: str | None = "x",
    place: str | None = None,
    days_old: float = 1,
    now: datetime | None = None,
    dated: bool = True,
    media_file: str | None = None,
    media: bytes | None = b"x",
    h: str | None = None,
    url: str | None = None,
    permalink_attempts: int = 0,
) -> None:
    """A post scraped and last updated `days_old` days before `now` (default: the current time), with hash
    `h` (default: `post_id`). A `media_file` is written with the bytes `media`, parent directories included;
    `media=None` leaves the file to the caller. `dated=False` leaves its posted date and time empty, as for a
    card that showed none; otherwise it was posted when it was scraped."""
    ts: str = ((now or datetime.now(UTC)) - timedelta(days=days_old)).isoformat()
    _write_media(media_file, media)
    con.execute(
        "INSERT INTO posts (id, username, kind, posted_date, caption, media_file, scraped_at, hash, url, place,"
        " posted_at, updated_at, permalink_attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            post_id, username, kind, posted_date if dated else None, caption, media_file, ts, h or post_id, url,
            place, ts if dated else None, ts, permalink_attempts,
        ),
    )  # fmt: skip
    con.commit()


def insert_slide(
    con: sqlite3.Connection, post_id: str, idx: int, media_file: str, *, media: bytes | None = b"x"
) -> None:
    """A carousel slide of `post_id` in the media table, its file written as insert_post() writes one."""
    _write_media(media_file, media)
    con.execute("INSERT INTO media (post_id, idx, file) VALUES (?, ?, ?)", (post_id, idx, media_file))
    con.commit()


def insert_story(
    con: sqlite3.Connection,
    story_id: str,
    scraped_at: str,
    *,
    username: str = "u",
    media_file: str | None = None,
    media: bytes | None = b"x",
) -> None:
    """A story row. A `media_file` is written as insert_post() writes one."""
    _write_media(media_file, media)
    con.execute(
        "INSERT INTO stories (id, username, media_file, kind, posted_date, scraped_at)"
        " VALUES (?,?,?,'story','1h',?)",
        (story_id, username, media_file, scraped_at),
    )
    con.commit()


def run_scraper(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    """Run `python scraper.py *args` in this process (test_scraper_cli runs it as a script once)."""
    monkeypatch.setattr(sys, "argv", ["scraper.py", *args])
    scraper.main(list(args))


def fake_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    raises: Exception | None = None,
) -> list[list[str]]:
    """Patch subprocess.run to answer every command with this result, or raise `raises`. Returns the list
    the commands are recorded in."""
    commands: list[list[str]] = []

    def run(cmd: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(cmd))
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(list(cmd), returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", run)
    return commands


class UrlResponse:
    """What a monkeypatched urllib.request.urlopen returns: an empty response that is its own context
    manager (the part of common.UrlResponse the project uses)."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return b""


@dataclass
class UrlopenCalls:
    """What a fake urlopen was handed, in call order; a plain URL is recorded as its Request."""

    requests: list[urllib.request.Request] = field(default_factory=list[urllib.request.Request])
    timeouts: list[float | None] = field(default_factory=list[float | None])


def record_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    fail: Exception | Callable[[urllib.request.Request], Exception | None] | None = None,
) -> UrlopenCalls:
    """Patch urllib.request.urlopen to record each call and answer with an empty response. `fail` is raised
    instead: an exception for every call, or a function giving a request's exception (None lets it through)."""
    calls: UrlopenCalls = UrlopenCalls()

    def urlopen(request: str | urllib.request.Request, timeout: float | None = None) -> UrlResponse:
        recorded: urllib.request.Request = (
            urllib.request.Request(request) if isinstance(request, str) else request
        )
        calls.requests.append(recorded)
        calls.timeouts.append(timeout)
        failure: Exception | None = fail if fail is None or isinstance(fail, Exception) else fail(recorded)
        if failure is not None:
            raise failure
        return UrlResponse()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return calls
