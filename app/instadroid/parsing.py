"""Pure parsing of accessibility-tree dumps and UI strings: post cards, story tray, Following
list, timestamps, and post identity. No device access, so it's what the replay tests exercise."""

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from functools import lru_cache
from typing import NotRequired, TypedDict

from igprofiles.screens import id_matches
from lxml import etree

from . import common
from .versioning import SELECTORS, versioned

# A caption is "weak" when it's really just the media description Instagram shows before the
# real caption has rendered ("Photo 1 of 2 by X, 113 likes, 10 comments"), or empty. Two cards
# with a weak caption on either side are treated as the same post if the time/author also match;
# real, differing captions never are. See same_post().
_WEAK_CAPTION: re.Pattern[str] = re.compile(r"^(Photo|Video|Reel|Image|Carousel)\b.*\bby\b", re.I)

_RELATIVE_AGO: re.Pattern[str] = re.compile(r"^(\d+) (second|minute|hour|day|week)s? ago$")
_ABSOLUTE_DATE: re.Pattern[str] = re.compile(r"^([A-Z][a-z]+) (\d{1,2})(?:, (\d{4}))?$")
_UNIT_SECONDS: dict[str, int] = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}


def parse_posted_at(text: str, now: datetime, tz: tzinfo = UTC) -> tuple[datetime, int] | None:
    """Convert a header/timestamp string ("3 days ago", "August 29", "Yesterday") into an
    absolute UTC instant plus the granularity of that instant in seconds (e.g. 3600 for an
    hours-ago value, 86400 for a bare date). A bare date is a day in `tz`, the timezone of the device
    that showed it. Returns None if the text isn't a format we know."""
    if not text:
        return None
    text = text.strip()
    if text == "Yesterday":
        return now - timedelta(days=1), 86400
    m: re.Match[str] | None
    if m := _RELATIVE_AGO.match(text):
        unit: str = m.group(2)
        seconds: int = _UNIT_SECONDS[unit]
        return now - timedelta(seconds=int(m.group(1)) * seconds), seconds
    if m := _ABSOLUTE_DATE.match(text):
        try:
            month: int = datetime.strptime(m.group(1), "%B").month
        except ValueError:
            return None
        year: int = int(m.group(3)) if m.group(3) else now.astimezone(tz).year
        try:
            dt: datetime = datetime(year, month, int(m.group(2)), tzinfo=tz)
        except ValueError:
            return None
        if not m.group(3) and dt > now:  # bare "Month Day" with no year: assume the past
            try:
                dt = dt.replace(year=year - 1)
            except ValueError:  # "February 29" rolled back into a non-leap year
                return None
        return dt.astimezone(UTC), 86400
    return None


def posted_at_or_none(
    text: str | None, now: datetime | None, tz: tzinfo = UTC
) -> tuple[datetime | None, int | None]:
    """parse_posted_at(), as (None, None) when there's no text, no `now` or nothing to parse."""
    parsed: tuple[datetime, int] | None = parse_posted_at(text, now, tz) if text and now else None
    return parsed if parsed else (None, None)


@lru_cache(maxsize=1)
def tree(xml: str) -> etree._Element:
    """A hierarchy dump parsed, the last one kept: every parser here reads the same screen's dump in
    turn. Read-only; a caller that changes a tree parses its own."""
    return etree.fromstring(xml.encode())


def nodes(xml: str) -> Iterator[etree._Element]:
    """Every node of a hierarchy dump, in document order."""
    return tree(xml).iter("node")


def is_weak_caption(caption: str | None) -> bool:
    return not caption or bool(_WEAK_CAPTION.match(caption))


