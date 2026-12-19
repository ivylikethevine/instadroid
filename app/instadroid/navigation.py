"""Getting around Instagram: login, the Following/Home feeds, sheets, and the Following list."""

import sqlite3
import time
from collections.abc import Callable
from typing import NoReturn

import igprofiles

from . import common, config, db, device, diagnostics, install, parsing, uidevice
from .common import log
from .device import DeviceNotReady
from .versioning import SELECTORS, versioned


def _prepare_app(d: uidevice.Device) -> None:
    """The common start of every navigation: logged in and in front (ensure_logged_in() leaves it so),
    prompts dismissed, no sheet open."""
    ensure_logged_in(d)
    _dismiss_interstitials(d)  # notification / location / "set up on new device" prompts
    close_sheets(d)


def step_out(d: uidevice.Device, longest: float = 2) -> None:
    """Back out of a screen, and pause a second up to `longest` before the next look."""
    d.press("back")
    device.human_pause(1, longest)


def _navigate(d: uidevice.Device, attempt: Callable[[int], bool], failure: str, dump_name: str) -> bool:
    """Up to four tries at reaching a screen, `attempt(n)` each, True once one does. After the last,
    log `failure`, save a dump under `dump_name` and return False."""
    n: int
    for n in range(4):
        if attempt(n):
            return True
    log(f"WARN: {failure} (dump saved)")
    diagnostics.dump_debug(d, dump_name)
    return False


@versioned
def _challenge_present(d: uidevice.Device) -> str | None:
    return device.match(d, "textContains", SELECTORS["challenge_texts"], 0.5)


def check_restricted(d: uidevice.Device, xml: str | None = None) -> None:
    """Raise, for a person, when Instagram is limiting the account (parsing.restriction_text()), before
    anything else is tapped: dismissing the dialog and carrying on is what turns a block into a ban.
    Pass `xml` when the caller already has a fresh dump."""
    xml = xml if xml is not None else d.dump_hierarchy()
    t: str | None
    if t := parsing.restriction_text(xml):
        diagnostics.dump_debug(d, "restricted", xml=xml)
        raise RuntimeError(f"Instagram restricted the account: '{t}' screen; see {config.DEBUG_DIR}")


@versioned
def _update_required(d: uidevice.Device) -> str | None:
    """The title of the forced-update screen when that is what's in front: one of update_texts, with no
    tab bar behind it (a caption in the feed can read the same)."""
    t: str | None = device.match(d, "text", SELECTORS["update_texts"], 0.5)
    return None if t is None or device.by_id(d, "home_tab_id").exists(timeout=0.5) else t


def _update_instagram(d: uidevice.Device, title: str) -> None:
    """Replace an Instagram that refuses to run until it's updated with a newer validated build
    (igprofiles.newer_build(), or the newest on APKPure when IG_APK_VERSION is "latest"), and check the
    new one starts. The replaced build's bundle stays in APK_CACHE_DIR, so `scraper.py install <build>`
    can go back to it. Raises RuntimeError, for a person to step in, when auto-install is off, another
    build is pinned, nothing newer is validated, or the new build asks for an update too."""
    diagnostics.dump_debug(d, "update")
    current: str | None = device.instagram_version(d)
    pinned: str = config.IG_APK_VERSION
    target: str | None = "latest" if pinned.lower() == "latest" else igprofiles.newer_build(current)
    blocked: str | None = None
    if not config.IG_AUTO_INSTALL:
        blocked = "IG_AUTO_INSTALL is off"
    elif pinned and pinned.lower() != "latest":
        blocked = f"IG_APK_VERSION pins {pinned}"
    elif not target:
        blocked = "no validated build is newer (docs/PROFILES.md, Adding a version)"
    if blocked or not target:
        raise RuntimeError(
            f"Instagram wants a human: '{title}' screen on {current or 'an unknown version'}, and {blocked};"
            f" see {config.DEBUG_DIR}"
        )
    log(f"Instagram {current} asks for an update ('{title}'); installing {target}")
    snapshot: str | None
    if snapshot := install.snapshot_problem():
        # Not a refusal: the installed build won't run at all, and a snapshot needs redroid stopped.
        common.warn(f"updating Instagram with {snapshot}; take one with scripts/snapshot-android-data.sh")
    installed: str | None = install.install_instagram(d, target, downgrade=True)
    _launch_to_foreground(
        d, f"{config.IG_PKG} {installed} did not come to the foreground after the update", "updated"
    )
    diagnostics.dump_debug(d, "updated")
    if _update_required(d):
        raise RuntimeError(
            f"Instagram wants a human: '{title}' screen still showing on {installed} after the update;"
            f" see {config.DEBUG_DIR}"
        )
    log(f"updated Instagram {current} -> {installed}")


