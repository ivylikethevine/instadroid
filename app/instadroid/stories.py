"""Capturing stories from the Home feed's tray, with perceptual-hash dedupe."""

import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict

from igprofiles.screens import id_matches
from lxml import etree
from PIL import Image, ImageDraw, ImageFile, ImageStat
from shared import sqlrows

from . import capture, common, config, device, diagnostics, navigation, parsing, uidevice
from .common import log
from .versioning import SELECTORS, versioned


class CapturedStory(TypedDict):
    username: str
    posted_date: str
    path: Path  # the saved crop, under a temporary name until it's stored
    body_top: int  # rows of the crop above its body, the part a story is identified by


class _ViewerRead(TypedDict):
    """What _read_viewer() finds on a story viewer's screen."""

    media_bounds: str | None
    clip_top: int  # 0 without a header shadow node
    posted_date: str  # the timestamp node's text, else the age the header shows
    masks: list[str | None]  # bounds of the header's avatar and texts


@versioned
def capture_story_media(
    img: Image.Image, media_bounds: str | None, clip_top: int, tmp_name: str, masks: Sequence[str | None] = ()
) -> tuple[Path, int] | None:
    """Crop a story's whole current frame — from a screenshot already taken by the caller, not one
    taken here — into MEDIA_DIR/stories, with each of `masks` (the bounds of the header's avatar and
    texts) painted over first. Returns (path, the crop's rows above clip_top): the
    username/timestamp header overlays those rows with text that changes hour to hour, so a story is
    hashed on the body below them (see scrape_stories()), not on the whole crop."""
    b: tuple[int, int, int, int] | None
    if not (b := common.parse_bounds(media_bounds)):
        return None
    x1: int
    y1: int
    x2: int
    y2: int
    x1, y1, x2, y2 = b
    body_top: int = max(clip_top - y1, 0)
    if (y2 - y1 - body_top) < 200:
        return None
    stories_dir: Path = config.MEDIA_DIR / "stories"
    stories_dir.mkdir(parents=True, exist_ok=True)
    path: Path = stories_dir / f"{tmp_name}{capture.media_ext()}"
    frame: Image.Image = img.crop((x1, y1, x2, y2))  # a copy of the story's part, painted on below
    mask: str | None
    for mask in masks:
        box: tuple[int, int, int, int] | None
        if box := common.parse_bounds(mask):
            _paint_over(frame, (box[0] - x1, box[1] - y1, box[2] - x1, box[3] - y1))
    capture.save_media(frame, path)
    return path, body_top


def _paint_over(img: Image.Image, box: tuple[int, int, int, int]) -> None:
    """Fill a rectangle, grown by MASK_PAD and kept within `img`, with the mean colour of its own
    outline, so the patch takes the tone of the header gradient around it."""
    x1: int = max(box[0] - MASK_PAD, 0)
    y1: int = max(box[1] - MASK_PAD, 0)
    x2: int = min(box[2] + MASK_PAD, img.width)
    y2: int = min(box[3] + MASK_PAD, img.height)
    if x2 - x1 < 2 or y2 - y1 < 2:
        return
    edges: tuple[tuple[int, int, int, int], ...] = (
        (x1, y1, x2, y1 + 1),
        (x1, y2 - 1, x2, y2),
        (x1, y1, x1 + 1, y2),
        (x2 - 1, y1, x2, y2),
    )
    means: list[list[float]] = [ImageStat.Stat(img.crop(edge).convert("RGB")).mean for edge in edges]
    fill: tuple[int, ...] = tuple(round(sum(mean[c] for mean in means) / len(means)) for c in range(3))
    ImageDraw.Draw(img).rectangle((x1, y1, x2 - 1, y2 - 1), fill=fill)


