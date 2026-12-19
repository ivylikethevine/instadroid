"""Shared by the device-flow tests: synthetic screens, a FakeDevice wired up as a Home -> Following feed
(feed_device), and stand-ins for the poll loop's waits and connections. Their fixture, fast_offline, is in
conftest.py."""

import functools
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from typing import NoReturn

import adbutils
import pytest
import uiautomator2 as u2
from igprofiles.v424.selectors import SELECTORS
from instadroid import (
    config,
    control,
    device,
    install,
    parsing,
    scrape,
    uidevice,
)
from PIL import Image, ImageDraw, ImageOps
from shared.sqlrows import SqlValue

from tests.fakedevice import HEIGHT, WIDTH, FakeDevice, Node, hierarchy, node, screen_image
from tests.support import fetch_row, row_dict

CAPTION: str = SELECTORS["caption_class"]  # from v424's own module, whatever profile a test pins
ACTION_BAR: Node = node("action_bar_container", bounds=(0, 142, 1080, 289))
FOLLOWING_TITLE: Node = node(
    "action_bar_title", cls="android.widget.TextView", text="Following", bounds=(150, 160, 500, 270)
)
TOP_URL: str = "https://www.instagram.com/reel/TOP123/?igsh=abc"
TOP_PERMALINK: str = "https://www.instagram.com/reel/TOP123/"  # TOP_URL as the scraper stores it
OTHER_URL: str = "https://www.instagram.com/p/OTHER1/?igsh=xyz"
PROFILE_TAB: Node = node("profile_tab", desc="Profile", bounds=(864, 2088, 1080, 2214), goto="profile")


def story_button(user: str, index: int, seen: bool, x: int, goto: str | None = None) -> Node:
    desc: str = f"{user}'s story, {index} of 3, {'Seen' if seen else 'Unseen'}."
    return node(cls="android.widget.Button", desc=desc, bounds=(x, 300, x + 180, 480), goto=goto)


def home_screen(switcher_goto: str = "menu", extra: Iterable[Node] = ()) -> str:
    return hierarchy(
        ACTION_BAR,
        node(desc="Instagram Home Feed", bounds=(0, 150, 400, 280), goto=switcher_goto),
        node(
            "reels_tray_container",
            bounds=(0, 289, 1080, 500),
            children=[
                story_button("me", 0, True, 0),
                story_button("alice", 1, False, 200, goto="story_alice"),
                story_button("bob", 2, False, 400, goto=""),  # tap never opens the viewer
                story_button("carol", 3, True, 600),
            ],
        ),
        node("android:id/list", bounds=(0, 500, 1080, 2200)),
        node("feed_tab", bounds=(0, 2200, 216, 2340)),
        PROFILE_TAB,
        *extra,
    )


MENU: str = hierarchy(
    node(cls="android.widget.TextView", text="Following", bounds=(0, 1800, 1080, 1900), goto="following"),
    node(cls="android.widget.TextView", text="Favorites", bounds=(0, 1900, 1080, 2000)),
)

STORY: str = hierarchy(
    node(
        "reel_viewer_root",
        bounds=(0, 0, 1080, 2340),
        children=[
            node("reel_viewer_media_container", bounds=(0, 150, 1080, 2200)),
            node("reel_viewer_top_shadow", bounds=(0, 150, 1080, 400)),
            node(
                "reel_viewer_timestamp", cls="android.widget.TextView", text="5h", bounds=(200, 200, 300, 250)
            ),
        ],
    )
)


def story_frame(*, flipped: bool = False, overlay: bool = False) -> Image.Image:
    """The screenshot alice's story shows on feed_device(), or a variant of it: mirrored (another frame),
    or with a bar drawn over its lower part, the way a tooltip or reply box can differ between two captures
    of the same story."""
    img: Image.Image = screen_image("story_alice")
    if flipped:
        img = ImageOps.mirror(img)
    if overlay:
        ImageDraw.Draw(img).rectangle((100, HEIGHT - 400, WIDTH - 100, HEIGHT - 300), fill="white")
    return img


