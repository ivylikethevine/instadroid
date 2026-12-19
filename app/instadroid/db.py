"""The SQLite schema, numbered migrations, runs, accounts, and duplicate-post merging."""

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ReadOnly, TypedDict, Unpack

from shared import sqlrows
from shared.timestamps import parse_iso

from . import common, config, device, parsing, retention
from .common import log


class PostRow(TypedDict):
    """A posts table row, as a live scrape writes it."""

    id: str  # the permalink shortcode, or the card's hash when no permalink was captured
    username: str
    kind: str
    posted_date: str
    caption: str
    media_file: str | None
    scraped_at: str  # first seen
    hash: str  # parsing.post_id() of the card
    alt_hash: str | None  # its post_id() under the other caption form (collapsed or expanded), if they differ
    url: str | None
    place: str
    posted_at: str | None
    updated_at: str  # last changed (e.g. merged); drives the feed ETag
    ig_version: str | None


class StoredPost(TypedDict):
    """A posts table row as it may be stored: rows written before a column existed, or migrated, can
    hold NULL in any column but id, username and scraped_at. Read-only, so a PostRow is one too."""

    id: ReadOnly[str]
    username: ReadOnly[str]
    kind: ReadOnly[str | None]
    posted_date: ReadOnly[str | None]
    caption: ReadOnly[str | None]
    media_file: ReadOnly[str | None]
    scraped_at: ReadOnly[str]
    hash: ReadOnly[str | None]
    alt_hash: ReadOnly[str | None]
    url: ReadOnly[str | None]
    place: ReadOnly[str | None]
    posted_at: ReadOnly[str | None]
    updated_at: ReadOnly[str | None]
    ig_version: ReadOnly[str | None]


class RunMetrics(TypedDict, total=False):
    """The runs columns a scrape reports besides its new post count (scrape.RunStats's `metrics`)."""

    link_sheet_failures: int
    link_clipboard_failures: int
    new_stories: int
    filtered_posts: int
    warning: str | None
    cards_per_screen: float
    share_captioned: float
    share_complete: float
    mem_peak_mb: int | None
    oom_kills: int | None
    transient: bool  # the error was one a short wait usually fixes (device.is_transient())


class RunRow(device.DeviceSnapshot, RunMetrics):
    """A runs table row."""

    started_at: str
    finished_at: str
    new_posts: int
    error: str | None


class VersionPair(TypedDict):
    """One row of version_pairs()."""

    redroid_image: str | None
    ig_version: str
    selector_profile: str | None
    runs: int
    clean_runs: int
    ok_runs: int
    new_posts: int
    last_run: str


def stored_post(row: sqlite3.Row) -> StoredPost:
    """A posts row read with `SELECT *`."""
    text: Callable[[sqlite3.Row, int | str], str | None] = sqlrows.cell_str
    return {
        "id": sqlrows.must_str(row, "id"),
        "username": sqlrows.must_str(row, "username"),
        "kind": text(row, "kind"),
        "posted_date": text(row, "posted_date"),
        "caption": text(row, "caption"),
        "media_file": text(row, "media_file"),
        "scraped_at": sqlrows.must_str(row, "scraped_at"),
        "hash": text(row, "hash"),
        "alt_hash": text(row, "alt_hash"),
        "url": text(row, "url"),
        "place": text(row, "place"),
        "posted_at": text(row, "posted_at"),
        "updated_at": text(row, "updated_at"),
        "ig_version": text(row, "ig_version"),
    }


