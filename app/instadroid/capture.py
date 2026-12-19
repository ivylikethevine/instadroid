"""Capturing a post card: expanded caption, permalink via the share sheet, media crops,
carousel slides, avatars."""

import re
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path

from lxml import etree
from PIL import Image

from . import common, config, device, diagnostics, navigation, parsing, uidevice
from .common import log
from .versioning import SELECTORS, versioned


@versioned
def expand_caption(d: uidevice.Device, p: parsing.Post) -> str:
    """Tap a truncated caption's "... more" to expand it in place, and return the full text.
    "more" is a clickable span at the end of the caption's last line, not a separate touch
    target of its own, so the tap aims at the widget's bottom-right corner rather than its
    center. Never raises and never drops the card: any tap/dump/match failure just falls back
    to the already-truncated caption, and a tap that lands on a different screen is recovered
    with navigation.back_to_feed() before returning."""
    if not p["caption_truncated"] or not p["caption_bounds"]:
        return p["caption"]
    prefix: str = p["caption"].rstrip("…").strip()
    if not prefix:  # nothing distinctive to match the re-read node against; not worth the risk
        return p["caption"]
    point: tuple[int, int] | None = common.bounds_bottom_right(p["caption_bounds"])
    if not point:
        return p["caption"]
    for _ in range(config.CAPTION_EXPAND_TRIES):
        try:
            d.click(*point)
            device.human_pause(0.4, 0.9)
            xml: str = d.dump_hierarchy()
        except Exception as e:
            log(f"WARN: caption expand tap failed for {p['username']}:", repr(e))
            break
        n: etree._Element
        for n in parsing.nodes(xml):
            if n.get("class") != SELECTORS["caption_class"]:
                continue
            cleaned: str = parsing.clean_caption(n.get("text") or "", p["username"])
            if cleaned.startswith(prefix) and cleaned != p["caption"]:
                return cleaned
    if not navigation.on_feed(d):
        log(f"WARN: caption expand left the feed for {p['username']}; recovering")
        navigation.back_to_feed(d)
    return p["caption"]


_last_code: str = ""  # the shortcode of the last permalink handed out, to spot a clipboard that didn't change
# Whether the clipboard is emptied before a Copy link tap. Off for the rest of a run once a tap after
# an emptied clipboard left it empty.
_clearing: bool = True
_certain: bool = False  # the last link fetch_permalink() returned came off an emptied clipboard
_left_on_feed: bool | None = None  # see left_on_feed()


def reset_last_url(d: uidevice.Device) -> None:
    """Start a run treating whatever is on the clipboard now as stale."""
    global _last_code, _clearing
    _clearing = True
    current: str
    try:
        current = d.clipboard or ""
    except Exception:
        current = ""
    _last_code = _code_of(current)


def link_was_certain() -> bool:
    """Whether the link fetch_permalink() last returned can only be the card's: the clipboard was
    empty before the tap. One taken for differing from the last link handed out could still be an
    earlier copy landing late."""
    return _certain


def left_on_feed() -> bool | None:
    """Whether a feed was showing when the last fetch_permalink() backed out of its share sheet (what
    navigation.back_to_feed() saw), or None if it returned before opening one and never looked."""
    return _left_on_feed


def _leave_sheet(d: uidevice.Device) -> None:
    global _left_on_feed
    # close_sheets() True has just seen no sheet and Instagram in front: a feed showing is then all that
    # back_to_feed() would check.
    closed: bool = navigation.close_sheets(d)
    _left_on_feed = (closed and navigation.on_feed(d)) or navigation.back_to_feed(d)


def _card_on_screen(d: uidevice.Device, key: str, xml: str | None = None) -> parsing.Post | None:
    """The card with this post id in `xml`, else in a new dump, or None."""
    shown: str = xml if xml is not None else d.dump_hierarchy()
    return next((p for p in parsing.parse_hierarchy(shown) if parsing.post_id(p) == key), None)


def _clear_clipboard(d: uidevice.Device) -> bool:
    """Empty the clipboard, so that a link on it after a Copy link tap is that tap's, even when it's
    the link that was there before. False when it can't be emptied or emptying is off for this run:
    the caller then has only the last link handed out to compare with."""
    if not _clearing:
        return False
    try:
        d.set_clipboard("")
        return not (d.clipboard or "")
    except Exception as e:
        log("WARN: could not empty the clipboard:", repr(e))
        return False


def _code_of(text: str) -> str:
    """The shortcode in a clipboard string, or "": what two reads of the same link have in common
    whether one came back with tracking parameters and a trailing slash and the other trimmed."""
    m: re.Match[str] | None = SELECTORS["permalink"].match(text)
    return m.group("code") if m else ""


