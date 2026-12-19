"""Deleting old posts, stories and orphaned media, and the optional size cap."""

import os
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from shared import sqlrows
from shared.disk import tree_size

from . import config
from .common import log

_MIB: int = 1024 * 1024
# The folders of MEDIA_DIR that hold media a table names, by its path relative to MEDIA_DIR: post covers
# and slides at the top, avatars/ (accounts.avatar_file) and stories/ (stories.media_file).
_MEDIA_SUBDIRS: tuple[str, ...] = ("avatars", "stories")
# Every media file a row names, relative to MEDIA_DIR.
_REFERENCED: str = (
    "SELECT media_file FROM posts WHERE media_file IS NOT NULL UNION SELECT file FROM media"
    " UNION SELECT media_file FROM stories WHERE media_file IS NOT NULL"
    " UNION SELECT avatar_file FROM accounts WHERE avatar_file IS NOT NULL"
)


def retain_cutoff() -> str:
    """The ISO time RETAIN_DAYS back, or "" when RETAIN_DAYS is 0 and nothing expires."""
    if config.RETAIN_DAYS <= 0:
        return ""
    return (datetime.now(UTC) - timedelta(days=config.RETAIN_DAYS)).isoformat()


def media_files(con: sqlite3.Connection, post_ids: Sequence[str]) -> dict[str, list[str]]:
    """{post id: its media files, the cover first, then its slides in order} for the given posts (one
    without any isn't a key). The cover is read straight off the posts row, since a row can predate
    carousel capture (or be inserted directly, as tests do) with no media rows."""
    ids: str = sqlrows.placeholders(len(post_ids))
    out: dict[str, list[str]] = {}
    r: sqlite3.Row
    for r in sqlrows.fetch_all(
        con.execute(
            f"SELECT id, media_file, 0 FROM posts WHERE media_file IS NOT NULL AND id IN ({ids})"
            f" UNION ALL SELECT post_id, file, idx FROM media WHERE post_id IN ({ids}) ORDER BY 1, 3",
            (*post_ids, *post_ids),
        )
    ):
        out.setdefault(sqlrows.must_str(r, 0), []).append(sqlrows.must_str(r, 1))
    return out


def discard_media(*files: str | None) -> None:
    """Unlink media files (relative to MEDIA_DIR), skipping None/empty names and missing files."""
    fn: str | None
    for fn in files:
        if fn:
            (config.MEDIA_DIR / fn).unlink(missing_ok=True)


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _media_and_db_size_mb(con: sqlite3.Connection, media_bytes: int | None = None) -> float:
    """Live disk footprint: the media tree (`media_bytes` when the caller has just measured it) plus the
    database's *live* size. A raw file-size stat on DB_PATH would overcount once rows have been
    deleted — SQLite returns freed pages to an internal freelist rather than shrinking the file — which
    would make the size cap below keep deleting posts chasing a floor the file can never reach."""
    live: int = (
        sqlrows.scalar_int(
            con.execute(
                "SELECT (page_count - freelist_count) * page_size"
                " FROM pragma_page_count, pragma_freelist_count, pragma_page_size"
            )
        )
        or 0
    )
    return (live + (media_bytes if media_bytes is not None else tree_size(config.MEDIA_DIR)[0])) / _MIB


def _enforce_size_cap(con: sqlite3.Connection, media_bytes: int | None = None) -> None:
    """Delete the oldest posts until total size is back under MEDIA_MAX_MB or there's nothing left to
    delete. 0 disables. Runs after age-based pruning and the orphan sweep, so it only ever has to make
    up the difference. The size is measured once, then each chosen post's files come off it; the few
    database pages its row frees aren't counted, which can at most cost one extra post."""
    if config.MEDIA_MAX_MB <= 0:
        return
    size_mb: float = _media_and_db_size_mb(con, media_bytes)
    if size_mb <= config.MEDIA_MAX_MB:
        return
    removed: list[str] = []
    files: set[str] = set()
    # Each post's rows in turn, oldest first: the cover on every one, a slide on each of its own.
    cur: sqlite3.Cursor = con.execute(
        "SELECT p.id, p.media_file, m.file FROM posts p LEFT JOIN media m ON m.post_id = p.id"
        " ORDER BY COALESCE(p.posted_at, p.scraped_at), p.id"
    )
    current: str | None = None
    row: sqlite3.Row | None = sqlrows.fetch_one(cur)
    while row is not None:
        post_id: str = sqlrows.must_str(row, 0)
        if post_id != current:
            if size_mb <= config.MEDIA_MAX_MB:
                break
            current = post_id
            removed.append(post_id)
        found: set[str] = {f for f in (sqlrows.cell_str(row, 1), sqlrows.cell_str(row, 2)) if f}
        new: set[str] = found - files  # a file two posts share only frees space once
        size_mb -= sum(_file_size(config.MEDIA_DIR / f) for f in new) / _MIB
        files |= new
        row = sqlrows.fetch_one(cur)
    cur.close()
    if row is None and size_mb > config.MEDIA_MAX_MB:
        log(f"retention: still over MEDIA_MAX_MB={config.MEDIA_MAX_MB} with no posts left to remove")
    con.executemany("DELETE FROM posts WHERE id=?", [(pid,) for pid in removed])
    con.executemany("DELETE FROM media WHERE post_id=?", [(pid,) for pid in removed])
    con.commit()
    discard_media(*files)
    if removed:
        log(f"retention: removed {len(removed)} additional post(s) to stay under {config.MEDIA_MAX_MB}MB")