def db_init() -> sqlite3.Connection:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con: sqlite3.Connection = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute(
        """CREATE TABLE IF NOT EXISTS posts (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            kind TEXT,
            posted_date TEXT,
            caption TEXT,
            media_file TEXT,
            scraped_at TEXT NOT NULL
        )"""
    )
    # ig_version: the Instagram versionName that scraped the post, so a parsing quirk can be traced
    # to the app build that produced it. NULL for posts stored before this column existed.
    # permalink_attempts: Copy link tries spent backfilling a hash-id post (scrape._backfill_permalink()).
    # alt_hash: the card's hash under its other caption form, so a post is recognised collapsed or expanded.
    _add_columns(
        con,
        "posts",
        {
            **dict.fromkeys(("hash", "url", "place", "posted_at", "updated_at", "ig_version"), "TEXT"),
            "permalink_attempts": "INTEGER NOT NULL DEFAULT 0",
            "alt_hash": "TEXT",
        },
    )
    con.execute("CREATE INDEX IF NOT EXISTS posts_hash ON posts(hash)")
    con.execute("CREATE INDEX IF NOT EXISTS posts_alt_hash ON posts(alt_hash)")
    con.execute("CREATE INDEX IF NOT EXISTS posts_username_posted_at ON posts(username, posted_at)")
    con.execute("CREATE INDEX IF NOT EXISTS posts_scraped_at ON posts(scraped_at)")  # alerts' newest post
    # The feed server's sort key (feedserver/queries.py's SORT_AT, spelled the same so SQLite matches
    # it): every feed and /browse page reads posts newest first, across accounts or within one.
    con.execute("CREATE INDEX IF NOT EXISTS posts_sort_at ON posts(COALESCE(posted_at, scraped_at), id)")
    con.execute(
        "CREATE INDEX IF NOT EXISTS posts_username_sort_at"
        " ON posts(username, COALESCE(posted_at, scraped_at), id)"
    )
    con.execute(
        # idx is 1-based: the cover image stays in posts.media_file as today, this only holds
        # additional carousel slides, so no data migration is needed for any existing post.
        """CREATE TABLE IF NOT EXISTS media (
            post_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            file TEXT NOT NULL,
            PRIMARY KEY (post_id, idx)
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS accounts (
            username TEXT PRIMARY KEY,
            account_id TEXT,
            avatar_file TEXT,
            avatar_updated_at TEXT
        )"""
    )
    con.execute(
        # id is a content hash of the captured crop (see stories.capture_story_media()) — stories have no
        # public permalink/shortcode the way posts do, so there's no other stable identity to key
        # on. No pre-existing data to migrate: this table starts empty on every DB.
        """CREATE TABLE IF NOT EXISTS stories (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            media_file TEXT,
            kind TEXT,
            posted_date TEXT,
            scraped_at TEXT NOT NULL
        )"""
    )
    # phash: stories._dhash() of the crop, for catching a re-capture of a story already stored. text:
    # what STORY_OCR read off the frame (ocr.py); NULL until it has been read, "" when it found none.
    _add_columns(con, "stories", {"phash": "TEXT", "text": "TEXT"})
    con.execute("CREATE INDEX IF NOT EXISTS stories_username ON stories(username)")
    con.execute("CREATE INDEX IF NOT EXISTS stories_scraped_at ON stories(scraped_at)")
    con.execute(
        # Open failure alerts, one row per kind (see alerts.update()); the feed server shows them.
        """CREATE TABLE IF NOT EXISTS alerts (
            kind TEXT PRIMARY KEY,
            message TEXT NOT NULL,
            raised_at TEXT NOT NULL
        )"""
    )
    con.execute(
        # The whole table is replaced atomically on every successful refresh (see
        # navigation.refresh_following_list()) rather than upserted row by row, so an unfollow is reflected
        # simply by that username's row no longer existing after the next refresh — every row
        # shares the same updated_at, which also doubles as "when was this list last refreshed."
        """CREATE TABLE IF NOT EXISTS following (
            username TEXT PRIMARY KEY,
            updated_at TEXT NOT NULL
        )"""
    )
    con.execute(
        # A refresh that came back far shorter than the stored list (store_following()), held back
        # for a person: the stored list stays in use until a refresh agrees with it again or
        # `scraper.py following --accept` takes this one.
        """CREATE TABLE IF NOT EXISTS following_pending (
            username TEXT PRIMARY KEY,
            seen_at TEXT NOT NULL
        )"""
    )
    con.execute(
        # A stored post seen again under another username (scrape.py): evidence of a rename, kept
        # until rename_account() moves the history or the post is pruned.
        """CREATE TABLE IF NOT EXISTS rename_candidates (
            old TEXT NOT NULL,
            new TEXT NOT NULL,
            post_id TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (old, new, post_id)
        )"""
    )
    con.execute(
        # A suspected rename a person rejected (`scraper.py rename --dismiss`): never suspected again.
        """CREATE TABLE IF NOT EXISTS rename_dismissals (
            old TEXT NOT NULL,
            new TEXT NOT NULL,
            PRIMARY KEY (old, new)
        )"""
    )
    # The thumbnails reshare.py searches a story frame for, of each stored post's media file, read once:
    # a media file never changes once stored. The images are NULL for one too featureless to place.
    con.execute(
        """CREATE TABLE IF NOT EXISTS post_thumbnails (
            file TEXT PRIMARY KEY,
            coarse_width INTEGER NOT NULL,
            coarse BLOB,
            coarse_height INTEGER,
            fine_width INTEGER NOT NULL,
            fine BLOB,
            fine_height INTEGER
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            new_posts INTEGER,
            error TEXT,
            android_release TEXT,
            android_sdk TEXT,
            device_product TEXT
        )"""
    )
    _add_columns(
        con,
        "runs",
        {
            **dict.fromkeys(
                (
                    "link_sheet_failures",
                    "link_clipboard_failures",
                    "new_stories",
                    "filtered_posts",
                    "mem_peak_mb",
                    "oom_kills",
                    "transient",
                ),
                "INTEGER",
            ),
            **dict.fromkeys(("warning", "ig_version", "redroid_image", "selector_profile"), "TEXT"),
            **dict.fromkeys(("cards_per_screen", "share_captioned", "share_complete"), "REAL"),
        },
    )
    con.commit()
    _migrate(con)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Run each MIGRATIONS entry the database hasn't had yet, in order. PRAGMA user_version counts
    how many have run, and is bumped only after each one finishes, so a crash mid-migration retries
    it on the next start. Append new migrations; never reorder or remove one."""
    done: int = sqlrows.scalar_int(con.execute("PRAGMA user_version")) or 0
    version: int
    migration: Callable[[sqlite3.Connection], None]
    for version, migration in enumerate(MIGRATIONS[done:], start=done + 1):
        migration(con)
        con.execute(f"PRAGMA user_version = {version}")
        con.commit()


def _add_columns(con: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """ALTER TABLE ADD COLUMN for each {name: type} the table doesn't have yet."""
    existing: set[str] = sqlrows.column_names(con, table)
    col: str
    kind: str
    for col, kind in columns.items():
        if col not in existing:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")


def record_run(
    con: sqlite3.Connection,
    started_at: str,
    finished_at: str,
    new_posts: int,
    error: str | None,
    snapshot: device.DeviceSnapshot,
    **stats: Unpack[RunMetrics],
) -> None:
    """Insert one runs row. `snapshot` (see device.device_snapshot()) and `stats` are keyed by runs column
    name, so a new metric only needs its column in db_init(), a RunMetrics key, and a value in
    scrape._scrape_feed()'s `metrics`."""
    row: RunRow = {
        "started_at": started_at,
        "finished_at": finished_at,
        "new_posts": new_posts,
        "error": error,
        "link_sheet_failures": 0,
        "link_clipboard_failures": 0,
        "new_stories": 0,
        "filtered_posts": 0,
        **snapshot,
        **stats,
    }
    insert_row(con, "runs", row)
    con.commit()