@versioned
def fetch_permalink(d: uidevice.Device, post_hash: str) -> tuple[str | None, str | None]:
    """Open the share sheet for the post with this hash, pick 'Copy link', read the clipboard.

    Re-dumps the hierarchy right before tapping and clicks the share *element* (not stale
    coordinates) because the feed can shift a few hundred px between a dump and a tap.
    Returns (url, None) on success, or (None, reason) where reason is "sheet" (the share sheet
    never opened, or the card/button vanished before it could) or "clipboard" (the sheet opened
    and Copy link was tapped, but the clipboard never carried a permalink) — the two need
    different recoveries, so the caller counts them separately. The clipboard is emptied before the
    tap, and Copy link is tapped once more if nothing arrives. Only when the clipboard couldn't be
    emptied is one still holding the last link handed out (that url, "repeat"): a copy that didn't
    land, or the same post copied again, which only the caller can tell apart."""
    global _clearing, _certain, _left_on_feed
    _certain, _left_on_feed = False, None
    # The fresh dump first: only a sheet it shows needs close_sheets(), whose checks for one wait out
    # their timeouts when none is there.
    xml: str | None = d.dump_hierarchy()
    if parsing.sheet_shown(xml):
        if not navigation.close_sheets(d):
            log("WARN: a sheet is stuck open; skipping permalink")
            return None, "sheet"
        xml = None
    fresh: parsing.Post | None = _card_on_screen(d, post_hash, xml)
    point: tuple[int, int] | None = common.bounds_center(fresh["share_bounds"]) if fresh else None
    if not point:
        log("WARN: card moved before the share tap; no permalink")
        return None, "sheet"
    link: uidevice.Selector = d(description=SELECTORS["copy_link_desc"])
    _tap: int
    for _tap in range(config.SHARE_TAP_TRIES):  # the first tap is occasionally swallowed by the video overlay
        # Coordinate tap from the fresh dump: element-based clicks on this (non-clickable)
        # ViewGroup are unreliable on video cards.
        d.click(*point)
        device.human_pause(2, 3)
        if link.exists(timeout=10):
            break
    else:
        log("WARN: no share sheet with 'Copy link'; dump saved")
        diagnostics.dump_debug(d, "share_sheet")
        _leave_sheet(d)
        return None, "sheet"
    diagnostics.capture_screen(d, "share_sheet")
    device.human_pause(0.8, 1.2)  # let the sheet finish animating
    try:
        b: Mapping[str, int] = link.info.get("bounds") or {}
        cx: int
        cy: int
        cx, cy = (b["left"] + b["right"]) // 2, (b["top"] + b["bottom"]) // 2
    except Exception as e:  # the sheet re-rendered and the node vanished
        log("WARN: Copy link vanished before click:", repr(e))
        _leave_sheet(d)
        return None, "sheet"
    cleared: bool = _clear_clipboard(d)
    d.click(cx, cy)
    url: str
    repeat: str
    url, repeat = _poll_clipboard(d, cleared)
    if not url and not repeat:
        log("no link on the clipboard after Copy link; tapping it again")
        d.click(cx, cy)
        url, repeat = _poll_clipboard(d, cleared)
        if cleared and not url:
            _clearing = False
            log("WARN: Copy link left an emptied clipboard empty; not emptying it again this run")
    _leave_sheet(d)  # the sheet stays open after Copy link
    _certain = cleared and bool(url)
    m: re.Match[str] | None = SELECTORS["permalink"].match(url or repeat)
    if not m:
        log("WARN: clipboard did not contain a permalink:", repr(url[:80]))
        return None, "clipboard"
    return f"https://www.instagram.com/{m.group('type')}/{m.group('code')}/", None if url else "repeat"


def _poll_clipboard(d: uidevice.Device, cleared: bool) -> tuple[str, str]:
    """Poll the clipboard for CLIPBOARD_TIMEOUT after a Copy link tap: (the link copied, or "", a read
    that still carried the last link handed out, or ""). Any link is the one copied when the clipboard
    was `cleared` first; otherwise only one that differs from the last handed out. Polled, not read
    once: the clipboard write can lag the tap."""
    global _last_code
    url: str = ""
    repeat: str = ""
    deadline: float = time.time() + config.CLIPBOARD_TIMEOUT
    while time.time() < deadline:
        time.sleep(0.4)
        try:
            candidate: str = d.clipboard or ""
        except Exception as e:
            log("WARN: clipboard read failed:", repr(e))
            candidate = ""
        code: str = _code_of(candidate)
        if code and (cleared or code != _last_code):
            url, _last_code = candidate, code
            break
        if code:
            repeat = candidate
    return url, repeat


def permalink_code(url: str) -> str:
    """The shortcode of a permalink fetch_permalink() returned: the id the post is stored under."""
    return _code_of(url) or url


def media_ext() -> str:
    return config.MEDIA_FORMATS[config.MEDIA_FORMAT][0]


def save_media(img: Image.Image, path: Path) -> None:
    """Encode `img` to `path` in MEDIA_FORMAT at MEDIA_QUALITY (the caller picks the extension via
    media_ext())."""
    img.convert("RGB").save(path, config.MEDIA_FORMATS[config.MEDIA_FORMAT][1], quality=config.MEDIA_QUALITY)


