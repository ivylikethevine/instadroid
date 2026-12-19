"""Is the scraper healthy: /health for the compose healthcheck, /status for a person."""

import shutil
import sqlite3
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from shared import control as files
from shared.disk import tree_size
from shared.errors import short_error
from shared.pagestyle import PAGE_STYLE, page, table
from shared.runs import day_starts, run_result, run_seconds
from shared.sqlrows import cell_int, has_column, opt_int, opt_str
from shared.timestamps import next_allowed, parse_iso

from . import control, queries, render, settings
from .browse import accounts_table
from .queries import string, text

router: APIRouter = APIRouter()

# The status page reloads itself every minute, and measuring the media folder stats every stored file:
# a measurement is reused for this long.
MEDIA_SIZE_TTL_SECONDS: float = 300
_media_size_cache: tuple[Path, float, tuple[int, int]] | None = None


class Health(BaseModel):
    ok: bool
    posts: int
    reason: str | None = None


def scraper_health(con: sqlite3.Connection, now: datetime | None = None) -> tuple[str, str]:
    """("", "") when healthy, else (short label, reason). OVERDUE: no run has finished within
    POLL_MAX_HOURS + 30min of the last one, i.e. the loop itself looks stuck (a run still in
    progress fits comfortably inside that slack). FAILING: no *successful* run for two full poll
    cycles plus an hour, e.g. a login challenge nobody has answered yet. No runs at all is healthy —
    the scraper may simply be on its first one."""
    last_finished: str | None
    last_ok: str | None
    first_started: str | None
    last_finished, last_ok, first_started = queries.run_times(con)
    now = now or datetime.now(UTC)
    finished: datetime | None = parse_iso(last_finished)
    hours: float
    if finished and now - finished > timedelta(hours=settings.POLL_MAX_HOURS + 0.5):
        hours = (now - finished).total_seconds() / 3600
        return "OVERDUE", f"no scrape run has finished in {hours:.1f}h"
    reference: datetime | None = parse_iso(last_ok) or parse_iso(first_started)
    if reference and now - reference > timedelta(hours=2 * settings.POLL_MAX_HOURS + 1):
        hours = (now - reference).total_seconds() / 3600
        return "FAILING", f"no successful scrape run in {hours:.1f}h"
    return "", ""


@router.get(
    "/health",
    response_model=Health,
    response_model_exclude_none=True,
    responses={503: {"model": Health, "description": "Scraping looks stuck or keeps failing."}},
    summary="Scraper health",
)
def health() -> Health | JSONResponse:
    """`ok` unless no run has finished for too long or none has succeeded for too long (then 503,
    with a `reason`). Never needs the feed token."""
    con: sqlite3.Connection
    label: str
    reason: str
    with queries.connection() as con:
        count: int = queries.post_count(con)
        label, reason = scraper_health(con)
    if label:
        # 503 so the compose healthcheck (which only checks for a 2xx) marks the container unhealthy.
        return JSONResponse({"ok": False, "posts": count, "reason": reason}, status_code=503)
    return Health(ok=True, posts=count)


# --- the status page's cells ------------------------------------------------------------------------


def _duration(run: sqlite3.Row) -> str:
    seconds: int | None = run_seconds(run)
    if seconds is None:
        return "—"
    m: int
    s: int
    m, s = divmod(seconds, 60)
    return f"{m}m {s}s" if m else f"{s}s"


def _link_failures(run: sqlite3.Row) -> str:
    """ "sheet/clipboard" failure counts for a run, or "—" for a row from before these columns."""
    if not has_column(run, "link_sheet_failures"):
        return "—"
    return f"{_run_count(run, 'link_sheet_failures')} sheet / {_run_count(run, 'link_clipboard_failures')} clipboard"


def _run_count(run: sqlite3.Row, col: str) -> str:
    """An integer runs column as text, or "—" for a row from before that column existed."""
    return str(cell_int(run, col) or 0) if has_column(run, col) else "—"


def _run_memory(run: sqlite3.Row) -> str:
    """redroid's peak memory during a run ("1843 MiB"), plus its OOM kills when there were any, or
    "—" when it wasn't measured (the cgroup wasn't readable, or a row from before these columns)."""
    peak: int | None
    ooms: int | None
    peak, ooms = opt_int(run, "mem_peak_mb"), opt_int(run, "oom_kills")
    if peak is None:
        return "—"
    return f"{peak} MiB" + (f", {ooms} OOM kill(s)" if ooms else "")