def last_run_transient(con: sqlite3.Connection) -> bool:
    """Whether the latest run ended in an error a short wait usually fixes (a run recorded before the
    runs table said so counts as not)."""
    return bool(sqlrows.scalar_int(con.execute("SELECT transient FROM runs ORDER BY id DESC LIMIT 1")))


def consecutive_failures(con: sqlite3.Connection) -> int:
    """How many of the most recent runs, counting back from the newest, ended in an error: what the
    poll loop's failure backoff (scrape.next_sleep_seconds()) is based on, read from the table so a
    restart doesn't forget it."""
    n: int = 0
    r: sqlite3.Row
    for r in sqlrows.fetch_all(con.execute("SELECT error FROM runs ORDER BY id DESC LIMIT 64")):
        if sqlrows.cell_str(r, 0) is None:
            break
        n += 1
    return n


def version_pairs(con: sqlite3.Connection) -> list[VersionPair]:
    """Every redroid image / Instagram build / profile combination this database has run, with its
    run count, clean runs (no error, no warning), posts stored and last run date: the raw data for
    docs/COMPATIBILITY.md (`scraper.py compat`). Runs that never read the device are left out."""
    cur: sqlite3.Cursor = con.execute(
        """SELECT redroid_image, ig_version, selector_profile, COUNT(*) AS runs,
                  SUM(error IS NULL AND COALESCE(warning, '') = '') AS clean_runs,
                  SUM(error IS NULL) AS ok_runs, COALESCE(SUM(new_posts), 0) AS new_posts,
                  MAX(started_at) AS last_run
           FROM runs WHERE ig_version IS NOT NULL
           GROUP BY redroid_image, ig_version, selector_profile
           ORDER BY redroid_image, ig_version, selector_profile"""
    )
    return [
        {
            "redroid_image": sqlrows.cell_str(r, "redroid_image"),
            "ig_version": sqlrows.must_str(r, "ig_version"),
            "selector_profile": sqlrows.cell_str(r, "selector_profile"),
            "runs": sqlrows.must_int(r, "runs"),
            "clean_runs": sqlrows.must_int(r, "clean_runs"),
            "ok_runs": sqlrows.must_int(r, "ok_runs"),
            "new_posts": sqlrows.must_int(r, "new_posts"),
            "last_run": sqlrows.must_str(r, "last_run"),
        }
        for r in sqlrows.fetch_all(cur)
    ]


def check_selector_drift(
    con: sqlite3.Connection,
    cards_per_screen: float,
    share_captioned: float,
    share_complete: float,
    *,
    baseline_runs: int,
    min_runs: int,
    threshold: float,
) -> str | None:
    """Compare this run's parse yield against the rolling average of the last `baseline_runs`
    successful runs (0 turns the check off); returns a warning string if any metric falls below
    `threshold` of its baseline, else None. Requires at least `min_runs` prior runs with a nonzero
    baseline for a given metric before judging it, so a fresh DB or a quiet account can't
    false-positive on its first few runs. The poll loop passes config's SELECTOR_DRIFT_* settings."""
    if not baseline_runs:
        return None
    rows: list[sqlite3.Row] = sqlrows.fetch_all(
        con.execute(
            "SELECT cards_per_screen, share_captioned, share_complete FROM runs"
            " WHERE error IS NULL AND cards_per_screen IS NOT NULL ORDER BY id DESC LIMIT ?",
            (baseline_runs,),
        )
    )
    dropped: list[str] = []
    label: str
    current: float
    key: str
    for label, current, key in (
        ("cards/screen", cards_per_screen, "cards_per_screen"),
        ("captioned", share_captioned, "share_captioned"),
        ("complete", share_complete, "share_complete"),
    ):
        v: float | None
        baseline_vals: list[float] = [v for r in rows if (v := sqlrows.cell_float(r, key)) is not None]
        if len(baseline_vals) < min_runs:
            continue
        baseline: float = sum(baseline_vals) / len(baseline_vals)
        if baseline > 0 and current < baseline * threshold:
            dropped.append(f"{label} {current:.2f} vs {baseline:.2f} baseline ({len(baseline_vals)} runs)")
    return "selector drift? " + "; ".join(dropped) if dropped else None


def upsert_account(con: sqlite3.Connection, username: str, avatar_file: str | None = None) -> None:
    if avatar_file:
        con.execute(
            "INSERT INTO accounts (username, avatar_file, avatar_updated_at) VALUES (?,?,?)"
            " ON CONFLICT(username) DO UPDATE SET avatar_file=excluded.avatar_file,"
            " avatar_updated_at=excluded.avatar_updated_at",
            (username, avatar_file, datetime.now(UTC).isoformat()),
        )
    else:
        con.execute("INSERT OR IGNORE INTO accounts (username) VALUES (?)", (username,))
    con.commit()


def needs_avatar_refresh(con: sqlite3.Connection, username: str) -> bool:
    row: sqlite3.Row | None = sqlrows.fetch_one(
        con.execute("SELECT avatar_updated_at FROM accounts WHERE username=?", (username,))
    )
    return common.older_than(
        sqlrows.cell(row, "avatar_updated_at") if row else None, config.AVATAR_REFRESH_DAYS
    )


def _following_state(con: sqlite3.Connection) -> tuple[int, sqlrows.SqlValue]:
    """(accounts on the stored Following list, when it was last refreshed)."""
    row: sqlite3.Row | None = sqlrows.fetch_one(
        con.execute("SELECT COUNT(*), MAX(updated_at) FROM following")
    )
    return (sqlrows.cell_int(row, 0) or 0, sqlrows.cell(row, 1)) if row else (0, None)