@versioned
def crop_media(
    d: uidevice.Device, bounds: str | None, pid: str, clip_top: int = 0, settle: float = 0
) -> str | None:
    """Screenshot the visible post image and save it as "{pid}.webp" (or .jpg, see MEDIA_FORMAT).
    Returns filename or None.
    `settle` delays the shot (e.g. for a video/Reel, so autoplay has started and the initial
    audio-label overlay has faded) before it's taken — still one image, just a better-timed one."""
    b: tuple[int, int, int, int] | None
    if not (b := common.parse_bounds(bounds)):
        return None
    x1: int
    y1: int
    x2: int
    y2: int
    x1, y1, x2, y2 = b
    _: int
    h: int
    _, h = device.window_size(d)
    full: int = y2 - y1
    y1, y2 = max(y1, clip_top), min(y2, h)  # trim the floating action bar / screen edge
    if full < 200 or (y2 - y1) < 0.4 * full:
        log(f"no crop: media bounds {bounds} mostly off-screen")
        return None
    if settle:
        device.human_pause(settle, settle * 1.4)
    img: Image.Image = d.screenshot()
    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    fn: str = f"{pid}{media_ext()}"
    save_media(img.crop((x1, y1, x2, y2)), config.MEDIA_DIR / fn)
    return fn


@versioned
def capture_carousel(d: uidevice.Device, p: parsing.Post, pid: str) -> list[str]:
    """Swipe through a carousel's remaining slides in place and crop each one. `pid` already has
    slide 1 captured by the caller via crop_media(); this walks slides 2..total (capped at
    MAX_CAROUSEL_SLIDES), stopping as soon as a swipe doesn't land on the next slide (the swipe was
    read as a vertical scroll instead, or Instagram simply has nothing further) rather than risk
    storing the same slide twice. Returns the extra slides' filenames, in order."""
    total: int = min(parsing.carousel_count(p["alt"]), config.MAX_CAROUSEL_SLIDES)
    b: tuple[int, int, int, int] | None = common.parse_bounds(p["bounds"])
    if total < 2 or not b:
        return []
    x1: int
    y1: int
    x2: int
    y2: int
    x1, y1, x2, y2 = b
    cy: int = (y1 + y2) // 2
    inset: int = max(int((x2 - x1) * 0.1), 1)
    key: str = parsing.post_id(p)
    files: list[str] = []
    slide: int
    for slide in range(2, total + 1):
        d.swipe(x2 - inset, cy, x1 + inset, cy, duration=device.swipe_duration())
        device.human_pause(0.8, 1.6)
        fresh: parsing.Post | None = _card_on_screen(d, key)
        sm: re.Match[str] | None = SELECTORS["slide_index"].match(fresh["alt"]) if fresh else None
        if not fresh or not sm or int(sm.group(1)) != slide:
            log(f"carousel: swipe didn't land on slide {slide}; stopping with {len(files)} extra")
            break
        fn: str | None = crop_media(d, fresh["bounds"] or p["bounds"], f"{pid}_{slide - 1}", p["clip_top"])
        if not fn:
            break
        files.append(fn)
    return files


@versioned
def _avatar_bounds(header_bounds: str) -> tuple[int, int, int, int] | None:
    """The header's own bounds crop to a leading square avatar with a small inset — the avatar
    ImageView has no addressable node (row_feed_profile_header is a collapsed leaf in the
    accessibility tree), so this crops positionally rather than by resource-id. Needs a live check
    against a real device to confirm the inset actually lands on the avatar."""
    b: tuple[int, int, int, int] | None
    if not (b := common.parse_bounds(header_bounds)):
        return None
    x1: int
    y1: int
    x2: int
    y2: int
    x1, y1, x2, y2 = b
    size: int = y2 - y1
    pad: int = max(size // 8, 1)
    return x1 + pad, y1 + pad, x1 + pad + (size - 2 * pad), y2 - pad


_shot: list[Image.Image] | None = None  # inside one_screenshot(): the screen's one shot, once taken


@contextmanager
def one_screenshot() -> Generator[None]:
    """Within, capture_avatar() crops every avatar from one screenshot, taken when the first is due:
    for the avatars of one screen, with nothing tapped or scrolled in between."""
    global _shot
    _shot = []
    try:
        yield
    finally:
        _shot = None


def _screenshot(d: uidevice.Device) -> Image.Image:
    """d.screenshot(), or inside one_screenshot() the one it took."""
    if _shot is None:
        return d.screenshot()
    if not _shot:
        _shot.append(d.screenshot())
    return _shot[0]


@versioned
def capture_avatar(d: uidevice.Device, header_bounds: str, username: str) -> str | None:
    """Crop the account's avatar from its own feed header and save it once per account, in avatars/.
    Returns the path relative to MEDIA_DIR, or None. Its file in another format (an old .jpg after
    switching MEDIA_FORMAT) no row names any more, so the retention orphan sweep removes it."""
    box: tuple[int, int, int, int] | None = _avatar_bounds(header_bounds)
    safe_user: str | None = common.safe_filename(username)
    if not box or not safe_user:
        return None
    avatar_dir: Path = config.MEDIA_DIR / "avatars"
    avatar_dir.mkdir(parents=True, exist_ok=True)
    img: Image.Image = _screenshot(d)
    fn: str = f"{safe_user}{media_ext()}"
    save_media(img.crop(box), avatar_dir / fn)
    return f"avatars/{fn}"