def photo_card(
    caption: str,
    *,
    username: str = "someone_nice",
    header: bool = True,
    image: bool = True,
    share: str | None = "share_top",
    caption_goto: str | None = None,
) -> list[Node]:
    """One photo card: its header (unless scrolled off), image (unless it never rendered), share button
    (tapping it opens `share`; None: does nothing) and caption."""
    title: str = username.replace("_", " ").title()
    kids: list[Node] = [
        node("row_feed_button_share", bounds=(390, 1500, 453, 1621), goto=share),
        node(cls=CAPTION, text=caption, bounds=(32, 1630, 1080, 1700), goto=caption_goto),
    ]
    if image:
        kids.insert(
            0,
            node("row_feed_photo_imageview", desc=f"Photo by {title}, 5 likes", bounds=(0, 437, 1080, 1500)),
        )
    if header:
        kids.insert(
            0,
            node(
                "row_feed_profile_header",
                desc=f"{username} posted a photo 3 hours ago",
                bounds=(0, 300, 1080, 437),
            ),
        )
    return kids


def feed_cards(slide: int = 1, top_share: str = "share_top", other_share: str = "share_other") -> list[Node]:
    """A header-less Reel (header scrolled off) above a full carousel card."""
    reel_desc: str = "Reel by Someone Nice, Liked by a_friend and others, 6 comments, August 29"
    return [
        node("media_group", bounds=(0, 289, 1080, 900)),
        node("row_feed_photo_imageview", desc=reel_desc, bounds=(0, 289, 1080, 900)),
        node("row_feed_button_share", bounds=(390, 900, 453, 1021), goto=top_share),
        node(cls=CAPTION, text="someone_nice Top card caption… more", bounds=(32, 1030, 1080, 1100)),
        node(cls="android.widget.TextView", text="3 days ago", bounds=(32, 1100, 300, 1140)),
        node(
            "row_feed_profile_header",
            desc="other_user posted a carousel in Anytown, Somewhere 21 hours ago",
            bounds=(0, 1150, 1080, 1287),
        ),
        node(
            "carousel_media_group",
            bounds=(0, 1287, 1080, 2000),
            children=[
                node(
                    "carousel_image",
                    desc=f"Photo {slide} of 7 by Other User, 317 likes, 10 comments",
                    bounds=(0, 1287, 1080, 2000),
                )
            ],
        ),
        node("row_feed_button_share", bounds=(390, 2000, 453, 2121), goto=other_share),
        node(cls=CAPTION, text="other_user Second caption", bounds=(32, 2130, 1080, 2200)),
    ]


def following_screen(cards: list[Node] | None = None, sheet: Node | None = None) -> str:
    kids: list[Node] = [
        ACTION_BAR,
        FOLLOWING_TITLE,
        node(
            "android:id/list",
            bounds=(0, 289, 1080, 2235),
            children=cards if cards is not None else feed_cards(),
        ),
        PROFILE_TAB,
    ]
    if sheet:
        kids.append(sheet)
    return hierarchy(*kids)


def copy_link(clip: str | None = None, goto: str = "following") -> Node:
    """The share sheet's Copy link: tapping it copies `clip` and lands on `goto`."""
    return node(desc="Copy link", bounds=(0, 2240, 1080, 2330), clip=clip, goto=goto)


def restriction_dialog(ok_goto: str) -> Node:
    """Instagram's "Try Again Later" dialog; its OK goes to `ok_goto`."""
    return node(
        cls="android.widget.FrameLayout",
        bounds=(80, 900, 1000, 1500),
        children=[
            node(cls="android.widget.TextView", text="Try Again Later", bounds=(120, 950, 960, 1020)),
            node(cls="android.widget.Button", text="OK", bounds=(120, 1350, 960, 1450), goto=ok_goto),
        ],
    )