def following_set(con: sqlite3.Connection) -> set[str]:
    """The usernames on the stored Following list."""
    return {sqlrows.must_str(r, 0) for r in sqlrows.fetch_all(con.execute("SELECT username FROM following"))}


def needs_following_refresh(con: sqlite3.Connection) -> bool:
    """Unlike needs_avatar_refresh(), this is a single global check, not per-account: the whole
    Following list is captured (and replaced) in one pass, so there's one "when was this last
    done" timestamp, not one per row. No rows at all means never successfully refreshed."""
    return common.older_than(_following_state(con)[1], config.FOLLOWING_REFRESH_DAYS)


def store_following(
    con: sqlite3.Connection, usernames: list[str], force: bool = False
) -> tuple[int, int] | None:
    """Replace the stored Following list with a refresh's `usernames`, unless the refresh found fewer
        than FOLLOWING_SHRINK_PERCENT of the stored count: a partial scroll or a restricted account
        looks like that, and replacing the list would filter out accounts still followed. Such a refresh
        is held in following_pending, the stored list's refresh time moves on so the schedule doesn't
        retry it every run, and (found, stored) is returned. None when the list was replaced; `force`
    always replaces it."""
    now_iso: str = datetime.now(UTC).isoformat()
    stored: int = _following_state(con)[0]
    shrink: float = config.FOLLOWING_SHRINK_PERCENT
    if not force and shrink > 0 and len(usernames) * 100 < stored * shrink:
        con.execute("DELETE FROM following_pending")
        con.executemany(
            "INSERT INTO following_pending (username, seen_at) VALUES (?, ?)",
            [(u, now_iso) for u in usernames],
        )
        con.execute("UPDATE following SET updated_at = ?", (now_iso,))
        con.commit()
        return len(usernames), stored
    con.execute("DELETE FROM following")
    con.executemany(
        "INSERT INTO following (username, updated_at) VALUES (?, ?)", [(u, now_iso) for u in usernames]
    )
    con.execute("DELETE FROM following_pending")
    con.commit()
    return None


def held_following(con: sqlite3.Connection) -> tuple[int, int] | None:
    """(found, stored) for a refresh store_following() held back, or None when there's none."""
    found: int = sqlrows.scalar_int(con.execute("SELECT COUNT(*) FROM following_pending")) or 0
    if not found:
        return None
    return found, _following_state(con)[0]


def accept_following(con: sqlite3.Connection) -> int:
    """`scraper.py following --accept`: make the held refresh the stored Following list. Returns its
    size, 0 when nothing was held."""
    usernames: list[str] = [
        sqlrows.must_str(r, 0)
        for r in sqlrows.fetch_all(con.execute("SELECT username FROM following_pending"))
    ]
    if usernames:
        _: tuple[int, int] | None = store_following(con, usernames, force=True)
    return len(usernames)


def following_summary(con: sqlite3.Connection) -> str:
    """`scraper.py following`: the stored list's size and refresh time, and any held refresh."""
    stored: int
    refreshed: sqlrows.SqlValue
    stored, refreshed = _following_state(con)
    if not stored:
        return "no Following list stored (FOLLOWING_REFRESH_DAYS turns the allowlist on)"
    lines: list[str] = [f"{stored} account(s) stored, refreshed {str(refreshed)[:16]}"]
    held: tuple[int, int] | None
    if held := held_following(con):
        lines.append(
            f"held back: a refresh that found {held[0]} account(s); `scraper.py following --accept` stores it"
        )
    return "\n".join(lines)


def rename_account(con: sqlite3.Connection, old: str, new: str) -> int:
    """Reconcile a followed account's history after it renamed itself: repoint every post from
    `old` to `new` and fold `old`'s accounts row (avatar, stable account_id if set) into `new`.
    A stored post seen under a new username only raises an alert (note_rename_candidate()), and
    `scraper.py rename` runs this once a person agrees; with RENAME_AUTO_APPLY a run does, for a rename
    the Following list bears out (confirmed_renames()). Note this does not
    fix up an existing `?user=old` FreshRSS subscription; re-subscribe under the new username."""
    if old == new:
        return 0
    moved: int = con.execute("UPDATE posts SET username=? WHERE username=?", (new, old)).rowcount
    query: str = "SELECT account_id, avatar_file FROM accounts WHERE username=?"
    old_row: sqlite3.Row | None = sqlrows.fetch_one(con.execute(query, (old,)))
    new_row: sqlite3.Row | None = sqlrows.fetch_one(con.execute(query, (new,)))
    old_avatar: str | None = sqlrows.cell_str(old_row, "avatar_file") if old_row else None
    account_id: str | None = (sqlrows.cell_str(new_row, "account_id") if new_row else None) or (
        sqlrows.cell_str(old_row, "account_id") if old_row else None
    )
    avatar_file: str | None = (sqlrows.cell_str(new_row, "avatar_file") if new_row else None) or old_avatar
    con.execute(
        "INSERT INTO accounts (username, account_id, avatar_file) VALUES (?,?,?)"
        " ON CONFLICT(username) DO UPDATE SET account_id=excluded.account_id,"
        " avatar_file=COALESCE(accounts.avatar_file, excluded.avatar_file)",
        (new, account_id, avatar_file),
    )
    con.execute("DELETE FROM accounts WHERE username=?", (old,))
    # Keep the followed-accounts allowlist (if in use) in step with a rename too — otherwise every
    # post from `new` would be filtered out as "not followed" until the next scheduled refresh.
    con.execute("UPDATE OR IGNORE following SET username=? WHERE username=?", (new, old))
    con.execute("DELETE FROM following WHERE username=?", (old,))
    con.execute("DELETE FROM rename_candidates WHERE old IN (?, ?) OR new IN (?, ?)", (old, new, old, new))
    con.commit()  # the avatar no row names any more goes in the next orphan sweep
    return moved