def prune_expired_stories(con: sqlite3.Connection) -> None:
    """Stories share RETAIN_DAYS with posts (0 disables deletion) rather than expiring on their own
    schedule — once captured, a story is kept exactly as long as everything else."""
    cutoff: str = retain_cutoff()
    if not cutoff:
        return
    gone: list[sqlite3.Row] = sqlrows.fetch_all(
        con.execute("SELECT media_file FROM stories WHERE scraped_at < ?", (cutoff,))
    )
    cur: sqlite3.Cursor = con.execute("DELETE FROM stories WHERE scraped_at < ?", (cutoff,))
    con.commit()
    discard_media(*(sqlrows.cell_str(r, 0) for r in gone))
    if cur.rowcount:
        log(f"retention: removed {cur.rowcount} expired stor{'y' if cur.rowcount == 1 else 'ies'}")


def prune_old_posts(con: sqlite3.Connection) -> None:
    """Delete posts older than RETAIN_DAYS (0 disables), any media file no row references any
    more, and (if MEDIA_MAX_MB is set) additional oldest posts until total size is back under the
    cap — in that order, so disk use stays flat instead of growing forever."""
    cutoff: str = retain_cutoff()
    if cutoff:
        expired: str = "FROM posts WHERE COALESCE(posted_at, scraped_at) < ?"
        files: list[sqlite3.Row] = sqlrows.fetch_all(
            con.execute(
                f"SELECT media_file {expired} AND media_file IS NOT NULL"
                f" UNION SELECT file FROM media WHERE post_id IN (SELECT id {expired})",
                (cutoff, cutoff),
            )
        )
        con.execute(f"DELETE FROM media WHERE post_id IN (SELECT id {expired})", (cutoff,))
        removed: int = con.execute(f"DELETE {expired}", (cutoff,)).rowcount
        con.commit()
        discard_media(*(sqlrows.cell_str(r, 0) for r in files))
        if removed:
            log(f"retention: removed {removed} post(s) older than {config.RETAIN_DAYS}d")
    _enforce_size_cap(con, _sweep_orphans(con))


def _sweep_orphans(con: sqlite3.Connection) -> int | None:
    """Unlink every media file no row references any more, and return how many bytes the media tree
    holds after (None without a media directory). The media folders are where the scraper writes:
    whatever a deleted or merged row, a discarded capture or a crash left behind in them goes here.
    Only media files (MEDIA_EXTS), in MEDIA_DIR and the _MEDIA_SUBDIRS, are ever unlinked, so pointing
    MEDIA_DIR at the wrong directory can't delete unrelated files. One pass over the tree: each file is
    stat'd once, for the size the cap then starts from."""
    if not config.MEDIA_DIR.is_dir():
        return None
    kept: set[str] = {sqlrows.must_str(r, 0) for r in sqlrows.fetch_all(con.execute(_REFERENCED))}
    total: int = 0
    orphans: list[Path] = []

    def look(entry: os.DirEntry[str], name: str) -> None:
        nonlocal total
        if Path(name).suffix in config.MEDIA_EXTS and name not in kept:
            orphans.append(Path(entry.path))
        else:
            total += _file_size(Path(entry.path))

    entry: os.DirEntry[str]
    for entry in os.scandir(config.MEDIA_DIR):
        if entry.is_dir(follow_symlinks=False):
            if entry.name not in _MEDIA_SUBDIRS:
                total += tree_size(Path(entry.path))[0]
                continue
            inner: os.DirEntry[str]
            for inner in os.scandir(entry.path):
                if inner.is_file(follow_symlinks=False):
                    look(inner, f"{entry.name}/{inner.name}")
                elif inner.is_dir(follow_symlinks=False):
                    total += tree_size(Path(inner.path))[0]
        elif entry.is_file(follow_symlinks=False):
            look(entry, entry.name)
    f: Path
    for f in orphans:
        f.unlink(missing_ok=True)
    if orphans:
        log(f"retention: removed {len(orphans)} orphaned media file(s)")
    return total