OLDER_CARDS: list[Node] = [
    node("row_feed_profile_header", desc="old_user posted a photo 2 days ago", bounds=(0, 300, 1080, 437)),
    node("row_feed_photo_imageview", desc="Photo by Old User, 5 likes", bounds=(0, 437, 1080, 1500)),
    node("row_feed_button_share", bounds=(390, 1500, 453, 1621)),
    node(cls=CAPTION, text="old_user Old caption", bounds=(32, 1630, 1080, 1700)),
]


@functools.cache
def _feed_screens(top_share: str, other_share: str) -> dict[str, str]:
    return {
        "home": home_screen(),
        "menu": MENU,
        "following": following_screen(feed_cards(1, top_share, other_share)),
        "following_s2": following_screen(feed_cards(2, top_share, other_share)),
        "following_s3": following_screen(feed_cards(3, top_share, other_share)),
        "share_top": following_screen(sheet=copy_link(TOP_URL)),
        "share_other": following_screen(sheet=copy_link(OTHER_URL)),
        "share_noclip": following_screen(sheet=copy_link()),
        "older": following_screen(OLDER_CARDS),
        "story_alice": STORY,
    }


def feed_device(
    top_share: str = "share_top", other_share: str = "share_other", *, start: str = "home"
) -> FakeDevice:
    back: dict[str, str] = {
        "following": "home",
        "menu": "home",
        "older": "home",
        "story_alice": "launcher",  # backing out of a story can drop out of the app entirely
        "share_top": "following",
        "share_other": "following",
        "share_noclip": "following",
    }
    return FakeDevice(
        dict(_feed_screens(top_share, other_share)),
        start,
        back=back,
        scroll={"following": "older"},
        hswipe={"following": "following_s2", "following_s2": "following_s3"},
    )


def profile_screen(following_goto: str = "following_list") -> str:
    return hierarchy(
        ACTION_BAR,
        node(
            "profile_header_following_stacked_familiar",
            desc="following",
            bounds=(782, 321, 1038, 464),
            goto=following_goto,
        ),
    )


def following_list_screen(usernames: Iterable[str]) -> str:
    return hierarchy(
        ACTION_BAR,
        node("unified_follow_list_view_pager", bounds=(0, 336, 1080, 2214)),
        *[
            node(
                "follow_list_username",
                cls="android.widget.TextView",
                text=u,
                bounds=(247, 1353 + i * 189, 700, 1400 + i * 189),
            )
            for i, u in enumerate(usernames)
        ],
    )


def feed_device_with_following(
    pages: list[list[str]], main_scroll: dict[str, str] | None = None, *, start: str = "home"
) -> FakeDevice:
    """feed_device() plus a profile -> own-Following-list screen chain, for the followed-accounts
    allowlist. `pages` is a list of username lists, one per Following-list scroll screen; the last
    page has no further scroll entry, simulating "list exhausted." `main_scroll` replaces the main
    feed's own scroll map (default {"following": "older"}) — pass {} to keep a filtering test on
    a single feed screen rather than also scrolling into `older`."""
    d: FakeDevice = feed_device(start=start)
    if main_scroll is not None:
        d.scroll = dict(main_scroll)
    d.screens["profile"] = profile_screen()
    d.back["profile"] = "following"
    page_names: list[str] = ["following_list"] + [f"following_list_s{i}" for i in range(2, len(pages) + 1)]
    i: int
    name: str
    usernames: list[str]
    for i, (name, usernames) in enumerate(zip(page_names, pages, strict=True)):
        d.screens[name] = following_list_screen(usernames)
        d.back[name] = "profile"
        if i + 1 < len(page_names):
            d.scroll[name] = page_names[i + 1]
    return d


def top_card(d: FakeDevice) -> parsing.Post:
    return parsing.parse_hierarchy(d.dump_hierarchy())[0]


def top_card_id(d: FakeDevice) -> str:
    return parsing.post_id(top_card(d))