def note_rename_candidate(con: sqlite3.Connection, old: str, new: str, post_id: str) -> None:
    """Record that `post_id`, stored for `old`, was on screen as a post of `new`, unless that
    suspicion was dismissed."""
    if sqlrows.fetch_one(con.execute("SELECT 1 FROM rename_dismissals WHERE old=? AND new=?", (old, new))):
        return
    con.execute(
        "INSERT OR IGNORE INTO rename_candidates (old, new, post_id, seen_at) VALUES (?,?,?,?)",
        (old, new, post_id, datetime.now(UTC).isoformat()),
    )
    con.commit()


def rename_candidates(con: sqlite3.Connection) -> list[tuple[str, str, int]]:
    """(old, new, posts seen) for each suspected rename whose evidence still stands: the post is still
    stored, and still under the old username."""
    cur: sqlite3.Cursor = con.execute(
        "SELECT c.old, c.new, COUNT(*) FROM rename_candidates c"
        " JOIN posts p ON p.id = c.post_id AND p.username = c.old GROUP BY c.old, c.new ORDER BY c.old, c.new"
    )
    return [
        (sqlrows.must_str(r, 0), sqlrows.must_str(r, 1), sqlrows.cell_int(r, 2) or 0)
        for r in sqlrows.fetch_all(cur)
    ]


def dismiss_rename(con: sqlite3.Connection, old: str, new: str) -> int:
    """Drop the suspicion that `old` renamed itself to `new`, for good: its evidence is deleted and
    the pair is never suspected again. Returns how many posts' worth of evidence there was."""
    con.execute("INSERT OR IGNORE INTO rename_dismissals (old, new) VALUES (?, ?)", (old, new))
    dropped: int = con.execute("DELETE FROM rename_candidates WHERE old=? AND new=?", (old, new)).rowcount
    con.commit()
    return dropped


