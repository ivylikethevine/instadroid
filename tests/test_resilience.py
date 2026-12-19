"""A run that meets empty screens, device failures and repeated failures: when it reopens the feed, stops,
retries or backs off."""

import sqlite3

import adbutils
import pytest
from instadroid import config, db, device, scrape
from uiautomator2.exceptions import HTTPError, LaunchUiAutomationError, UiObjectNotFoundError

from tests.deviceflows import feed_device, following_screen, run_caps
from tests.fakedevice import FakeDevice
from tests.support import record_drift_baseline

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("fast_offline")


def empty_feed_device() -> FakeDevice:
    """feed_device() whose Following feed shows no cards, however far it scrolls."""
    d: FakeDevice = feed_device()
    d.screens["following"] = following_screen(cards=[])
    d.scroll = {}
    return d


def _dumps() -> list[str]:
    return sorted(p.name.removesuffix("_hierarchy.xml") for p in config.DEBUG_DIR.glob("*_hierarchy.xml"))


def test_empty_screens_reopen_the_feed_once_then_stop_the_run(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_caps(monkeypatch, stories=0, scrolls=25)
    monkeypatch.setattr(config, "EMPTY_SCREEN_LIMIT", 3)
    d: FakeDevice = empty_feed_device()

    stats: scrape.RunStats = scrape.scrape_once(d, con)

    assert len(d.swipes) == 4  # 3 empty screens, reopen, 3 more, stop — not all 25
    assert d.history.count("menu") == 3  # the run's two opens (as below) plus exactly one reopen
    assert _dumps() == ["empty_feed0", "empty_feed1", "last"]
    warning: str | None = stats["metrics"].get("warning")
    assert warning is not None
    assert "reopened the feed" in warning
    assert "stopped early" in warning
    assert d.presses[-1] == "home"  # still leaves the app in a natural state


def test_empty_screen_guard_can_be_disabled(con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    run_caps(monkeypatch, stories=0, scrolls=5)
    monkeypatch.setattr(config, "EMPTY_SCREEN_LIMIT", 0)
    d: FakeDevice = empty_feed_device()

    metrics: db.RunMetrics = scrape.scrape_once(d, con)["metrics"]

    assert len(d.swipes) == 5
    assert d.history.count("menu") == 2  # no reopen
    assert metrics.get("warning") is None
    assert metrics.get("cards_per_screen") == 0.0
    assert metrics.get("share_captioned") == 0.0
    assert metrics.get("share_complete") == 0.0


def test_scrape_once_flags_selector_drift_against_seeded_baseline(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_caps(monkeypatch, stories=0, scrolls=3)
    monkeypatch.setattr(config, "EMPTY_SCREEN_LIMIT", 0)
    record_drift_baseline(con)
    d: FakeDevice = empty_feed_device()  # every dump parses 0 cards — a stand-in for selectors gone stale

    warning: str | None = scrape.scrape_once(d, con)["metrics"].get("warning")
    assert warning is not None and "selector drift?" in warning


@pytest.mark.parametrize(
    "exc",
    [
        device.DeviceNotReady("could not bring com.instagram.android to the foreground"),
        adbutils.AdbError("device 127.0.0.1:5555 not online"),
        LaunchUiAutomationError("server quit unexpectly"),
        HTTPError("uiautomator jsonrpc unreachable"),
    ],
)
def test_device_failures_are_transient(exc: BaseException) -> None:
    assert device.is_transient(exc)


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Instagram wants a human: 'Confirm it's you' screen"),
        RuntimeError("still on login screen after submit (wrong password?)"),
        UiObjectNotFoundError("selector drifted"),
        ValueError("parse bug"),
    ],
)
def test_challenges_and_logic_errors_are_not_transient(exc: BaseException) -> None:
    assert not device.is_transient(exc)


@pytest.mark.usefixtures("poll_window")
def test_transient_failures_retry_on_the_short_schedule_then_fall_back_to_polling() -> None:
    err: adbutils.AdbError = adbutils.AdbError("offline")

    attempt: int
    seconds: float
    seconds, attempt = scrape.next_sleep_seconds(err, 0)
    assert attempt == 1 and 2 * 60 <= seconds <= 3 * 60
    seconds, attempt = scrape.next_sleep_seconds(err, attempt)
    assert attempt == 2 and 5 * 60 <= seconds <= 7.5 * 60
    seconds, attempt = scrape.next_sleep_seconds(err, attempt)  # retries exhausted
    assert attempt == 0 and seconds == 3 * 3600


@pytest.mark.parametrize("exc", [None, RuntimeError("Instagram wants a human: 'Enter the code' screen")])
def test_success_and_challenges_sleep_a_normal_poll_interval(
    exc: BaseException | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TIME_DISTRIBUTION", "uniform")
    monkeypatch.setattr(config, "RETRY_DELAYS_MINUTES", [2.0])
    attempt: int
    seconds: float
    seconds, attempt = scrape.next_sleep_seconds(exc, 0)
    assert attempt == 0 and seconds >= config.POLL_MIN_H * 3600


def test_repeated_failures_widen_the_poll_interval_up_to_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TIME_DISTRIBUTION", "uniform")
    monkeypatch.setattr(config, "RETRY_DELAYS_MINUTES", [])
    monkeypatch.setattr(config, "POLL_MIN_H", 3.0)
    monkeypatch.setattr(config, "POLL_MAX_H", 3.0)
    monkeypatch.setattr(config, "FAILURE_BACKOFF_MAX_HOURS", 24.0)
    err: RuntimeError = RuntimeError("no posts parsed")
    hours: list[float] = [scrape.next_sleep_seconds(err, 0, n)[0] / 3600 for n in (1, 2, 3, 4, 5, 40)]
    assert hours == [3.0, 6.0, 12.0, 24.0, 24.0, 24.0]  # 1x, 2x, 4x, then the cap
    assert scrape.next_sleep_seconds(None, 0, 0)[0] / 3600 == 3.0  # success: back to normal
    monkeypatch.setattr(config, "FAILURE_BACKOFF_MAX_HOURS", 0)
    assert scrape.next_sleep_seconds(err, 0, 5)[0] / 3600 == 3.0  # 0 disables
    # A transient failure still takes the retry ladder first, whatever the failure count.
    monkeypatch.setattr(config, "RETRY_DELAYS_MINUTES", [2.0])
    seconds: float
    attempt: int
    seconds, attempt = scrape.next_sleep_seconds(adbutils.AdbError("offline"), 0, 5)
    assert attempt == 1 and seconds <= 3 * 60


def test_empty_retry_schedule_disables_early_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "RETRY_DELAYS_MINUTES", [])
    _: float
    attempt: int
    _, attempt = scrape.next_sleep_seconds(adbutils.AdbError("offline"), 0)
    assert attempt == 0