@versioned
def restriction_text(xml: str) -> str | None:
    """The restriction_texts entry the screen shows, if any: Instagram limiting the account itself
    (an action block, a locked or suspended account). Only a node whose text or description starts
    with one counts, ignoring case and spacing, so a caption quoting it (which starts with its
    author's name) doesn't."""
    wanted: list[tuple[str, str]] = [
        (" ".join(t.casefold().split()), t) for t in SELECTORS["restriction_texts"]
    ]
    n: etree._Element
    value: str | None
    for n in nodes(xml):
        for value in (n.get("text"), n.get("content-desc")):
            shown: str = " ".join((value or "").casefold().split())
            match: str | None = next((t for key, t in wanted if shown.startswith(key)), None)
            if match:
                return match
    return None


def sheet_shown(xml: str) -> bool:
    """Whether a dump shows a share or bottom sheet: a node described as Copy link or another sheet
    marker, or reading a sheet marker text. The markers navigation._sheet_open() looks for on the device."""
    descriptions: set[str] = {SELECTORS["copy_link_desc"], *SELECTORS["sheet_markers_desc"]}
    texts: set[str] = set(SELECTORS["sheet_markers_text"])
    return any(n.get("content-desc") in descriptions or n.get("text") in texts for n in nodes(xml))


_SHARED_HEADER: re.Pattern[str] = re.compile(r"^([\w.]+) and (?:([\w.]+)|\d+ others?)$")


def shared_post(xml: str, owner: str, username: str) -> bool:
    """Whether a card on this screen is headed by both accounts ("a and b"), or by one of them and
    others it doesn't name: a post they share, which either may head, not one account renamed."""
    n: etree._Element
    for n in nodes(xml):
        m: re.Match[str] | None = _SHARED_HEADER.match(n.get("text") or n.get("content-desc") or "")
        if m and {m.group(1), m.group(2) or m.group(1)} <= {owner, username}:
            return True
    return False


class PostIdentity(TypedDict):
    """What same_post() compares: a stored post, or a freshly parsed card with its time's precision."""

    username: str
    caption: NotRequired[str | None]
    posted_at: NotRequired[datetime | None]
    posted_at_precision: NotRequired[int | None]


def same_post(existing: PostIdentity, candidate: PostIdentity) -> bool:
    """True if `existing` (a stored post: username, caption, posted_at) and `candidate` (a
    freshly parsed card: username, caption, posted_at, posted_at_precision) are the same
    Instagram post seen twice — typically because a card was captured before its caption widget
    had rendered, so it got identified by the media description instead. Requires the same
    author and posted times within the candidate's own granularity (floor 1h); captions must
    then agree, or one side must be a weak/placeholder caption."""
    if existing["username"] != candidate["username"]:
        return False
    ea: datetime | None
    ca: datetime | None
    ea, ca = existing.get("posted_at"), candidate.get("posted_at")
    if ea is None or ca is None:
        return False
    tolerance: int = max(candidate.get("posted_at_precision") or 0, 3600)
    if abs((ea - ca).total_seconds()) > tolerance:
        return False
    ecap: str
    ccap: str
    ecap, ccap = existing.get("caption") or "", candidate.get("caption") or ""
    if is_weak_caption(ecap) or is_weak_caption(ccap):
        return True
    return ecap[:CAPTION_MATCH_CHARS] == ccap[:CAPTION_MATCH_CHARS]


@versioned
def parse_following_list(xml: str) -> list[str]:
    """Every username row currently on screen on the Following-list screen, in the order they
    appear. Deliberately narrow: only the row's own username TextView (follow_list_username) is
    matched, so the "Categories" suggestion cards above the list (own resource-ids: title/subtitle)
    and the "Sorted by ..." header can never be mistaken for a followed account."""
    rid: str = SELECTORS["follow_list_username_id"]
    rows: Iterator[etree._Element] = (n for n in nodes(xml) if id_matches(n.get("resource-id") or "", rid))
    text: str | None
    return [text for n in rows if (text := n.get("text"))]