def confirmed_renames(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """The suspected renames (rename_candidates()) the Following list bears out: the new username is on
    it and the old one no longer is. A list refreshed before the rename still has the old name, so a
    stale one can only hold a rename back. Empty without a stored list. An old name suspected of
    becoming two accounts, or two old names of becoming one, is left for a person."""
    following: set[str] = following_set(con)
    pairs: list[tuple[str, str]] = [(old, new) for old, new, _ in rename_candidates(con)]
    olds: list[str] = [old for old, _ in pairs]
    news: list[str] = [new for _, new in pairs]
    return [
        (old, new)
        for old, new in pairs
        if new in following and old not in following and olds.count(old) == 1 and news.count(new) == 1
    ]


def _posted_at(posted_date: str | None, scraped_at: sqlrows.SqlValue) -> tuple[datetime | None, int | None]:
    """When a stored post was posted, read from its posted_date as of its scraped_at: (None, None) for a
    malformed or legacy scraped_at too, so one corrupt row can't abort a whole migration."""
    return parsing.posted_at_or_none(posted_date, parse_iso(scraped_at))


def _each_row(
    con: sqlite3.Connection,
    sql: str,
    skipped: str,
    fn: Callable[[sqlite3.Row], bool],
    rollback: bool = False,
) -> int:
    """Run a migration's `fn` on every row `sql` selects, and count the rows it returns True for. A row it
    raises on is logged ("WARN: <skipped> <the row's first column>: <error>") and skipped, its changes
    rolled back when `rollback`, so a single corrupt row can't block every later start."""
    done: int = 0
    r: sqlite3.Row
    for r in sqlrows.fetch_all(con.execute(sql)):
        try:
            done += fn(r)
        except Exception as e:
            if rollback:
                con.rollback()
            log(f"WARN: {skipped} {sqlrows.cell(r, 0)!r}:", repr(e))
    return done


def migrate_dedupe(con: sqlite3.Connection) -> None:
    """Migration 1: backfill posted_at for rows written before that column existed, then merge any
    rows parsing.same_post() considers duplicates — the bug that let a card get stored twice when its caption
    hadn't rendered on the first pass. Uses the same merge path as a live scrape."""
    log("running one-time dedupe migration")
    r: sqlite3.Row
    for r in sqlrows.fetch_all(
        con.execute("SELECT id, posted_date, scraped_at FROM posts WHERE posted_at IS NULL")
    ):
        posted_at: datetime | None = _posted_at(
            sqlrows.cell_str(r, "posted_date"), sqlrows.cell(r, "scraped_at")
        )[0]
        if posted_at:
            con.execute(
                "UPDATE posts SET posted_at=? WHERE id=?", (posted_at.isoformat(), sqlrows.cell(r, "id"))
            )
    con.commit()

    def merge(id_row: sqlite3.Row) -> bool:
        r: sqlite3.Row | None = sqlrows.fetch_one(
            con.execute("SELECT * FROM posts WHERE id=?", (sqlrows.cell(id_row, 0),))
        )
        if r is None:
            return False  # already merged away as another row's duplicate
        post: StoredPost = stored_post(r)
        posted_at: datetime | None
        precision: int | None
        posted_at, precision = _posted_at(post["posted_date"], sqlrows.cell(r, "scraped_at"))
        dup: sqlite3.Row | None = find_duplicate(
            con, post["username"], posted_at, precision, post["caption"], exclude_id=post["id"]
        )
        if not dup:
            return False
        row: StoredPost
        row, _ = merged_fields(dup, post, datetime.now(UTC))  # the crop it drops goes in the orphan sweep
        if row["id"] != post["id"]:
            con.execute("DELETE FROM posts WHERE id=?", (post["id"],))
        write_merged(con, sqlrows.must_str(dup, "id"), row)
        return True

    merged: int = _each_row(
        con, "SELECT id FROM posts ORDER BY scraped_at", "dedupe migration skipped row", merge
    )
    log(f"dedupe migration: merged {merged} duplicate row(s)")


def migrate_accounts(con: sqlite3.Connection) -> None:
    """Migration 2: give every username already in posts an accounts row, so avatar capture and
    rename_account() have something to attach to for accounts seen before that table existed."""
    log("running one-time accounts backfill")

    def add(r: sqlite3.Row) -> bool:
        con.execute("INSERT OR IGNORE INTO accounts (username) VALUES (?)", (sqlrows.cell(r, 0),))
        return True

    _each_row(con, "SELECT DISTINCT username FROM posts", "accounts backfill skipped", add)


def migrate_story_retention(con: sqlite3.Connection) -> None:
    """Migration 3: drop stories.expires_at now that stories share RETAIN_DAYS with posts."""
    if "expires_at" in sqlrows.column_names(con, "stories"):
        log("running one-time story-retention migration")
        con.execute("DROP INDEX IF EXISTS stories_expires_at")
        con.execute("ALTER TABLE stories DROP COLUMN expires_at")


def migrate_drop_media_post_index(con: sqlite3.Connection) -> None:
    """Migration 4: drop the media_post index, which duplicated the leftmost column of media's primary
    key (post_id, idx) and so only cost writes."""
    con.execute("DROP INDEX IF EXISTS media_post")


def migrate_rehash(con: sqlite3.Connection) -> None:
    """Recompute posts.hash after parsing.post_id()'s key changed (2026-09-16: the caption's first 40
    characters instead of 200, so a truncated and an expanded caption hash alike). The stored caption
    is what the card's caption or, failing that, its media description was, so the same rule
    (parsing.caption_key() / parsing.alt_key()) reproduces the key; without this every stored post
    would be captured once more and merged by the duplicate check instead of recognised outright."""
    log("running one-time rehash migration")
    rows: list[sqlite3.Row] = sqlrows.fetch_all(con.execute("SELECT id, username, caption FROM posts"))
    changed: int = 0
    r: sqlite3.Row
    for r in rows:
        rid: str | None = sqlrows.cell_str(r, "id")
        username: str | None = sqlrows.cell_str(r, "username")
        if rid is None or username is None:  # a corrupt legacy row must not block every later start
            log(f"WARN: rehash migration skipped a row without an id or username: {rid!r}")
            continue
        new_hash: str = _stored_caption_hash(username, sqlrows.cell_str(r, "caption"))
        cur: sqlite3.Cursor = con.execute(
            "UPDATE posts SET hash=? WHERE id=? AND hash IS NOT ?", (new_hash, rid, new_hash)
        )
        changed += cur.rowcount
    con.commit()
    log(f"rehash migration: updated {changed} of {len(rows)} row(s)")


def _stored_caption_hash(username: str, caption: str | None) -> str:
    """parsing.post_id() of a stored post, from its stored caption: what the card's caption or,
    failing that, its media description was."""
    text: str = caption or ""
    return parsing.keyed_id(
        username, parsing.alt_key(text) if parsing.is_weak_caption(text) else parsing.caption_key(text)
    )


def migrate_alt_hash(con: sqlite3.Connection) -> None:
    """Fill posts.alt_hash where it can be worked out: the stored caption is the expanded one, so a
    row whose hash isn't that caption's was last seen collapsed, and the expanded key is its other
    form. A row stored under the expanded key gets its collapsed one the next time it's on screen."""
    log("running one-time alt-hash migration")
    filled: int = 0
    r: sqlite3.Row
    for r in sqlrows.fetch_all(
        con.execute(
            "SELECT id, username, caption, hash FROM posts"
            " WHERE alt_hash IS NULL AND id IS NOT NULL AND username IS NOT NULL"
        )
    ):
        expanded: str = _stored_caption_hash(sqlrows.must_str(r, "username"), sqlrows.cell_str(r, "caption"))
        if sqlrows.cell_str(r, "hash") not in (None, expanded):
            con.execute("UPDATE posts SET alt_hash=? WHERE id=?", (expanded, sqlrows.cell(r, "id")))
            filled += 1
    con.commit()
    log(f"alt-hash migration: filled {filled} row(s)")


def migrate_merge_twins(con: sqlite3.Connection) -> None:
    """Merge a row stored with neither a date nor a permalink into the row that holds the same
    account's same caption: the second capture of a post whose caption had just been expanded, taken
    after its header scrolled off. The other row wins, as in a live merge; the twin's extra slides
    follow its cover, kept if that's adopted and discarded otherwise."""
    log("running one-time twin-merge migration")

    def merge(id_row: sqlite3.Row) -> bool:
        # Read now, not with the ids: an earlier merge may have changed this row.
        r: sqlite3.Row | None = sqlrows.fetch_one(
            con.execute("SELECT * FROM posts WHERE id=?", (sqlrows.cell(id_row, 0),))
        )
        twin: StoredPost | None = stored_post(r) if r else None
        dup: sqlite3.Row | None = (
            find_duplicate(con, twin["username"], None, None, twin["caption"], exclude_id=twin["id"])
            if twin
            else None
        )
        if not twin or not dup:
            return False
        keeper: str = sqlrows.must_str(dup, "id")
        row: StoredPost
        row, _ = merged_fields(dup, twin, datetime.now(UTC))
        if twin["media_file"] and row["media_file"] == twin["media_file"]:
            con.execute("UPDATE OR IGNORE media SET post_id=? WHERE post_id=?", (keeper, twin["id"]))
        con.execute("DELETE FROM media WHERE post_id=?", (twin["id"],))
        con.execute("DELETE FROM posts WHERE id=?", (twin["id"],))
        write_merged(con, keeper, row)
        con.commit()  # the crops no row names any more go in the next orphan sweep
        return True

    merged: int = _each_row(
        con,
        "SELECT id FROM posts WHERE url IS NULL AND posted_at IS NULL ORDER BY scraped_at",
        "twin-merge migration skipped row",
        merge,
        rollback=True,
    )
    log(f"twin-merge migration: merged {merged} twin row(s)")


def _fts_drop(row: str) -> str:
    """Trigger statements removing a post from the search index; `row` is OLD or NEW."""
    return f"""
        DELETE FROM posts_fts WHERE rowid = (SELECT fts_id FROM posts_fts_ids WHERE post_id = {row}.id);
        DELETE FROM posts_fts_ids WHERE post_id = {row}.id;"""


_FTS_ADD: str = """
        INSERT INTO posts_fts_ids (post_id) SELECT NEW.id WHERE NEW.id IS NOT NULL;
        INSERT INTO posts_fts (rowid, caption)
            SELECT fts_id, NEW.caption FROM posts_fts_ids WHERE post_id = NEW.id;"""


def migrate_search_index(con: sqlite3.Connection) -> None:
    """Add the caption search index, kept in step by triggers, and fill it from the stored posts.

    It's keyed through posts_fts_ids because posts has no INTEGER PRIMARY KEY: VACUUM and INSERT OR
    REPLACE both change its rowids, so an index on them would drift. For the same reason the insert
    trigger clears any entry for the id first: INSERT OR REPLACE (write_merged()) fires no delete trigger."""
    log("running one-time search index migration")
    con.execute(
        "CREATE TABLE IF NOT EXISTS posts_fts_ids (fts_id INTEGER PRIMARY KEY, post_id TEXT NOT NULL UNIQUE)"
    )
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(caption)")
    con.execute(
        f"CREATE TRIGGER IF NOT EXISTS posts_fts_insert AFTER INSERT ON posts BEGIN{_fts_drop('NEW')}{_FTS_ADD} END"
    )
    con.execute(
        "CREATE TRIGGER IF NOT EXISTS posts_fts_update AFTER UPDATE OF id, caption ON posts"
        f" BEGIN{_fts_drop('OLD')}{_FTS_ADD} END"
    )
    con.execute(
        f"CREATE TRIGGER IF NOT EXISTS posts_fts_delete AFTER DELETE ON posts BEGIN{_fts_drop('OLD')} END"
    )
    # All inside SQLite, so the size of the history costs no memory here; a retry starts over.
    con.execute("DELETE FROM posts_fts")
    con.execute("DELETE FROM posts_fts_ids")
    con.execute("INSERT INTO posts_fts_ids (post_id) SELECT id FROM posts WHERE id IS NOT NULL")
    con.execute(
        "INSERT INTO posts_fts (rowid, caption)"
        " SELECT fts_id, caption FROM posts_fts_ids JOIN posts ON id = post_id"
    )


def migrate_story_search(con: sqlite3.Connection) -> None:
    """Add the story text search index, kept in step by triggers. A story's id is its only key, so it is
    an UNINDEXED column here; the few stories RETAIN_DAYS keeps make deleting by it cheap."""
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS stories_fts USING fts5(text, story_id UNINDEXED)")
    add: str = "INSERT INTO stories_fts (text, story_id) SELECT NEW.text, NEW.id WHERE NEW.text <> '';"
    drop: str = "DELETE FROM stories_fts WHERE story_id = OLD.id;"
    con.execute(f"CREATE TRIGGER IF NOT EXISTS stories_fts_insert AFTER INSERT ON stories BEGIN {add} END")
    con.execute(
        f"CREATE TRIGGER IF NOT EXISTS stories_fts_update AFTER UPDATE OF id, text ON stories BEGIN {drop} {add} END"
    )
    con.execute(f"CREATE TRIGGER IF NOT EXISTS stories_fts_delete AFTER DELETE ON stories BEGIN {drop} END")
    con.execute("DELETE FROM stories_fts")
    con.execute("INSERT INTO stories_fts (text, story_id) SELECT text, id FROM stories WHERE text <> ''")


def migrate_updated_at(con: sqlite3.Connection) -> None:
    """Give rows from before posts.updated_at existed the time they were first seen."""
    con.execute("UPDATE posts SET updated_at = scraped_at WHERE updated_at IS NULL")


MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    migrate_dedupe,
    migrate_accounts,
    migrate_story_retention,
    migrate_drop_media_post_index,
    migrate_rehash,
    migrate_alt_hash,
    migrate_merge_twins,
    migrate_search_index,
    migrate_updated_at,
    migrate_story_search,
)


