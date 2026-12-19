"""Settings, read from the environment once at import. Code reads them as config.NAME at call
time, so tests can monkeypatch any of them."""

import os
from collections.abc import Mapping
from pathlib import Path

from shared import control, env
from shared.fileenv import env_secret


def env_choice(
    name: str, default: str, allowed: tuple[str, ...], environ: Mapping[str, str] = os.environ
) -> str:
    """The environment variable `name`, trimmed and lowercased, when it's one of `allowed`; otherwise
    `default`, with a warning for a value that isn't."""
    value: str = environ.get(name, default).strip().lower()
    if value not in allowed:
        print(f"WARN: unknown {name} {value!r}; falling back to {default}", flush=True)
        return default
    return value


def env_flag(name: str, default: bool, environ: Mapping[str, str] = os.environ) -> bool:
    """The environment variable `name` as a switch: on for 1/true/yes/on, off for 0/false/no/off or
    empty (any case); otherwise `default`, with a warning for a value that is neither."""
    value: str = environ.get(name, "1" if default else "0").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off", ""):
        return False
    print(f"WARN: unknown {name} {value!r}; falling back to {int(default)}", flush=True)
    return default


ADB_ADDR: str = os.environ.get("ADB_ADDR", "127.0.0.1:5555")  # redroid's forwarded ADB port
DB_PATH: str = env.env_db_path()  # the feed server reads DB_PATH, MEDIA_DIR and POLL_MAX_HOURS the same way
# Manual control files (instadroid/control.py): manual.lock holds scheduled runs back, scrape-now cuts
# the wait short. Defaults to the database directory, which the feed server and the host share. The
# feed server reads the same three settings through the same shared/control.py functions.
CONTROL_DIR: Path = control.env_control_dir(DB_PATH)
LOCK_MAX_HOURS: float = control.env_lock_max_hours()  # an older lock counts as forgotten; 0 = never
RUN_NOW_MIN_MINUTES: float = control.env_run_now_min_minutes()  # rate limit for scrape-now
CONTROL_POLL_SECONDS: float = 30.0  # how often a sleeping or locked loop checks the control files
MEDIA_DIR: Path = env.env_media_dir()
DEBUG_DIR: Path = Path(os.environ.get("DEBUG_DIR", "/debug"))
POLL_MIN_H: float = float(os.environ.get("POLL_MIN_HOURS", "2.5"))
POLL_MAX_H: float = env.env_poll_max_hours()
# Which feed to scrape. "chrono" (default): the real chronological Following feed, reached via the
# switcher — see navigation.open_following_feed(). "home": deliberately stay on the algorithmic Home feed
# instead and skip the switcher navigation entirely — e.g. pair with FOLLOWING_REFRESH_DAYS's
# allowlist to filter Home's suggested content rather than fighting the switcher for it. Any other
# value falls back to "chrono" (logged once at import).
FEED_MODE: str = env_choice("FEED_MODE", "chrono", ("chrono", "home"))
MAX_SCROLLS: int = int(os.environ.get("MAX_SCROLLS", "25"))
STOP_AFTER_SEEN: int = int(os.environ.get("STOP_AFTER_SEEN", "4"))
RETAIN_DAYS: int = int(os.environ.get("RETAIN_DAYS", "60"))  # 0 disables deletion
# How long the swipe gesture itself takes (a fling scrolls several screens and skips posts) and
# how long to sit idle between scrolls (both randomized within their range, like a human thumb).
SCROLL_SWIPE_MIN: float = float(os.environ.get("SCROLL_SWIPE_MIN", "0.6"))
SCROLL_SWIPE_MAX: float = float(os.environ.get("SCROLL_SWIPE_MAX", "1.0"))
SCROLL_PAUSE_MIN: float = float(os.environ.get("SCROLL_PAUSE_MIN", "1.5"))
SCROLL_PAUSE_MAX: float = float(os.environ.get("SCROLL_PAUSE_MAX", "4.0"))
MEDIA_QUALITY: int = int(os.environ.get("MEDIA_QUALITY", "95"))  # encoder quality for saved images
# Format for every saved image (post crops, carousel slides, avatars, stories). WebP measured ~36%
# smaller than JPEG at quality 95 and ~56% smaller at 90, re-encoding real crops (2026-09-14). Files
# already written keep their extension and stay valid after a switch, since the database stores each
# file name. An unrecognized value falls back to webp.
MEDIA_FORMATS: dict[str, tuple[str, str]] = {
    "webp": (".webp", "WEBP"),
    "jpeg": (".jpg", "JPEG"),
}  # format -> (extension, Pillow format)
MEDIA_FORMAT: str = env_choice("MEDIA_FORMAT", "webp", tuple(MEDIA_FORMATS))
# Every extension saved media can have (retention and the avatar sweep look for each): keep a format in
# MEDIA_FORMATS as long as files written in it may still exist.
MEDIA_EXTS: tuple[str, ...] = tuple(ext for ext, _ in MEDIA_FORMATS.values())
# Either can come from a file instead (IG_USERNAME_FILE / IG_PASSWORD_FILE, e.g. a Docker secret).
IG_USERNAME: str = env_secret("IG_USERNAME")
IG_PASSWORD: str = env_secret("IG_PASSWORD")
IG_PKG: str = "com.instagram.android"
# If the device has no Instagram installed, navigation.ensure_logged_in() fetches it with apkeep (built into
# the image, see Dockerfile) and adb-installs it, instead of just raising — this is what lets the
# service recover on its own from a fresh /data volume or the /data/system-reset scenario in
# docs/INCIDENTS.md, where Instagram's package registration was orphaned but the app itself wasn't touched.
# Off (0/false/no) falls back to the original behavior: raise and require a manual `adb install`.
IG_AUTO_INSTALL: bool = env_flag("IG_AUTO_INSTALL", True)
# On the first connect after a start, wait for Android to finish booting (up to BOOT_WAIT_SECONDS) and
# tune the device (instadroid/tune.py): idempotent, one adb round trip. Off (0/false/no) skips the tuning;
# the boot wait always runs, and `scraper.py tune` tunes regardless.
TUNE_ON_CONNECT: bool = env_flag("TUNE_ON_CONNECT", True)
BOOT_WAIT_SECONDS: float = float(os.environ.get("BOOT_WAIT_SECONDS", "600"))
# Force one Instagram version profile: a directory under igprofiles/ ("v424", or just "424"). Empty (the
# default) = the highest profile at or below the installed Instagram version, chosen on every connect.
# Profiles exist only where Instagram changed something. See docs/PROFILES.md.
IG_PROFILE: str = os.environ.get("IG_PROFILE", "").strip()
# Override the Instagram build auto-install and `scraper.py install` fetch. Empty = igprofiles.DEFAULT_BUILD
# (see igprofiles.default_build()); "latest" = the newest on APKPure.
IG_APK_VERSION: str = os.environ.get("IG_APK_VERSION", "").strip()
APK_CACHE_DIR: Path = Path(os.environ.get("APK_CACHE_DIR", "/apk"))
APK_FETCH_TIMEOUT: float = float(os.environ.get("APK_FETCH_TIMEOUT", "300"))  # apkeep's own download
# redroid's /data snapshots (scripts/snapshot-android-data.sh), mounted read-only. `scraper.py install`
# refuses, and the forced-update replace warns, when the newest is older than SNAPSHOT_MAX_DAYS or
# there is none. 0 disables the check.
SNAPSHOT_DIR: Path = Path(os.environ.get("SNAPSHOT_DIR", "/snapshots"))
SNAPSHOT_MAX_DAYS: float = float(os.environ.get("SNAPSHOT_MAX_DAYS", "7"))
DEBUG_KEEP: int = 12  # debug dump pairs to retain; older ones are pruned on every new dump
# Profile development (`new-profile baseline`): when set, every screen the scraper visits
# is also saved here as a numbered hierarchy + screenshot pair (up to CAPTURE_PER_SCREEN of each
# screen, plus every failure dump), never pruned, for `new-profile check`. Empty = off.
PROFILE_CAPTURE_DIR: str = os.environ.get("PROFILE_CAPTURE_DIR", "").strip()
CAPTURE_PER_SCREEN: int = 3
# Development only: when set, each run's screens and actions are recorded as a tape in a folder of its
# own under this directory (instadroid/recording.py), at the cost of extra device round trips. Empty = off.
RECORD_DIR: str = os.environ.get("RECORD_DIR", "").strip()
DEBUG_RETAIN_DAYS: float = float(os.environ.get("DEBUG_RETAIN_DAYS", "7"))  # 0 disables age-based pruning
# How much of a filtered logcat to keep per device failure (see diagnostics.save_failure_logcat()).
LOGCAT_TAIL_LINES: int = int(os.environ.get("LOGCAT_TAIL_LINES", "2000"))
LOGCAT_TIMEOUT: float = 30.0  # seconds for `adb logcat -d`
PERMALINK_RETRIES: int = int(
    os.environ.get("PERMALINK_RETRIES", "2")
)  # extra share-sheet passes after the first
# Backfill: when a post stored under a hash id (no permalink) is back on screen, try Copy link again, at
# most PERMALINK_BACKFILL_PER_RUN times a run (each is a share-sheet round trip; 0 disables) and
# PERMALINK_BACKFILL_TRIES times per post across runs (posts.permalink_attempts).
PERMALINK_BACKFILL_PER_RUN: int = int(os.environ.get("PERMALINK_BACKFILL_PER_RUN", "3"))
PERMALINK_BACKFILL_TRIES: int = int(os.environ.get("PERMALINK_BACKFILL_TRIES", "3"))
SHARE_TAP_TRIES: int = int(
    os.environ.get("SHARE_TAP_TRIES", "2")
)  # taps on the share button before giving up
CAPTION_EXPAND_TRIES: int = int(
    os.environ.get("CAPTION_EXPAND_TRIES", "2")
)  # taps on a truncated caption's "more"
CLIPBOARD_TIMEOUT: float = float(
    os.environ.get("CLIPBOARD_TIMEOUT", "6.0")
)  # seconds to poll the clipboard for
MAX_CAROUSEL_SLIDES: int = int(os.environ.get("MAX_CAROUSEL_SLIDES", "10"))
VIDEO_SETTLE_SECONDS: float = float(
    os.environ.get("VIDEO_SETTLE_SECONDS", "1.5")
)  # let autoplay/overlay settle
AVATAR_REFRESH_DAYS: int = int(os.environ.get("AVATAR_REFRESH_DAYS", "14"))
MEDIA_MAX_MB: float = float(os.environ.get("MEDIA_MAX_MB", "0"))  # 0 disables the size-based retention cap
# Database backups (instadroid/backup.py): at the end of a run, when the newest backup in BACKUP_DIR is
# at least BACKUP_EVERY_HOURS old, keeping the newest BACKUP_KEEP. 0 hours disables the automatic ones.
# The default directory sits next to the database, which guards against corruption and bad
# migrations, not disk loss: point it at another mount for that.
BACKUP_DIR: str = os.environ.get("BACKUP_DIR", "/db/backups")
BACKUP_EVERY_HOURS: float = float(os.environ.get("BACKUP_EVERY_HOURS", "24"))
BACKUP_KEEP: int = int(os.environ.get("BACKUP_KEEP", "7"))
# Apply a suspected rename without a person, once the Following list bears it out (db.confirmed_renames()):
# the new username is on the list and the old one isn't. Off by default: a wrong merge joins two accounts'
# histories for good, and no rename has been seen on a device yet. Needs FOLLOWING_REFRESH_DAYS.
RENAME_AUTO_APPLY: bool = env_flag("RENAME_AUTO_APPLY", False)
MAX_STORIES_PER_RUN: int = int(os.environ.get("MAX_STORIES_PER_RUN", "10"))
# Read each stored story frame's text with tesseract at the end of a run (ocr.py), into the stories feed
# and /browse's search. Off by default: tesseract peaks near 72MiB beside the scraper in the app
# container's 256m, and needs the image built with it. STORY_OCR_LANG is tesseract's -l, e.g. "eng+deu" (each needs its traineddata).
STORY_OCR: bool = env_flag("STORY_OCR", False)
STORY_OCR_LANG: str = os.environ.get("STORY_OCR_LANG", "eng")
TIME_DISTRIBUTION: str = env_choice("TIME_DISTRIBUTION", "uniform", ("uniform", "lognormal", "daynight"))
# The device's timezone: DEVICE_TIMEZONE, else TZ (the zone the feeds show times in). Tuning applies it
# to the device (tune.py), bare dates Instagram shows are read in it, and it's "local"
# for the daynight distribution below. Empty = the device's own timezone is left alone and both are
# UTC. It should match where the account's network traffic appears to originate (README, "Staying
# under the radar"), which is what DEVICE_TIMEZONE is for when that isn't TZ.
DEVICE_TIMEZONE: str = env.env_device_timezone()
DAYNIGHT_QUIET_START: int = int(os.environ.get("DAYNIGHT_QUIET_START", "0"))  # local hour, inclusive
DAYNIGHT_QUIET_END: int = int(os.environ.get("DAYNIGHT_QUIET_END", "6"))  # local hour, exclusive
# Consecutive screens with no identifiable post before a run treats the feed as lost: dump, reopen
# the feed once, and stop the run if it happens again. 0 disables.
EMPTY_SCREEN_LIMIT: int = int(os.environ.get("EMPTY_SCREEN_LIMIT", "3"))
# Followed-accounts allowlist: periodically re-scrape the logged-in account's own Following list
# and drop any post from a username not on it — filters the suggested/algorithmic posts that leak
# in when navigation.open_following_feed() can't open the switcher and falls back to Home (see README). 0
# disables the whole feature (no navigation, no filtering) — it costs extra in-app navigation per
# refresh and is a real behavior change (dropping posts), so it's opt-in. Once enabled, filtering
# only takes effect after the first successful refresh — an empty/never-populated list means "not
# initialized yet," not "you follow nobody," so nothing is dropped until real data exists.
FOLLOWING_REFRESH_DAYS: int = int(os.environ.get("FOLLOWING_REFRESH_DAYS", "0"))
# A refresh that finds fewer than this percent of the stored list's accounts is held back, not stored,
# with an alert (db.store_following()): a partial scroll or a restricted account looks like a mass
# unfollow. `scraper.py following --accept` takes it if it's real. 0 disables.
FOLLOWING_SHRINK_PERCENT: float = float(os.environ.get("FOLLOWING_SHRINK_PERCENT", "50"))
# Higher than MAX_SCROLLS: device.human_scroll_list()'s deliberately shorter swipe (see its docstring)
# means more screens are needed to cover the same list.
MAX_FOLLOWING_SCROLLS: int = int(os.environ.get("MAX_FOLLOWING_SCROLLS", "60"))
# Consecutive Following-list screens with no new username before the scroll stops (list exhausted).
FOLLOWING_LIST_EMPTY_LIMIT: int = int(os.environ.get("FOLLOWING_LIST_EMPTY_LIMIT", "3"))
# Minutes to wait before retrying after a transient device failure (see device.is_transient()) instead of
# sleeping a whole poll interval — one entry per retry, comma-separated; empty disables.
RETRY_DELAYS_MINUTES: list[float] = [
    float(x) for x in os.environ.get("RETRY_DELAYS_MINUTES", "2,5,15").split(",") if x.strip()
]
# After consecutive failed runs of any kind, the poll interval doubles per failure (1x, 2x, 4x, ...)
# up to this many hours, so a broken selector set or a build that crashes on launch costs one Instagram
# launch a day rather than eight; success resets it. Counted from the runs table, so a restart doesn't
# reset it. Transient failures still get RETRY_DELAYS_MINUTES first. 0 disables the backoff.
FAILURE_BACKOFF_MAX_HOURS: float = float(os.environ.get("FAILURE_BACKOFF_MAX_HOURS", "24"))
# The ceiling on Instagram launches: runs started in any 24h window, counted from the runs table
# whatever started them (the schedule, retries, scrape-now, `scraper.py once`, restarts). At the
# ceiling the loop waits for the oldest run in the window to age out. The default leaves room for the
# schedule (up to ~10 runs a day at POLL_MIN_HOURS=2.5) plus a retry ladder or two. 0 disables.
MAX_RUNS_PER_DAY: int = env.env_max_runs_per_day()
# 0 (default): on startup, wait out whatever's left of the poll interval since the last recorded run
# before scraping, so a `docker compose up`, recreate or crash-restart isn't an extra off-schedule
# scrape (see scrape.startup_wait_seconds()). 1: scrape immediately on every start, the old behavior.
SCRAPE_ON_STARTUP: bool = env_flag("SCRAPE_ON_STARTUP", False)
# Readers' refresh URLs, whitespace-separated, each requested after a run stores something new so the
# reader fetches now instead of waiting out its own poll interval or per-feed TTL (see
# scrape.ping_readers()). A URL is a GET unless prefixed with its method, `PUT:` or `POST:`, and a
# user:password in it is sent as basic auth: FreshRSS's "online cron" actualize URL as is, Miniflux's
# `PUT:https://user:password@host/v1/feeds/refresh`. Empty disables. It carries tokens, so it takes a
# _FILE variant.
READER_REFRESH_URLS: list[str] = env_secret("READER_REFRESH_URLS").split()
# Selector-drift canary: every run records cards/screen, the share of cards with a real (non-weak)
# caption, and the share flagged "complete" (see parsing.is_weak_caption(), post["complete"]). If a run's
# numbers fall below SELECTOR_DRIFT_THRESHOLD of the rolling average over the last
# SELECTOR_DRIFT_BASELINE_RUNS successful runs, a run warning is raised — catching an Instagram UI
# change (a moved resource-id, a changed card layout) well before parsing goes fully blank. Needs at
# least SELECTOR_DRIFT_MIN_RUNS prior successful runs with a nonzero baseline before it judges
# anything, so a fresh DB or a quiet account doesn't false-positive on its first few runs. 0 disables.
SELECTOR_DRIFT_BASELINE_RUNS: int = int(os.environ.get("SELECTOR_DRIFT_BASELINE_RUNS", "10"))
SELECTOR_DRIFT_MIN_RUNS: int = int(os.environ.get("SELECTOR_DRIFT_MIN_RUNS", "3"))
SELECTOR_DRIFT_THRESHOLD: float = float(os.environ.get("SELECTOR_DRIFT_THRESHOLD", "0.5"))
# Stop a run early once redroid's container memory reaches this percent of its mem_limit, read from
# the device's own cgroup (see device._redroid_memory()). Android's lmkd never reclaims here (it judges
# against the host's RAM, see docs/INCIDENTS.md), so the scraper has to back off itself: on 2026-09-14 a run
# at the old 2g limit OOM-killed Android processes and froze the host. 0 disables.
MEMORY_GUARD_PERCENT: float = float(os.environ.get("MEMORY_GUARD_PERCENT", "85"))
# Stop a run early once it has been going this many minutes, checked where the memory guard is (before
# stories and before every screen), so a degraded device (slow dumps, taps swallowed, every sheet
# retried) can't stretch one run across hours of Instagram use. A normal run takes 5-15 minutes. 0 disables.
RUN_MAX_MINUTES: float = float(os.environ.get("RUN_MAX_MINUTES", "30"))
# Failure alerts (instadroid/alerts.py). ALERT_URL is one or more whitespace-separated URLs, each sent an
# announcement per alert raised or resolved: an http(s) URL gets a POST (an ntfy topic URL works as is),
# any other scheme goes through Apprise (discord://, tgram://, matrix://, gotify://, mailto://, ...).
# They can carry tokens, so ALERT_URL_FILE works too. Empty = no push, but open
# alerts still appear in /instagram.xml and on /status. An alert is raised for a login challenge, for
# ALERT_FAILED_RUNS failed runs in a row (0 disables), and for no new post in ALERT_NO_POSTS_HOURS
# (0, the default, disables: a quiet feed isn't necessarily a broken one).
ALERT_URL: str = env_secret("ALERT_URL")
ALERT_FAILED_RUNS: int = int(os.environ.get("ALERT_FAILED_RUNS", "3"))
ALERT_NO_POSTS_HOURS: float = float(os.environ.get("ALERT_NO_POSTS_HOURS", "0"))
ALERT_TIMEOUT: float = float(os.environ.get("ALERT_TIMEOUT", "10.0"))
# A dead-man's switch: GETed after every successful run (a healthchecks.io check, an Uptime Kuma push
# monitor), so a monitor that stops hearing from it notices a host, Docker or scraper that's down, which
# ALERT_URL can't report. Bounded by ALERT_TIMEOUT. It can carry a token, so HEARTBEAT_URL_FILE works too.
HEARTBEAT_URL: str = env_secret("HEARTBEAT_URL")
# Per refresh URL. FreshRSS answers its actualize URL only after fetching every feed that's due (each
# per-account feed from /opml is one), so this is a whole refresh's worth, not one round trip.
READER_REFRESH_TIMEOUT: float = float(os.environ.get("READER_REFRESH_TIMEOUT") or "60.0")