class Post(TypedDict):
    """One post card as parse_hierarchy() found it on screen. Bounds are uiautomator strings."""

    kind: str  # photo | video | carousel | post (header-less card with no media description)
    username: str
    posted_date: str  # as shown: "3 days ago", "August 29"
    place: str
    caption: str
    caption_bounds: str | None
    caption_truncated: bool  # ends in "… more"; see capture.expand_caption()
    bounds: str | None  # the media
    share_bounds: str | None
    header_bounds: str | None
    clip_top: int  # bottom of the floating action bar; crops start below it
    alt: str  # the media's content-desc ("Photo 1 of 7 by ...")
    headless: bool  # the top card, whose header had already scrolled off
    complete: bool  # the whole bottom of the card was on screen, so its identity is stable
    merged_reel: bool  # a collaborator Reel whose header came after its media


class StoryItem(TypedDict):
    username: str
    seen: bool
    bounds: str | None


def _new_post(user: str, kind: str, date: str, place: str, clip_top: int) -> Post:
    return {
        "kind": kind,
        "username": user,
        "posted_date": date,
        "place": place,
        "caption": "",
        "caption_bounds": None,
        "caption_truncated": False,
        "bounds": None,
        "share_bounds": None,
        "header_bounds": None,
        "clip_top": clip_top,
        "alt": "",
        "headless": False,
        "complete": False,
        "merged_reel": False,
    }


@versioned
def parse_hierarchy(xml: str) -> list[Post]:
    """Return a list of post dicts found in the current screen's accessibility tree.

    A post is several sibling rows in the feed RecyclerView (header+media, buttons, caption...),
    so we walk the tree in document order: a header starts a post and everything up to the next
    header belongs to it. Rows that appear before the first header belong to a post whose header
    has already scrolled off the top; we identify that one from its caption ("<user> text") and
    media description instead."""
    posts: list[Post] = []
    cur: Post | None = None
    # The action bar floats over the list; remember where it ends so crops can skip it.
    clip_top: int = 0
    n: etree._Element
    for n in nodes(xml):
        if id_matches(n.get("resource-id") or "", SELECTORS["action_bar_id"]):
            b: tuple[int, int, int, int] | None
            if b := common.parse_bounds(n.get("bounds")):
                clip_top = b[3]
            break
    in_list: bool = False
    for n in nodes(xml):
        rid: str = n.get("resource-id") or ""
        desc: str = n.get("content-desc") or ""
        text: str = n.get("text") or ""
        if id_matches(rid, SELECTORS["feed_list_id"]):
            in_list = True
            cur = _new_post("", "", "", "", clip_top)  # provisional: the header-less top card
            cur["headless"] = True
            posts.append(cur)
            continue
        if not in_list:
            continue
        if id_matches(rid, SELECTORS["header_id"]):
            m: re.Match[str] | None = SELECTORS["header_desc"].match(desc)
            # A Reel/video card tagged with collaborators ("<user> and N others" — confirmed live
            # 2026-09-11) renders its media node, and the "Reel by ..." alt description that comes
            # with it, *before* its own header — unlike every other card layout, where the header
            # always comes first. When that happens for the very top-of-screen provisional
            # "headless" card, this header is that same card's header discovered late, not a
            # different, already-scrolled-off card's: a genuinely different off-screen card would
            # already have picked up its own username (from a caption) or share_bounds before any
            # later header could appear, so headless+no-username+no-caption+no-share_bounds can
            # only mean "still nothing but this card's own leading media." Fold the identity in
            # rather than starting a second, disconnected entry that would never pass the final
            # username+(caption or alt) filter below.
            if (
                m
                and cur is not None
                and cur["headless"]
                and not cur["username"]
                and not cur["caption"]
                and not cur["share_bounds"]
                and cur["alt"]
                and cur["alt"].split()[0].lower() in ("reel", "video")
            ):
                cur["username"] = m.group("user")
                cur["posted_date"] = m.group("date")
                cur["place"] = m.group("place") or ""
                cur["header_bounds"] = n.get("bounds")
                cur["headless"] = False
                cur["merged_reel"] = True
                continue
            if cur is not None and cur["share_bounds"]:
                cur["complete"] = True  # we saw the whole bottom of the previous card
            cur = None
            if m:  # sponsored / suggested cards have a different header and are skipped
                cur = _new_post(
                    m.group("user"),
                    m.group("kind").lower(),
                    m.group("date"),
                    m.group("place") or "",
                    clip_top,
                )
                cur["header_bounds"] = n.get("bounds")  # this node *is* the header
                posts.append(cur)
            continue
        if cur is None:
            continue
        if cur["bounds"] is None and any(id_matches(rid, v) for v in SELECTORS["media_ids"]):
            cur["bounds"] = n.get("bounds")
        elif cur["share_bounds"] is None and id_matches(rid, SELECTORS["share_id"]):
            cur["share_bounds"] = n.get("bounds")
            if cur["merged_reel"]:
                # This layout has no separate caption or timestamp node to wait for (confirmed
                # live: zero caption-class nodes anywhere in a real dump of one) — the share
                # button itself is the bottom of the card.
                cur["complete"] = True
        elif (
            cur["headless"]
            and cur["kind"] in ("", "post")
            and desc.startswith(SELECTORS["mute_toggle_desc_prefix"])
        ):
            cur["kind"] = "video"  # reels have a mute toggle and no media description
        elif not cur["alt"] and SELECTORS["media_alt"].match(desc):
            cur["alt"] = desc
            if cur["headless"] and not cur["kind"]:
                cur["kind"] = SELECTORS["alt_kind"].get(desc.split()[0].lower(), "")
        elif not cur["caption"] and text and n.get("class") == SELECTORS["caption_class"]:
            if cur["headless"] and not cur["username"]:
                cur["username"] = text.split(" ", 1)[0]
            cur["caption_truncated"] = bool(SELECTORS["caption_more_suffix"].search(text))
            cur["caption"] = clean_caption(text, cur["username"])
            cur["caption_bounds"] = n.get("bounds")
            if cur["share_bounds"]:
                cur["complete"] = True
        elif SELECTORS["timestamp"].match(text) and cur["share_bounds"]:
            if cur["headless"] and not cur["posted_date"]:
                cur["posted_date"] = text
            cur["complete"] = True  # the timestamp row sits below the caption
    # The provisional top card only counts if we could identify it.
    p: Post
    for p in posts:
        if p["headless"] and not p["kind"]:
            p["kind"] = "post"
    # A card with neither a caption nor a media description can't be identified (post_id() would
    # hash nothing but the username); leave it out and it will be picked up on a later dump once
    # more of it has rendered, instead of being stored as an empty placeholder.
    return [p for p in posts if p["username"] and shown_text(p)]