@versioned
def capture_story(d: uidevice.Device, item: parsing.StoryItem) -> CapturedStory | None:
    """Open one tray item's story, capture its current frame, and always exit back to the Home
    feed via Back. Never tap forward inside the viewer (past this one open tap): the message/like/
    reshare/profile-picture/menu targets are all real actions on someone else's story, and on this
    host, tapping to advance past a story's last frame has been observed to eject the app to the OS
    launcher entirely — unlike Back, which reliably returns to the tray.

    A single-frame story can also auto-advance (and eject the app the same way) on its own, within
    a few seconds of opening, whether or not we ever tap — an earlier version of this function took
    the screenshot after a hierarchy-walk following a multi-second polling loop, and was seen to
    capture the *launcher's* wallpaper (or a black transition frame) instead of the story, having
    fallen behind the story's own display timer. So every device round-trip here is on the clock:
    a single cheap exists() (not a repeated dump_hierarchy()) confirms the viewer opened, then the
    screenshot is taken and Back is pressed immediately — cropping and saving happen afterward,
    off-device, where they can't race anything.

    The saved frame has the header's avatar and texts (username, age, attribution) painted over.

    Returns {username, posted_date, path} or None if the story didn't open, closed before the
    screenshot, or nothing could be cropped."""
    point: tuple[int, int] | None = common.bounds_center(item["bounds"])
    if not point:
        return None
    d.click(*point)
    if not device.by_id(d, "story_viewer_id").exists(timeout=5):
        log(f"WARN: story for {item['username']} didn't open; skipping")
        _step_back(d)
        return None
    xml: str = d.dump_hierarchy()
    nodes: list[tuple[str, etree._Element]] = [(n.get("resource-id") or "", n) for n in parsing.nodes(xml)]
    # exists() can win a race against a fast auto-exit. Parsing here is milliseconds, off the device.
    if not any(id_matches(rid, SELECTORS["story_viewer_id"]) for rid, _ in nodes):
        log(f"WARN: story for {item['username']} closed before it could be read; dump saved")
        diagnostics.dump_debug(d, f"story_{common.safe_filename(item['username']) or 'unknown'}", xml=xml)
        _step_back(d)
        return None
    img: Image.Image = d.screenshot()
    if _brightness(img) < DARK_FRAME_MEAN:  # possibly a video story's fade-in: look once more
        retake: Image.Image = d.screenshot()
        if _brightness(retake) > _brightness(img):
            img = retake
    diagnostics.capture_screen(d, "story_viewer", xml, image=img)
    _step_back(d)  # off the device from here on; cropping/saving below never risks the timer
    viewer: _ViewerRead = _read_viewer(nodes)
    saved: tuple[Path, int] | None = capture_story_media(
        img,
        viewer["media_bounds"],
        viewer["clip_top"],
        f"tmp_{item['username']}_{int(time.time() * 1000)}",
        viewer["masks"],
    )
    if not saved:
        return None
    return {
        "username": item["username"],
        "posted_date": viewer["posted_date"],
        "path": saved[0],
        "body_top": saved[1],
    }


def _read_viewer(nodes: list[tuple[str, etree._Element]]) -> _ViewerRead:
    """What a story viewer's (resource-id, node) pairs say about the frame on screen."""
    media_bounds: str | None
    clip_top: int | None
    media_bounds = clip_top = None
    posted_date: str = ""
    header_age: str = ""
    masks: list[str | None] = []
    rid: str
    n: etree._Element
    for rid, n in nodes:
        if id_matches(rid, SELECTORS["story_media_id"]) and media_bounds is None:
            media_bounds = n.get("bounds")
        elif id_matches(rid, SELECTORS["story_shadow_id"]) and clip_top is None:
            b: tuple[int, int, int, int] | None
            if b := common.parse_bounds(n.get("bounds")):
                clip_top = b[3]
        elif id_matches(rid, SELECTORS["story_timestamp_id"]) and not posted_date:
            posted_date = n.get("text") or ""
        elif id_matches(rid, SELECTORS["story_avatar_id"]):
            masks.append(n.get("bounds"))
        elif id_matches(rid, SELECTORS["story_header_text_id"]):
            # A text's row holds what sits beside it too: a verified badge, a reshared account's avatar.
            text: etree._Element
            for text in n.iter("node"):
                if text.get("text"):
                    row: etree._Element | None = text.getparent()
                    masks.append((text if row is None or row is n else row).get("bounds"))
                    if not header_age and _STORY_AGE.match(text.get("text") or ""):
                        header_age = text.get("text") or ""
    return {
        "media_bounds": media_bounds,
        "clip_top": clip_top or 0,
        "posted_date": posted_date or header_age,
        "masks": masks,
    }


def _reach_home(d: uidevice.Device, recover: Callable[[uidevice.Device], None]) -> bool:
    """Whether the Home feed is showing, with up to three `recover` attempts to get it there."""
    for _ in range(3):
        if navigation.on_home_feed(d):
            return True
        recover(d)
    return False


def _step_back(d: uidevice.Device) -> None:
    """Out of the story viewer, with a shorter pause than other screens get."""
    navigation.step_out(d, longest=1.5)


def _relaunch(d: uidevice.Device) -> None:
    device.launch_app(d)
    device.human_pause(2, 3)


@versioned
def scrape_stories(d: uidevice.Device, con: sqlite3.Connection) -> int:
    """Visit each not-yet-seen account's story from the Home feed's tray, capture its current
    frame, and return to the feed FEED_MODE scrapes (navigation.open_target_feed()) afterward. Stories
    have no stable public id the way posts do (no permalink/shortcode), so a capture is checked against
    the DB only afterwards: a blank frame, or one that looks like a story stored in the last day
    (_find_story_duplicate()), is discarded. That check, and the id, read the crop's body, below the
    header overlay."""
    if not _reach_home(d, _step_back):
        log("WARN: could not reach the Home feed for stories; skipping this run")
        diagnostics.capture_screen(d, "home_feed", failure=True)
        return 0
    tray_xml: str = d.dump_hierarchy()
    diagnostics.capture_screen(d, "home_feed", tray_xml)
    items: list[parsing.StoryItem] = [i for i in parsing.parse_story_tray(tray_xml) if not i["seen"]]
    new: int = 0
    item: parsing.StoryItem
    for item in items[: config.MAX_STORIES_PER_RUN]:
        if not navigation.on_home_feed(d):
            # A prior story's own auto-exit can eject the app entirely (see capture_story()); tapping
            # this item's now-stale tray coordinates against whatever's currently on screen would be
            # a shot in the dark, so recover onto Home first.
            log("WARN: not on the Home feed any more; recovering before the next story")
            if not _reach_home(d, _relaunch):
                log("WARN: could not recover the Home feed; stopping story capture for this run")
                break
        captured: CapturedStory | None = capture_story(d, item)
        if captured and _store_story(con, captured):
            new += 1
    navigation.open_target_feed(d)
    return new