@versioned
def _dismiss_interstitials(d: uidevice.Device, rounds: int = 4) -> None:
    for _ in range(rounds):
        check_restricted(d)  # a block's dialog has an "OK" too
        btn: uidevice.Selector | None = device.first(d, text=SELECTORS["dismiss_texts"])
        if not btn:
            return
        btn.click()
        device.human_pause(1.5, 3)


@versioned
def _login_form(d: uidevice.Device) -> tuple[uidevice.Selector, uidevice.Selector] | None:
    """Return (username_field, password_field) or None. Instagram's login screen is Jetpack
    Compose: the labels are plain Views and the two EditTexts carry no id, so we go by order."""
    if not device.first(d, text=SELECTORS["login_username_hints"]) and not device.first(
        d, text=SELECTORS["login_password_hints"]
    ):
        return None
    edits: uidevice.Selector = d(className="android.widget.EditText")
    if edits.count < 2:
        return None
    return edits[0], edits[1]


def _login_failure(
    d: uidevice.Device, message: str, error: type[RuntimeError] = RuntimeError, dump_name: str = "login"
) -> NoReturn:
    """Save a debug dump of the screen (the login screen, unless `dump_name` says otherwise), and raise."""
    diagnostics.dump_debug(d, dump_name)
    raise error(message)


def _raise_if_challenge(d: uidevice.Device) -> None:
    c: str | None
    if c := _challenge_present(d):
        _login_failure(d, f"Instagram wants a human: '{c}' screen; see {config.DEBUG_DIR}")


@versioned
def ensure_logged_in(d: uidevice.Device) -> None:
    """If the login screen is showing, fill credentials from the environment and log in.

    Returns once we are (or became) logged in. Raises RuntimeError on a 2FA/challenge
    screen so the caller can abort and a human can finish it.
    """
    _ensure_installed(d)
    _launch_to_foreground(d)
    check_restricted(d)  # before the stray-alert "OK" below can dismiss a block's dialog
    # Stray "Enter your password" style alert from a previous attempt.
    ok: uidevice.Selector = d(text=SELECTORS["stray_alert_ok_text"])
    if ok.exists(timeout=1):
        ok.click()
        device.human_pause()
    _raise_if_challenge(d)
    update: str | None
    if update := _update_required(d):
        _update_instagram(d, update)
    existing: uidevice.Selector = d(text=SELECTORS["welcome_existing_profile_text"])
    if existing.exists(timeout=1):
        # Logged-out "Join Instagram" welcome screen (fresh install, or an invalidated session) —
        # neither a login form nor a login_page_marker, so it must be tapped through first or the
        # check below mistakes it for an already-live session.
        log("logged-out welcome screen detected; tapping through to the login form")
        existing.click()
        device.human_pause(1.5, 2.5)
    form: tuple[uidevice.Selector, uidevice.Selector] | None = _login_form(d)
    if not form:
        if device.first(d, text=SELECTORS["login_page_markers"]):
            _login_failure(d, f"login page shown but form not recognised; see {config.DEBUG_DIR}")
        # No login screen, so the session is live, provided Instagram is still up: a build that
        # crashes at startup is in front just long enough for the check above, then gone (seen live
        # with 400.0.0.49.68), and every check since found nothing because nothing was there.
        if not device.in_foreground(d):
            _login_failure(
                d,
                f"{config.IG_PKG} left the foreground right after launch (crashing at startup?)",
                DeviceNotReady,
            )
        return
    _submit_login(d, form)