def shown_text(p: Post) -> str:
    """What a card says about its post: its caption, or without one its media description. What a
    stored post's caption holds, and what identifies a card without a date."""
    return p["caption"] or p["alt"]


@versioned
def clean_caption(text: str, user: str) -> str:
    """'user Caption text… more' -> 'Caption text…'. The app truncates long captions itself
    (see capture.expand_caption() for recovering the untruncated text)."""
    text = text.replace(" ", " ").strip()
    if text.startswith(user + " "):
        text = text[len(user) + 1 :]
    return SELECTORS["caption_more_suffix"].sub("…", text).strip()


@versioned
def parse_story_tray(xml: str) -> list[StoryItem]:
    """Return the Home feed's story tray items (empty if the tray isn't on screen — it only
    appears on Home, not on Following), skipping index 0 (always the logged-in account's own
    story). Each item's content-desc doubles as a compact seen-state signal:
    "<user>'s story, <index> of <total>, Unseen." — used only to prioritize which accounts to
    open, since the stories table (keyed by a content hash, not this label) is the actual record
    of what's already been captured."""
    tray: etree._Element | None = next(
        (
            n
            for n in nodes(xml)
            if any(id_matches(n.get("resource-id") or "", v) for v in SELECTORS["story_tray_ids"])
        ),
        None,
    )
    if tray is None:
        return []
    items: list[StoryItem] = []
    n: etree._Element
    for n in tray.iter("node"):
        # The avatar image inside shares the same content-desc as its parent Button; restrict to
        # the Button itself so each tray item is matched exactly once.
        if not (n.get("class") or "").endswith("Button"):
            continue
        m: re.Match[str] | None = SELECTORS["story_item_desc"].match(n.get("content-desc") or "")
        if not m or int(m.group("index")) == 0:
            continue
        items.append(
            {
                "username": m.group("user"),
                "seen": m.group("seen") != "Unseen",
                "bounds": n.get("bounds"),
            }
        )
    return items


