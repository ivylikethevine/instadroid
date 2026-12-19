"""The runs table read for display and for the daily run budget, shared by the scraper and the feed
server, each of which keeps its own format."""

import sqlite3
from datetime import datetime, timedelta

from . import sqlrows
from .errors import short_error
from .timestamps import parse_iso, window_starts


def run_seconds(run: sqlite3.Row) -> int | None:
    """Whole seconds from a run's start to its finish, or None without both timestamps."""
    start: datetime | None = parse_iso(sqlrows.cell(run, "started_at"))
    end: datetime | None = parse_iso(sqlrows.cell(run, "finished_at"))
    return int((end - start).total_seconds()) if start and end else None


def run_result(run: sqlite3.Row) -> tuple[str, str]:
    """(severity, text): ("err", its error), else ("warn", "warn: " + its warning), else ("", "ok")."""
    error: str | None
    if error := sqlrows.cell_str(run, "error"):
        return "err", short_error(error)
    warning: str | None
    if warning := sqlrows.opt_str(run, "warning"):
        return "warn", f"warn: {short_error(warning)}"
    return "", "ok"


def day_starts(con: sqlite3.Connection, now: datetime) -> list[datetime]:
    """When each run in the day before `now` started, oldest first: MAX_RUNS_PER_DAY's window. None
    before the runs table exists."""
    rows: list[sqlite3.Row]
    try:
        rows = sqlrows.fetch_all(
            con.execute(
                "SELECT started_at FROM runs WHERE started_at >= ? ORDER BY id",
                ((now - timedelta(days=1)).isoformat(),),
            )
        )
    except sqlite3.OperationalError:
        return []
    return window_starts((sqlrows.cell(r, 0) for r in rows), now)