def _find_same_caption(
    con: sqlite3.Connection, username: str, caption: str | None, exclude_id: str | None
) -> sqlite3.Row | None:
    """A stored row of this account with the same caption, for a card that shows no date (the
    header-less top card), a permalinked row first. Only a caption longer than any collapsed one
    counts, and only among rows RETAIN_DAYS back: without a date, a short or recurring caption can't
    tell a repost from the post."""
    shown: str = parsing.flat_caption(caption)
    if parsing.is_weak_caption(caption) or len(shown) < parsing.CAPTION_KEY_CHARS:
        return None
    since: str = retention.retain_cutoff()
    want: str = shown[: parsing.CAPTION_MATCH_CHARS]
    # Only the id and caption of each candidate, a row at a time; the whole row for the match alone.
    cur: sqlite3.Cursor = con.execute(
        "SELECT id, caption FROM posts WHERE username=? AND scraped_at >= ? ORDER BY url IS NULL, scraped_at",
        (username, since),
    )
    r: sqlite3.Row | None
    while (r := sqlrows.fetch_one(cur)) is not None:
        rid: sqlrows.SqlValue = sqlrows.cell(r, "id")
        if exclude_id and rid == exclude_id:
            continue
        if parsing.flat_caption(sqlrows.cell_str(r, "caption"))[: parsing.CAPTION_MATCH_CHARS] == want:
            return sqlrows.fetch_one(con.execute("SELECT * FROM posts WHERE id=?", (rid,)))
    return None