def _in(delta: timedelta) -> str:
    """ "2h 05m" or "12m" for a wait."""
    h: int
    m: int
    h, m = divmod(max(int(delta.total_seconds()) // 60, 0), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def _next_run(state: control.ControlState, now: datetime) -> str:
    if state.locked:
        return "held while locked"
    at: datetime | None = files.next_run(settings.CONTROL_DIR)
    if at is None:
        return "not scheduled yet"
    if at <= now:
        return "starting now, or in progress"
    return f"{render.local(at)} (in {_in(at - now)})"


def _budget(started: list[datetime]) -> str:
    """The runs MAX_RUNS_PER_DAY still allows in the 24h window (day_starts), and when the next is
    allowed at 0."""
    limit: int = settings.MAX_RUNS_PER_DAY
    if limit <= 0:
        return "no daily run limit (MAX_RUNS_PER_DAY=0)"
    left: int = max(limit - len(started), 0)
    line: str = f"{left} of {limit} left in the last 24h"
    if not left:
        line += f"; the next is allowed at {render.local(next_allowed(started, limit))}"
    return line


def _allowlist(stored: int, refreshed: str | None, held: int) -> str:
    if not stored:
        return "not in use (FOLLOWING_REFRESH_DAYS)"
    when: datetime | None = parse_iso(refreshed)
    line: str = f"{stored} account(s)" + (f", refreshed {render.local(when)}" if when else "")
    if held:
        line += f"; a refresh that found {held} is held back (`scraper.py following --accept`)"
    return line


def _mib(size: float) -> str:
    return f"{size / 2**30:.1f} GiB" if size >= 2**30 else f"{size / 2**20:.0f} MiB"


def _media_size() -> tuple[int, int]:
    """tree_size of MEDIA_DIR, measured again once MEDIA_SIZE_TTL_SECONDS have passed."""
    global _media_size_cache
    now: float = time.monotonic()
    cache: tuple[Path, float, tuple[int, int]] | None = _media_size_cache
    if cache is None or cache[0] != settings.MEDIA_DIR or now - cache[1] > MEDIA_SIZE_TTL_SECONDS:
        cache = _media_size_cache = (settings.MEDIA_DIR, now, tree_size(settings.MEDIA_DIR))
    return cache[2]


def _disk() -> str:
    """Media and database sizes, and the free space where the database lives."""
    media: int
    files_n: int
    media, files_n = _media_size()
    db: Path = Path(settings.DB_PATH)
    database: int = 0
    suffix: str
    for suffix in ("", "-wal", "-shm"):
        with suppress(OSError):
            database += Path(f"{db}{suffix}").stat().st_size
    line: str = f"media {_mib(media)} ({files_n} file(s)), database {_mib(database)}"
    with suppress(OSError):
        line += f", {_mib(shutil.disk_usage(db.parent).free)} free"
    return line


def _device_line(device: sqlite3.Row | None) -> str:
    """What the device was on the last run that read it, escaped."""
    if not device:
        return "no successful run yet"
    line: str = f"Android {escape(text(device, 'android_release') or '?')}"
    sdk: str | None
    product: str | None
    ig: str | None
    profile: str | None
    image: str | None
    if sdk := text(device, "android_sdk"):
        line += f" (API {escape(sdk)})"
    if product := text(device, "device_product"):
        line += f" — {escape(product)}"
    if ig := opt_str(device, "ig_version"):
        line += f" · Instagram {escape(ig)}"
    if profile := opt_str(device, "selector_profile"):
        line += f" (profile {escape(profile)})"
    if image := opt_str(device, "redroid_image"):
        line += f" · {escape(image)}"
    return line


def _latest_html(
    latest: sqlite3.Row | None,
    alerts: list[sqlite3.Row],
    health_label: str,
    health_reason: str,
    state: control.ControlState,
) -> str:
    """The "Last scrape" section: the latest run's verdict, open alerts, holds, and the control buttons."""
    html: str
    if not latest:
        html = "<p>No scrape runs recorded yet.</p>"
    else:
        status_word: str
        status_class: str
        severity: str
        detail: str
        severity, detail = run_result(latest)
        new_posts: int | None = cell_int(latest, "new_posts")
        if severity == "err" or health_label:
            status_word, status_class = ("ERROR" if severity == "err" else health_label), "bad"
        elif severity == "warn":
            status_word, status_class = "WARN", "warn"
        else:
            status_word, status_class = "OK", "good"
        html = f"""
        <p><span class="badge {status_class}">{status_word}</span>
           finished {escape(string(latest, "finished_at"))} ({_duration(latest)}),
           {new_posts if new_posts is not None else 0} new post(s)</p>
        {f'<p class="err">{escape(detail)}</p>' if severity == "err" else ""}
        {f'<p class="err">{escape(health_reason)}</p>' if health_reason else ""}
        {f'<p class="warn">{escape(detail)}</p>' if severity == "warn" else ""}
        """
    html += "".join(
        f'<p class="err">Alert since {escape(string(a, "raised_at")[:16])}: {escape(string(a, "message"))}</p>'
        for a in alerts
    )
    if state.hold is not None:
        html += f'<p class="err">Held until unlocked, Instagram needs a person: {escape(short_error(state.hold))}</p>'
    elif state.locked:
        html += '<p class="warn">Manual lock in place: scheduled runs are held.</p>'
    if state.scrape_now:
        html += "<p>A scrape-now request is waiting for the poll loop.</p>"
    # The same three actions as `scraper.py lock`/`unlock`/`scrape-now`, through the /control routes
    # (feedserver/control.py). A same-origin fetch sends the browser's basic-auth credentials, and the
    # token from a ?token= page URL is forwarded too, so the buttons work however /status was reached.
    html += (
        "<p>"
        + (
            "<button onclick=\"control('DELETE', '/control/lock')\">Unlock</button> "
            if state.locked
            else "<button onclick=\"control('POST', '/control/lock')\">Lock</button> "
        )
        + "<button onclick=\"control('POST', '/control/scrape-now')\">Scrape now</button>"
        "</p>"
    )
    return html


def _run_row(run: sqlite3.Row) -> str:
    new_posts: int | None = cell_int(run, "new_posts")
    css: str
    cell_text: str
    css, cell_text = run_result(run)  # its severity is the cell's css class
    return (
        f"<tr><td>{escape(string(run, 'started_at'))}</td><td>{_duration(run)}</td>"
        f"<td>{new_posts if new_posts is not None else '—'}</td>"
        f"<td>{escape(_run_count(run, 'new_stories'))}</td>"
        f"<td>{escape(_run_count(run, 'filtered_posts'))}</td>"
        f"<td>{escape(_link_failures(run))}</td>"
        f"<td>{escape(opt_str(run, 'ig_version') or '—')}</td>"
        f"<td>{escape(_run_memory(run))}</td>"
        f'<td class="{css}">{escape(cell_text)}</td></tr>'
    )


def _runs_table(runs: list[sqlite3.Row]) -> str:
    headers: list[str] = [
        *("Started", "Duration", "New", "New stories", "Filtered"),
        *("Link fails", "Instagram", "Peak mem", "Result"),
    ]
    return table(headers, "".join(_run_row(r) for r in runs))


_STYLE: str = (
    PAGE_STYLE
    + """h2 { margin-top: 2rem; }
.badge { display: inline-block; padding: 0.1rem 0.5rem; border-radius: 0.3rem; font-weight: 600; }
.badge.good { background: #d7f5da; color: #146c2e; }
.badge.bad { background: #f8d7da; color: #842029; }
.badge.warn { background: #fff3cd; color: #664d03; }
.err { color: #842029; }
.warn { color: #664d03; }
"""
)

# A reload every minute, and the control buttons' fetch.
_STATUS_HEAD: str = """<meta http-equiv="refresh" content="60">
<script>
async function control(method, path) {
  const r = await fetch(path + location.search, { method, credentials: "same-origin" });
  if (r.ok) { location.reload(); return; }
  const body = await r.text();
  let detail = body;
  try { detail = JSON.parse(body).detail || body; } catch (e) {}
  alert(r.status + ": " + (detail || r.statusText));
}
</script>"""


def _status_html(
    device_line: str, latest_html: str, schedule_html: str, runs_table: str, totals_html: str
) -> str:
    """The page around its already-rendered sections."""
    body: str = f"""<p>{device_line}</p>
<h2>Last scrape</h2>
{latest_html}
<h2>Schedule and storage</h2>
{schedule_html}
<h2>Recent runs</h2>
{runs_table}
<h2>Totals</h2>
{totals_html}"""
    nav: str = '<a href="/browse">All accounts</a> · <a href="/subscribe">Subscribe a reader</a>'
    return page("Instadroid status", _STYLE, body, nav=nav, head=_STATUS_HEAD)


@router.get("/status", response_class=HTMLResponse, summary="Status page")
def status_page() -> HTMLResponse:
    """A plain-HTML page of recent runs, the device, and per-account totals."""
    con: sqlite3.Connection
    health_label: str
    health_reason: str
    now: datetime = datetime.now(UTC)
    with queries.connection() as con:
        users: list[sqlite3.Row] = queries.user_counts(con)
        stories_count: int = queries.story_count(con)
        runs: list[sqlite3.Row] = queries.recent_runs(con)
        device: sqlite3.Row | None = queries.latest_device(con)
        alerts: list[sqlite3.Row] = queries.open_alerts(con)
        health_label, health_reason = scraper_health(con, now)  # same verdict /health gives the healthcheck
        starts: list[datetime] = day_starts(con, now)
        following: tuple[int, str | None, int] = queries.following_state(con)
    total: int = sum(cell_int(u, "n") or 0 for u in users)
    state: control.ControlState = control.current_state()
    latest_html: str = _latest_html(runs[0] if runs else None, alerts, health_label, health_reason, state)
    schedule_html: str = (
        f"<p>Next run: {escape(_next_run(state, now))}<br>"
        f"Runs: {escape(_budget(starts))}<br>"
        f"Allowlist: {escape(_allowlist(*following))}<br>"
        f"Disk: {escape(_disk())}</p>"
    )
    totals_html: str = (
        f"<p>{total} post(s) stored across {len(users)} account(s), "
        f"{stories_count} stor{'y' if stories_count == 1 else 'ies'} stored</p>\n"
        + accounts_table(users, link=False)
    )
    return HTMLResponse(
        _status_html(_device_line(device), latest_html, schedule_html, _runs_table(runs), totals_html)
    )