def _ensure_installed(d: uidevice.Device) -> None:
    """Install Instagram if it's missing and IG_AUTO_INSTALL allows it, else raise. A version already
    read on this connection means it's installed, with no call to the device."""
    if device.instagram_version(d) or device.is_installed(d):
        return
    if not config.IG_AUTO_INSTALL:
        raise RuntimeError(f"{config.IG_PKG} is not installed on the device; adb install it first")
    log(f"{config.IG_PKG} not installed; fetching and installing")
    install.install_instagram(d)
    if not device.is_installed(d):
        raise DeviceNotReady(f"{config.IG_PKG} still not present after install")


def _launch_to_foreground(d: uidevice.Device, failure: str | None = None, dump_name: str = "login") -> None:
    """Launch Instagram, retrying until it's in front; else save a dump and raise DeviceNotReady with
    `failure`."""
    device.launch_app(d)
    device.human_pause(4, 6)
    attempt: int
    for attempt in range(3):
        if device.in_foreground(d):
            return
        log(f"WARN: {config.IG_PKG} not foregrounded yet (attempt {attempt}); retrying launch")
        device.launch_app(d)
        device.human_pause(3, 5)
    # Without this check, every screen-detection call after this trivially finds nothing (we're
    # still on the home screen) and ensure_logged_in() falls through to "no login screen; assume
    # session is live" — a false positive that leaves the caller thinking it's logged in.
    _login_failure(
        d,
        failure or f"could not bring {config.IG_PKG} to the foreground; see {config.DEBUG_DIR}",
        DeviceNotReady,
        dump_name,
    )


def _submit_login(d: uidevice.Device, form: tuple[uidevice.Selector, uidevice.Selector]) -> None:
    """Fill the login form from the environment, submit it, and check where that led."""
    if not (config.IG_USERNAME and config.IG_PASSWORD):
        _login_failure(d, "login screen shown but IG_USERNAME/IG_PASSWORD not set")
    diagnostics.capture_screen(d, "login")  # before typing, so no credentials end up in it
    user_field: uidevice.Selector
    pw_field: uidevice.Selector
    user_field, pw_field = form
    log("login screen detected; entering credentials as", config.IG_USERNAME)
    user_field.click()
    device.human_pause(0.5, 1.2)
    user_field.set_text(config.IG_USERNAME)
    device.human_pause(1, 2)
    pw_field.click()
    device.human_pause(0.5, 1.2)
    pw_field.set_text(config.IG_PASSWORD)
    device.human_pause(1, 2)
    btn: uidevice.Selector | None = device.first(
        d, description=SELECTORS["login_button_texts"], text=SELECTORS["login_button_texts"]
    )
    if btn:
        btn.click()
    else:
        d.press("enter")
    log("submitted login; waiting")
    device.human_pause(10, 14)
    _raise_if_challenge(d)
    _dismiss_interstitials(d)
    if _login_form(d):
        _login_failure(d, f"still on login screen after submit (wrong password?); see {config.DEBUG_DIR}")
    log("logged in")
    device.ensure_foreground(d)


def _wait_until(pred: Callable[[], bool]) -> bool:
    """Poll `pred`, up to six tries two seconds apart: cold starts can take a while to build a screen."""
    for _ in range(6):
        if pred():
            return True
        time.sleep(2)
    return False


@versioned
def _on_following_feed(d: uidevice.Device) -> bool:
    t: uidevice.Selector = device.by_id(
        d, "following_title_id", anchored=True, text=SELECTORS["following_text"]
    )
    return t.exists(timeout=1)