def following_top_card_id() -> str:
    """The id of the first card on feed_device()'s Following screen."""
    return parsing.post_id(parsing.parse_hierarchy(following_screen())[0])


class StopLoop(Exception):
    pass


def stop_at_first_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The poll loop raises StopLoop at its first wait (control.wait); the list gets that wait's seconds."""
    waits: list[float] = []

    def wait(con: sqlite3.Connection, seconds: float) -> NoReturn:
        waits.append(seconds)
        raise StopLoop

    monkeypatch.setattr(control, "wait", wait)
    monkeypatch.setattr(config, "TIME_DISTRIBUTION", "uniform")
    return waits


def sleeps_then(monkeypatch: pytest.MonkeyPatch, calls: int, then: Callable[[], object]) -> list[float]:
    """time.sleep returns at once and runs `then` on its `calls`-th call; the list gets every call's seconds."""
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == calls:
            then()

    monkeypatch.setattr(time, "sleep", sleep)
    return sleeps


def stop_at_first_run(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """main() scrapes on startup and raises StopLoop as its first run starts; the list gets one entry per
    run started."""
    started: list[int] = []

    def run_recorded(con: sqlite3.Connection) -> NoReturn:
        started.append(1)
        raise StopLoop

    monkeypatch.setattr(config, "SCRAPE_ON_STARTUP", True)
    monkeypatch.setattr(scrape, "run_recorded", run_recorded)
    return started


def scrape_returns(monkeypatch: pytest.MonkeyPatch, stats: scrape.RunStats) -> None:
    def scrape_once(d: uidevice.Device, con: sqlite3.Connection) -> scrape.RunStats:
        return stats

    monkeypatch.setattr(scrape, "scrape_once", scrape_once)


def connect_returns(monkeypatch: pytest.MonkeyPatch, d: FakeDevice) -> None:
    def connect() -> FakeDevice:
        return d

    monkeypatch.setattr(device, "connect_device", connect)


def install_records(monkeypatch: pytest.MonkeyPatch, installed: str) -> list[str | None]:
    """install.install_instagram_version() stands in: it records the version asked for and reports that
    version installed, or `installed` when none was asked for. Returns the list it records in."""
    asked: list[str | None] = []

    def install_version(d: uidevice.Device, version: str | None = None) -> str:
        asked.append(version)
        return version or installed

    monkeypatch.setattr(install, "install_instagram_version", install_version)
    return asked


def connect_raises(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    def connect() -> NoReturn:
        raise error

    monkeypatch.setattr(device, "connect_device", connect)


def u2_connect_returns(monkeypatch: pytest.MonkeyPatch, d: FakeDevice) -> None:
    """The adb and uiautomator2 connections connect_device() makes succeed, the latter returning `d`."""

    def adb_connect(addr: str, timeout: float | None = None) -> None:
        pass

    def u2_connect(addr: str | None = None) -> FakeDevice:
        return d

    monkeypatch.setattr(adbutils.adb, "connect", adb_connect)
    monkeypatch.setattr(u2, "connect", u2_connect)


def recorded_run() -> dict[str, SqlValue]:
    """The one row of the runs table, read after main() or run_recorded() closed their connection."""
    con: sqlite3.Connection
    with closing(sqlite3.connect(config.DB_PATH)) as con:
        return row_dict(fetch_row(con.execute("SELECT * FROM runs")))


def run_caps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stories: int | None = None,
    slides: int | None = None,
    scrolls: int | None = None,
) -> None:
    """Cap a run's stories, carousel slides and scrolls; a cap not given keeps its setting."""
    if stories is not None:
        monkeypatch.setattr(config, "MAX_STORIES_PER_RUN", stories)
    if slides is not None:
        monkeypatch.setattr(config, "MAX_CAROUSEL_SLIDES", slides)
    if scrolls is not None:
        monkeypatch.setattr(config, "MAX_SCROLLS", scrolls)