# How much of a caption identifies its post. A collapsed caption can show less than this before
# "… more", and with its line breaks flattened, so a card hashes differently once
# capture.expand_caption() has expanded it: a post is stored under both keys (posts.hash and
# posts.alt_hash). A shorter key wouldn't fix that, since an account's posts often open alike.
CAPTION_KEY_CHARS: int = 40
# How much of two captions must agree for them to be the same post's (same_post(), and db.py's match of
# a card without a date): enough to tell apart posts that open alike.
CAPTION_MATCH_CHARS: int = 200


def caption_key(caption: str) -> str:
    """The part of a caption post_id() hashes: its first line, with a truncation marker dropped and
    whitespace collapsed, cut to CAPTION_KEY_CHARS. The first line only, because Instagram truncates
    by rendered lines: a caption with an early line break shows just that line before "… more"."""
    first: str = caption.rstrip("…").split("\n", 1)[0]
    return " ".join(first.split())[:CAPTION_KEY_CHARS]


def flat_caption(caption: str | None) -> str:
    """A caption the way Instagram shows it collapsed: no truncation marker, and every run of
    whitespace, line breaks included, one space."""
    return " ".join((caption or "").rstrip("…").split())


def same_caption(stored: str | None, shown: str | None) -> bool:
    """True if a stored caption and the one a card shows are the same text, one possibly the
    collapsed start of the other. A weak caption on either side says nothing, so it's a match."""
    if is_weak_caption(stored) or is_weak_caption(shown):
        return True
    a: str
    b: str
    a, b = flat_caption(stored), flat_caption(shown)
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def alt_key(alt: str) -> str:
    """The part of a media description post_id() hashes when there's no caption: up to the first
    comma, digits dropped ("Photo  of  by X"), so the slide index and the like count don't count."""
    return re.sub(r"\d+", "", alt.split(",")[0])


def keyed_id(username: str, key: str) -> str:
    """The id of an account's post whose caption_key() or alt_key() is `key`: post_id() for a card,
    and what db.py's migrations recompute for a stored post."""
    # No kind here: a header-less video card has no media description to infer it from.
    return common.digest(f"{username}|{key}")


def post_id(p: Post) -> str:
    """Cheap identity for the first-pass 'have we stored this' check. Must not depend on anything that
    changes while the post sits in the feed: like counts, relative dates, carousel index, whether the
    caption is truncated."""
    return keyed_id(p["username"], caption_key(p["caption"]) if p["caption"] else alt_key(p["alt"]))


@versioned
def carousel_count(alt: str) -> int:
    """Parse the slide total from a carousel card's media description ("Photo 1 of 7 by X, 317
    likes, 10 comments"). Returns 1 (not a carousel, or the format drifted) if it can't be parsed."""
    m: re.Match[str] | None = SELECTORS["slide_index"].match(alt or "")
    return int(m.group(2)) if m else 1


class ParsedPost(Post):
    """A Post plus its "id" (post_id()), so identity drift shows up in replay fixtures too."""

    id: str


class ScreenParse(TypedDict):
    """Everything the parsers find on one hierarchy dump, as the replay fixtures record it."""

    posts: list[ParsedPost]
    story_tray: list[StoryItem]
    following_list: list[str]


def parse_screen(xml: str) -> ScreenParse:
    """Run every parser over one dump with the active profile (see tests/test_replay.py)."""
    return {
        "posts": [{**p, "id": post_id(p)} for p in parse_hierarchy(xml)],
        "story_tray": parse_story_tray(xml),
        "following_list": parse_following_list(xml),
    }