@versioned
def open_following_feed(d: uidevice.Device) -> bool:
    _prepare_app(d)
    w: int
    h: int
    w, h = device.window_size(d)
    sw: uidevice.Selector = d(description=SELECTORS["feed_switcher_desc"])

    def attempt(n: int) -> bool:
        # The action bar hides while scrolled; pull back to the top so we can see where we are.
        switcher: bool = False
        on_following: bool = False
        for _ in range(12):
            if sw.exists(timeout=1):
                switcher = True
                break
            if _on_following_feed(d):
                on_following = True
                break
            d.swipe(w // 2, int(h * 0.3), w // 2, int(h * 0.8), duration=0.3)
            device.human_pause(0.8, 1.5)
        if on_following or _on_following_feed(d):
            if n > 0:
                diagnostics.capture_screen(d, "following_feed")
                return True  # we navigated here a moment ago; the screen just took a while
            # Left over from the last run: leave and re-enter so the feed is fresh.
            d.press("back")
            device.human_pause(2, 3)
            return False
        if not (switcher or sw.exists(timeout=3)):
            step_out(d)  # some other screen
            return False
        try:
            f: uidevice.Selector = d(text=SELECTORS["following_text"])
            tap: int
            for tap in range(4):  # taps get swallowed while the app is still warming up
                sw.click()
                if f.exists(timeout=5):
                    diagnostics.capture_screen(d, "feed_switch_menu")
                    break
                log(f"feed switch attempt {n}: switcher tap {tap} opened nothing")
            if f.exists(timeout=1):
                f.click()
                device.human_pause(3, 5)
                if _wait_until(lambda: _on_following_feed(d)):
                    diagnostics.capture_screen(d, "following_feed")
                    return True
                log(f"feed switch attempt {n}: clicked Following but title not found")
            else:
                diagnostics.dump_debug(d, f"feed_switch_menu{n}")
                d.press("back")
        except Exception as e:  # the header can scroll away between exists() and click()
            log("WARN: feed switcher click failed, retrying:", repr(e))
        return False

    return _navigate(
        d, attempt, "could not open Following feed; scraping whatever feed is showing", "feed_switch"
    )


@versioned
def open_home_feed(d: uidevice.Device) -> bool:
    """The FEED_MODE=home alternative to open_following_feed(): navigate to (and stay on) the
    algorithmic Home feed. No switcher involved — just the bottom tab bar's own Home tab, tapped
    directly.

    Deliberately does NOT mirror open_following_feed()'s "leave and re-enter if already there" —
    confirmed live (2026-09-11): Home is the root of the app's back stack, so pressing back from
    it doesn't refresh anything, it triggers Android's "tap again to exit" and risks actually
    exiting the app on a second back press soon after. Already being on Home just means done."""
    _prepare_app(d)
    tab: uidevice.Selector = device.by_id(d, "home_tab_id", anchored=True)

    def attempt(n: int) -> bool:
        if on_home_feed(d):
            return True
        if not tab.exists(timeout=3):
            step_out(d)  # some other screen
            return False
        try:
            tab.click()
            device.human_pause(1.5, 2.5)
            if _wait_until(lambda: on_home_feed(d)):
                return True
            log(f"open home feed attempt {n}: tapped Home tab but feed not found")
        except Exception as e:  # the tab bar can be mid-transition between exists() and click()
            log("WARN: home tab click failed, retrying:", repr(e))
        return False

    return _navigate(d, attempt, "could not open Home feed", "home_feed_open")


def on_target_feed(d: uidevice.Device) -> bool:
    """True when the screen currently showing is the specific feed FEED_MODE selects, not just
    any feed at all."""
    return on_feed(d) and feed_is_target(d)


def feed_is_target(d: uidevice.Device) -> bool:
    """Given that a feed is showing, whether it's the one FEED_MODE selects: the Following and Home
    feeds are the only two the scraper ever intends to be on, and on_home_feed()'s bottom-tab-bar check
    tells them apart."""
    return on_home_feed(d) if config.FEED_MODE == "home" else not on_home_feed(d)


def open_target_feed(d: uidevice.Device) -> None:
    """Navigate to whichever feed FEED_MODE selects — what the scrape run and stories call to get
    onto (or back onto) the feed, so neither has to know which mode it's in beyond this dispatch. A
    failure to get there is logged (with a dump) by the feed's own opener; the run carries on."""
    if config.FEED_MODE == "home":
        open_home_feed(d)
    else:
        open_following_feed(d)


@versioned
def _on_following_list(d: uidevice.Device) -> bool:
    """The Following-list screen (reached via own profile -> "N following"), independent of
    whether the list itself has any rows on screen yet — this is the screen's own view pager,
    present as soon as the screen loads."""
    return device.by_id(d, "following_list_screen_id", anchored=True).exists(timeout=2)


@versioned
def open_own_following_list(d: uidevice.Device) -> bool:
    """Navigate from wherever the app is to the logged-in account's own Following list. Returns
    True once the list screen is confirmed on screen, False if navigation failed after a few
    attempts (dump saved) — mirrors open_following_feed()'s shape.

    Confirmed live against a real device (2026-09-11): if the app is already sitting on the list
    screen — left over from an earlier run, or from Android simply not having killed the activity
    — that scroll position is wherever the list was last left, not the top. Silently accepting it
    as "already there" made a second refresh collect only 9 of 30 followed accounts instead of a
    fresh scroll's 27+. So being on the screen already is never treated as done: leave (two backs,
    same as open_following_feed()'s own "leave and re-enter so the feed is fresh") and navigate
    back in via the normal tab -> link path, which always starts the list at row 0."""
    _prepare_app(d)
    tab: uidevice.Selector = device.by_id(d, "profile_tab_id", anchored=True)

    def attempt(n: int) -> bool:
        if _on_following_list(d):
            d.press("back")
            d.press("back")
            device.human_pause(2, 3)
            return False
        if not tab.exists(timeout=3):
            step_out(d)  # some other screen (e.g. left inside the list from a prior attempt)
            return False
        try:
            tab.click()
            device.human_pause(1.5, 2.5)
            diagnostics.capture_screen(d, "profile")
            link: uidevice.Selector = device.by_id(d, "following_link_id", anchored=True)
            if not link.exists(timeout=5):
                log(f"open following list attempt {n}: following link not found on profile")
                diagnostics.dump_debug(d, f"following_list_profile{n}")
                d.press("back")
                return False
            link.click()
            device.human_pause(1.5, 2.5)
            if _on_following_list(d):
                return True
            log(f"open following list attempt {n}: list screen not detected after tap")
        except Exception as e:  # a node can scroll/disappear between exists() and click()
            log("WARN: following-list navigation click failed, retrying:", repr(e))
        return False

    return _navigate(d, attempt, "could not open own Following list", "following_list_open")


@versioned
def scrape_following_list(d: uidevice.Device) -> list[str] | None:
    """Scroll the already-open Following list from wherever it starts, collecting every distinct
    username, and return them in first-seen order. Stops after FOLLOWING_LIST_EMPTY_LIMIT
    consecutive screens with no new username (list exhausted), same shape as the main feed's
    empty-streak detection. Returns None rather than [] when nothing was collected at all — almost
    certainly a navigation/selector failure, not "this account follows nobody" — so the caller can
    tell the two apart and refuse to replace a possibly-good existing list with an empty one."""
    collected: dict[str, None] = {}  # dict for its insertion-order + O(1) membership
    screens: int
    empty_streak: int
    screens = empty_streak = 0
    while screens < config.MAX_FOLLOWING_SCROLLS:
        xml: str = d.dump_hierarchy()
        diagnostics.capture_screen(d, "following_list", xml)
        names: list[str] = parsing.parse_following_list(xml)
        if screens == 0 and not names:
            diagnostics.dump_debug(d, "following_list_first", xml=xml)
            log("no usernames parsed on first Following-list screen — selectors probably need updating")
        new: int = 0
        n: str
        for n in names:
            if n not in collected:
                collected[n] = None
                new += 1
        empty_streak = 0 if new else empty_streak + 1
        if empty_streak >= config.FOLLOWING_LIST_EMPTY_LIMIT:
            break
        device.human_scroll_list(d)
        device.human_pause(config.SCROLL_PAUSE_MIN, config.SCROLL_PAUSE_MAX)
        screens += 1
    return list(collected) if collected else None


def refresh_following_list(d: uidevice.Device, con: sqlite3.Connection) -> str | None:
    """Navigate to the own Following list, scrape it in full, and replace the stored allowlist
    with exactly what was found — so an unfollow is reflected simply by that username's row no
    longer existing after this runs. If the refresh fails (nothing collected, or navigation never
    reached the list), the existing stored list (if any) is left untouched rather than wiped, and
    db.needs_following_refresh() will keep returning True so the next run tries again. A refresh far
    shorter than the stored list is held back (db.store_following()); the run warning for it is
    returned."""
    if not open_own_following_list(d):
        return None
    usernames: list[str] | None = scrape_following_list(d)
    if not usernames:
        log("WARN: following-list refresh collected nothing; keeping the existing list")
        return None
    held: tuple[int, int] | None
    if held := db.store_following(con, usernames):
        warning: str = (
            f"Following list refresh found {held[0]} of {held[1]} stored accounts; kept the stored list"
            " (`scraper.py following --accept` takes the new one)"
        )
        log(f"WARN: {warning}")
        return warning
    log(f"following list refreshed: {len(usernames)} accounts")
    return None


@versioned
def _sheet_open(d: uidevice.Device) -> bool:
    descriptions: list[str] = [SELECTORS["copy_link_desc"], *SELECTORS["sheet_markers_desc"]]
    return bool(
        device.match(d, "description", descriptions, 0.3)
        or device.match(d, "text", SELECTORS["sheet_markers_text"], 0.3)
    )


@versioned
def close_sheets(d: uidevice.Device, max_back: int = 2) -> bool:
    """Back out of any open share/bottom sheet without touching its contents."""
    sheet: bool | None = None  # the last look, while nothing has changed the screen since
    i: int
    for i in range(max_back):
        sheet = _sheet_open(d)
        if not sheet or not device.in_foreground(d):
            break
        if i > 0 and on_feed(d):
            break  # feed rows visible: the marker is a false positive, another Back would exit
        d.press("back")
        sheet = None
        device.human_pause(1.5, 2)
    if device.ensure_foreground(d):
        log("WARN: left Instagram while closing a sheet; relaunched")
        sheet = None
    return not (_sheet_open(d) if sheet is None else sheet)


@versioned
def on_feed(d: uidevice.Device) -> bool:
    """True when a feed list with post rows is showing (title bars hide while scrolled, so
    they are not a reliable signal)."""
    return device.by_id(d, "share_id").exists(timeout=0.5) or device.by_id(d, "header_id").exists(timeout=0.5)


@versioned
def on_home_feed(d: uidevice.Device) -> bool:
    """The Home feed keeps the bottom tab bar; the Following screen does not."""
    return device.by_id(d, "home_tab_id").exists(timeout=0.5)


@versioned
def back_to_feed(d: uidevice.Device, tries: int = 2) -> bool:
    """If a tap opened a profile/hashtag/etc., back out until a feed is showing again. Never
    backs out of the app: if we somehow left it, relaunch instead."""
    for _ in range(tries):
        if device.ensure_foreground(d):
            return on_feed(d)
        if on_feed(d) and not _sheet_open(d):
            return True
        d.press("back")
        device.human_pause(1, 1.5)
    return on_feed(d)