def _store_story(con: sqlite3.Connection, captured: CapturedStory) -> bool:
    """File a captured frame under its content hash. A blank frame, a duplicate of a stored story, or
    a byte-identical one is discarded instead. True when it was stored."""
    path: Path
    username: str
    path, username = captured["path"], captured["username"]
    img: ImageFile.ImageFile
    with Image.open(path) as img:
        body: Image.Image = img.crop((0, captured["body_top"], img.width, img.height)).convert("RGB")
    blank: bool = _is_blank_frame(body)
    phash: str = _dhash(body)
    # A frame not stored stays behind as an orphan for the end of the run's sweep.
    if blank or _find_story_duplicate(con, username, phash):
        log(f"story for {username}: {'blank frame' if blank else 'already stored'}; discarding")
        return False
    digest: str = common.digest(body.tobytes())
    cur: sqlite3.Cursor = con.execute(
        "INSERT OR IGNORE INTO stories (id, username, media_file, kind, posted_date, scraped_at, phash)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            digest,
            username,
            f"stories/{digest}{path.suffix}",
            "story",
            captured["posted_date"],
            datetime.now(UTC).isoformat(),
            phash,
        ),
    )
    con.commit()
    if not cur.rowcount:  # byte-identical to one already stored
        return False
    path.rename(config.MEDIA_DIR / "stories" / f"{digest}{path.suffix}")
    log(f"new story: {username}")
    return True


# Max differing bits (of 64) for two story crops to count as the same frame. Re-captures of one
# frame differ only by screenshot noise and overlays; distinct stories stored on 2026-09-14 were
# 16-45 bits apart.
STORY_PHASH_DISTANCE: int = 10
# The same for another account's story, which has to match more closely: a frame two accounts both
# reshared is all but identical, and unrelated frames from two accounts can land within the above.
STORY_PHASH_DISTANCE_OTHER: int = 4
# Pixels a painted-over header node grows by on each side, to take its text's antialiased edge with it.
MASK_PAD: int = 6
# A story's age as the header shows it ("5h"), for a build whose header has no timestamp node of its own.
_STORY_AGE: re.Pattern[str] = re.compile(r"^\d+ ?[smhdw]$")

# Mean luminance (0-255) below which a screenshot is retaken once, in case it caught a fade-in.
DARK_FRAME_MEAN: float = 25.0


def _dhash(img: Image.Image) -> str:
    """64-bit difference hash: survives re-encoding and small overlays, unlike a byte hash."""
    px: bytes = common.resized(img.convert("L"), (9, 8)).tobytes()
    bits: int = 0
    i: int
    for i in range(72):
        if i % 9 != 8:
            bits = bits << 1 | (px[i] > px[i + 1])
    return f"{bits:016x}"


def _is_blank_frame(img: Image.Image) -> bool:
    """A near-black crop: the viewer's loading/transition frame, not the story itself."""
    stat: ImageStat.Stat = ImageStat.Stat(img.convert("L"))
    return stat.mean[0] < 8 and stat.stddev[0] < 4


def _brightness(img: Image.Image) -> float:
    """Mean luminance of a frame, from a thumbnail: cheap enough for capture_story()'s timed path."""
    return ImageStat.Stat(common.resized(img.convert("L"), (32, 32))).mean[0]


def _find_story_duplicate(con: sqlite3.Connection, username: str, phash: str) -> bool:
    """True if a story stored in the last day (a story's lifetime) looks the same: this account's
    own, or one another account posted too (STORY_PHASH_DISTANCE_OTHER). The byte hash alone missed
    these: every capture re-encodes a fresh screenshot."""
    cutoff: str = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    rows: list[sqlite3.Row] = sqlrows.fetch_all(
        con.execute(
            "SELECT username, phash FROM stories WHERE scraped_at > ? AND phash IS NOT NULL", (cutoff,)
        )
    )
    return any(
        (int(sqlrows.must_str(r, 1), 16) ^ int(phash, 16)).bit_count()
        <= (STORY_PHASH_DISTANCE if sqlrows.cell(r, 0) == username else STORY_PHASH_DISTANCE_OTHER)
        for r in rows
    )
