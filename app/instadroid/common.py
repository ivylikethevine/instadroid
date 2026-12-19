"""Small pure helpers shared by every module: logging, timestamps, bounds, hashing, filenames, URLs.
SQLite row accessors live in shared/sqlrows.py, which the feed server uses too."""

import base64
import hashlib
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self
from urllib.parse import SplitResult, unquote, urlsplit, urlunsplit

from PIL import Image
from shared.sqlrows import SqlValue
from shared.timestamps import parse_iso


class _Resizable(Protocol):
    """Image.resize() as resized() calls it. Pillow annotates `size` as also accepting a numpy array, a
    type left unknown when numpy isn't installed, so the method is read through this instead."""

    def resize(
        self,
        size: tuple[int, int],
        resample: int | None = None,
        box: tuple[float, float, float, float] | None = None,
    ) -> Image.Image: ...


def resized(
    img: _Resizable,
    size: tuple[int, int],
    resample: int | None = None,
    box: tuple[float, float, float, float] | None = None,
) -> Image.Image:
    return img.resize(size, resample, box)


def log(*a: object) -> None:
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# The warnings for the current run's record (runs.warning): kept by warn() from wherever they arise (an
# update while opening the feed, a stop reason, a failed backup), taken at the end by take_warnings().
_warnings: list[str] = []


def warn(warning: str, logged: str | None = None) -> None:
    """Log a warning (as `logged` when the log says it differently, not at all when that is "") and keep
    it, once, for the current run's record."""
    if logged != "":
        log(logged if logged is not None else f"WARN: {warning}")
    if warning not in _warnings:
        _warnings.append(warning)


def take_warnings() -> list[str]:
    """The warnings kept since the last call, which clears them."""
    taken: list[str] = _warnings.copy()
    _warnings.clear()
    return taken


# A file name's UTC time: fixed width, so such names sort by time.
STAMP_FORMAT: str = "%Y%m%dT%H%M%SZ"


def utc_stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime(STAMP_FORMAT)


def files_in(directory: Path, pattern: str) -> list[Path]:
    """The files in `directory` matching `pattern`, sorted by name; none when it doesn't exist."""
    return sorted(directory.glob(pattern)) if directory.is_dir() else []


def write_then_rename(dest: Path, fill: Callable[[Path], object]) -> None:
    """Have `fill` write `dest` under a `.part` name beside it, then rename it into place, so an
    interruption never leaves half a file under the real name."""
    partial: Path = dest.with_name(dest.name + ".part")
    fill(partial)
    partial.replace(dest)


def data_lines(path: Path) -> list[str]:
    """The lines of a data file shipped with the code, less blank ones and `#` comments."""
    return [line for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")]


def older_than(value: SqlValue, days: float) -> bool:
    """True if the stored timestamp is missing, malformed, or more than `days` old."""
    parsed: datetime | None = parse_iso(value)
    return parsed is None or datetime.now(UTC) - parsed > timedelta(days=days)


_BOUNDS: re.Pattern[str] = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_bounds(bounds: str | None) -> tuple[int, int, int, int] | None:
    """(x1, y1, x2, y2) from a uiautomator bounds string "[x1,y1][x2,y2]", or None."""
    m: re.Match[str] | None = _BOUNDS.match(bounds or "")
    if not m:
        return None
    x1: int
    y1: int
    x2: int
    y2: int
    x1, y1, x2, y2 = map(int, m.groups())
    return x1, y1, x2, y2


def bounds_center(bounds: str | None) -> tuple[int, int] | None:
    b: tuple[int, int, int, int] | None
    if not (b := parse_bounds(bounds)):
        return None
    return (b[0] + b[2]) // 2, (b[1] + b[3]) // 2


def bounds_bottom_right(bounds: str | None, inset: int = 10) -> tuple[int, int] | None:
    """Point near a node's bottom-right corner: where a truncated, left-aligned caption's
    trailing "... more" span sits, on its last (and typically fullest) line."""
    b: tuple[int, int, int, int] | None
    if not (b := parse_bounds(bounds)):
        return None
    return max(b[0], b[2] - inset), max(b[1], b[3] - inset)


def digest(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()[:16]


_SAFE_USERNAME: re.Pattern[str] = re.compile(r"^[A-Za-z0-9._]+$")


def safe_filename(username: str) -> str | None:
    """Reject anything that isn't a plausible Instagram handle before it's used as a filename —
    username is parsed from screen content, not trusted input."""
    if not username or username in (".", "..") or not _SAFE_USERNAME.match(username):
        return None
    return username


class UrlResponse(Protocol):
    """The part of urlopen()'s response (an http.client.HTTPResponse for http/https) this project uses."""

    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None: ...
    def read(self) -> bytes: ...


class UrlOpener(Protocol):
    def __call__(self, url: str | urllib.request.Request, *, timeout: float) -> UrlResponse: ...


def urlopen() -> UrlOpener:
    """urllib.request.urlopen, typed by what it returns (typeshed declares its response as Any). Looked up
    on every call, so a test's monkeypatch of urllib.request.urlopen still applies."""
    return urllib.request.urlopen


def redact_url(url: str) -> str:
    """scheme://host/path only: no credentials in the netloc, no query string. Webhook and refresh URLs
    carry tokens that must never land in the shared container log."""
    parts: SplitResult = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"


def web_request(url: str, method: str = "GET") -> urllib.request.Request:
    """A request for `url`, with any user:password in it moved into a basic-auth header: urllib sends a
    URL's credentials as part of the host otherwise, and a reader's API (Miniflux's) takes them this way."""
    parts: SplitResult = urlsplit(url)
    if parts.username is None:
        return urllib.request.Request(url, method=method)
    credentials: bytes = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
    return urllib.request.Request(
        urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2])),
        method=method,
        headers={"Authorization": f"Basic {base64.b64encode(credentials).decode()}"},
    )


def send_best_effort(what: str, request: str | urllib.request.Request, timeout: float) -> str | None:
    """Send one request whose failure mustn't fail the caller (an alert, a reader's refresh webhook):
    returns a short error, logged as a WARN with the URL redacted, instead of raising. None once sent."""
    url: str = request if isinstance(request, str) else request.full_url
    resp: UrlResponse
    try:
        with urlopen()(request, timeout=timeout) as resp:
            resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        error: str = f"{what} to {redact_url(url)} failed: {e!r}"
        log("WARN:", error)
        return error
    return None