def find_duplicate(
    con: sqlite3.Connection,
    username: str,
    posted_at: datetime | None,
    posted_at_prec: int | None,
    caption: str | None,
    exclude_id: str | None = None,
) -> sqlite3.Row | None:
    """Look up a stored row that parsing.same_post() considers the same post as this freshly-parsed
    card, within a coarse SQL time window (same_post itself applies the exact tolerance). A card
    with no date is matched on its caption alone (_find_same_caption())."""
    if posted_at is None:
        return _find_same_caption(con, username, caption, exclude_id)
    window: timedelta = timedelta(seconds=max(posted_at_prec or 0, 3600) * 2)
    candidate: parsing.PostIdentity = {
        "username": username,
        "caption": caption,
        "posted_at": posted_at,
        "posted_at_precision": posted_at_prec,
    }
    cur: sqlite3.Cursor = con.execute(
        "SELECT * FROM posts WHERE username=? AND posted_at BETWEEN ? AND ?",
        (username, (posted_at - window).isoformat(), (posted_at + window).isoformat()),
    )
    r: sqlite3.Row
    for r in sqlrows.fetch_all(cur):
        if exclude_id and sqlrows.cell(r, "id") == exclude_id:
            continue
        stored_at: str | None = sqlrows.cell_str(r, "posted_at")
        existing: parsing.PostIdentity = {
            "username": sqlrows.must_str(r, "username"),
            "caption": sqlrows.cell_str(r, "caption"),
            "posted_at": datetime.fromisoformat(stored_at) if stored_at else None,
        }
        if parsing.same_post(existing, candidate):
            return r
    return None


def merged_fields(existing: sqlite3.Row, new: StoredPost, now: datetime) -> tuple[StoredPost, str | None]:
    """The row that should replace `existing` (a stored posts row) once `new` turns out to be the
    same post: keep a permalink id/url over a hash id, a real caption over a weak placeholder, the
    first-seen scraped_at and ig_version, and whichever media crop already exists. Returns (row,
    media file to delete). `now` becomes updated_at, so the feed's ETag notices the merge."""
    weak: Callable[[str | None], bool] = parsing.is_weak_caption
    old: StoredPost = stored_post(existing)
    media: str | None
    media_to_drop: str | None
    media, media_to_drop = old["media_file"], None
    if new["media_file"] and old["media_file"] and new["media_file"] != old["media_file"]:
        media_to_drop = new["media_file"]  # the existing crop wins
    elif new["media_file"] and not old["media_file"]:
        media = new["media_file"]
    row: StoredPost = {
        "id": new["id"] if (new["url"] and not old["url"]) else old["id"],
        "username": old["username"],
        "kind": old["kind"] or new["kind"],
        "posted_date": old["posted_date"] or new["posted_date"],
        "caption": new["caption"]
        if not weak(new["caption"]) and weak(old["caption"] or "")
        else old["caption"],
        "media_file": media,
        "scraped_at": old["scraped_at"],
        "hash": new["hash"],
        "alt_hash": next(
            (h for h in (new["alt_hash"], old["hash"], old["alt_hash"]) if h and h != new["hash"]), None
        ),
        "url": old["url"] or new["url"],
        "place": old["place"] or new["place"],
        "posted_at": old["posted_at"] or new["posted_at"],
        "updated_at": now.isoformat(),
        "ig_version": old["ig_version"] or new["ig_version"],
    }
    return row, media_to_drop


def remember_hash(con: sqlite3.Connection, post_id: str, h: str) -> None:
    """Record `h` as the hash a stored post was just seen under, keeping the one it replaces as
    alt_hash: a post has a collapsed and an expanded caption form, and either may be on screen."""
    con.execute("UPDATE posts SET alt_hash=hash, hash=? WHERE id=? AND hash IS NOT ?", (h, post_id, h))
    con.commit()


def write_merged(con: sqlite3.Connection, old_id: str, row: StoredPost) -> None:
    """Apply a merged_fields() result: replace `old_id`'s row with `row` (whose id may differ)."""
    if row["id"] != old_id:
        con.execute("DELETE FROM posts WHERE id=?", (old_id,))
    insert_row(con, "posts", row, replace=True)


def insert_row(con: sqlite3.Connection, table: str, row: StoredPost | RunRow, replace: bool = False) -> None:
    """INSERT one {column: value} row. Table and column names come from code, never from input."""
    verb: str = "INSERT OR REPLACE" if replace else "INSERT"
    con.execute(
        f"{verb} INTO {table} ({', '.join(row)}) VALUES ({sqlrows.placeholders(len(row))})",
        tuple(row.values()),
    )
