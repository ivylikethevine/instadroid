"""redroid memory housekeeping: force-stopping Instagram around a run, the memory guard, OOM kill reporting."""

import sqlite3
from collections.abc import Iterator
from typing import NoReturn

import pytest
from instadroid import (
    config,
    db,
    device,
    navigation,
    scrape,
    uidevice,
)

from tests.deviceflows import feed_device, run_caps
from tests.fakedevice import FakeDevice

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("fast_offline")


def test_force_stop_is_one_shell_call_and_best_effort() -> None:
    d: FakeDevice = feed_device(start="following")

    device.free_device_memory(d)

    assert d.shell_calls == [f"am force-stop {pkg}" for pkg in (*device.CACHED_APP_SWEEP, config.IG_PKG)]

    d.shell_replies = {"": RuntimeError("device offline")}
    device.force_stop(d, config.IG_PKG)  # must not raise


# --- memory guard ---------------------------------------------------------------------------------

MIB: int = 1024 * 1024


def cgroup_output(
    current_mib: int, max_mib: int | None = 3072, oom_kill: int = 0, inactive_file_mib: int = 0
) -> str:
    """memory.current, memory.max, memory.events, then (part of) memory.stat, as `cat` prints them."""
    limit: str = "max" if max_mib is None else str(max_mib * MIB)
    usage: int = (current_mib + inactive_file_mib) * MIB
    return (
        f"{usage}\n{limit}\nlow 0\nhigh 0\nmax 12\noom 3\noom_kill {oom_kill}\noom_group_kill 0\n"
        f"anon {current_mib * MIB}\nfile {inactive_file_mib * MIB}\ninactive_file {inactive_file_mib * MIB}\n"
    )


def with_cgroup(*readings: str) -> FakeDevice:
    """feed_device() answering the memory guard's cgroup read with successive `readings` (cgroup_output()
    strings); the last one repeats."""
    d: FakeDevice = feed_device()
    d.shell_replies = {"cat /sys/fs/cgroup/memory.current": list(readings)}
    return d


def test_redroid_memory_parses_the_cgroup_files() -> None:
    d: FakeDevice = with_cgroup(cgroup_output(1843, 3072, oom_kill=7))
    assert device._redroid_memory(d) == {"current": 1843 * MIB, "max": 3072 * MIB, "oom_kill": 7}
    unlimited: FakeDevice = with_cgroup(cgroup_output(500, None))
    unlimited_reading: device.MemoryReading | None = device._redroid_memory(unlimited)
    assert unlimited_reading is not None and unlimited_reading["max"] is None
    assert device._redroid_memory(feed_device()) is None  # no cgroup files: guard off


def test_redroid_memory_excludes_reclaimable_file_cache() -> None:
    # The live reading that stopped a run too early: 2756MiB counted, but ~600MiB was file cache.
    d: FakeDevice = with_cgroup(cgroup_output(2150, 3072, inactive_file_mib=606))
    reading: device.MemoryReading | None = device._redroid_memory(d)
    assert reading is not None and reading["current"] == 2150 * MIB
    assert device.MemoryGuard(d).exceeded() is None  # 70% of the limit, not 90%


def test_scrape_once_starts_and_ends_with_instagram_stopped(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_caps(monkeypatch, stories=0, scrolls=1)
    d: FakeDevice = feed_device()
    scrape.scrape_once(d, con)
    stops: list[int] = [i for i, c in enumerate(d.shell_calls) if c == f"am force-stop {config.IG_PKG}"]
    assert len(stops) == 2
    assert stops[0] == 0 or all(
        c.startswith("am force-stop") for c in d.shell_calls[: stops[0]]
    )  # first thing
    assert stops[1] > d.shell_calls.index("dumpsys package com.instagram.android")  # after the run


def test_scrape_once_still_stops_instagram_when_the_run_raises(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(d: uidevice.Device) -> NoReturn:
        raise device.DeviceNotReady("feed never opened")

    monkeypatch.setattr(navigation, "open_target_feed", boom)
    d: FakeDevice = feed_device()
    with pytest.raises(device.DeviceNotReady):
        scrape.scrape_once(d, con)
    assert d.shell_calls.count(f"am force-stop {config.IG_PKG}") == 2
    pkg: str
    for pkg in device.CACHED_APP_SWEEP:
        assert d.shell_calls.count(f"am force-stop {pkg}") == 2


def test_memory_guard_stops_the_run_before_the_limit(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MEMORY_GUARD_PERCENT", 85)
    run_caps(monkeypatch, stories=0)
    # start, before stories, first screen: fine; second screen check: 2700 of 3072 MiB is 88%.
    d: FakeDevice = with_cgroup(
        cgroup_output(900), cgroup_output(1200), cgroup_output(1500), cgroup_output(2700)
    )
    metrics: db.RunMetrics = scrape.scrape_once(d, con)["metrics"]
    warning: str | None = metrics.get("warning")
    assert warning is not None
    assert "stopped early: redroid memory at 2700 of 3072 MiB (MEMORY_GUARD_PERCENT=85)" in warning
    assert metrics.get("mem_peak_mb") == 2700
    assert metrics.get("oom_kills") == 0


def test_memory_guard_can_be_disabled(con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MEMORY_GUARD_PERCENT", 0)
    run_caps(monkeypatch, stories=0, scrolls=1)
    metrics: db.RunMetrics = scrape.scrape_once(with_cgroup(cgroup_output(3000)), con)["metrics"]
    assert not (metrics.get("warning") or "").startswith("stopped early")
    assert metrics.get("mem_peak_mb") == 3000  # still measured


def test_memory_guard_skips_stories_when_already_over(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_caps(monkeypatch, scrolls=1)
    metrics: db.RunMetrics = scrape.scrape_once(with_cgroup(cgroup_output(2900)), con)["metrics"]
    assert metrics.get("new_stories") == 0
    warning: str | None = metrics.get("warning")
    assert warning is not None
    assert "skipped stories: redroid memory at 2900 of 3072 MiB" in warning


def test_run_time_budget_stops_the_run_early(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "RUN_MAX_MINUTES", 30)
    run_caps(monkeypatch, stories=0)
    ticks: Iterator[float] = iter(
        [0.0, 10 * 60, 20 * 60, 31 * 60, 40 * 60]
    )  # start, stories, screen 0, 1, ...
    real: type[device.RunClock] = device.RunClock

    def fake_clock() -> device.RunClock:
        return real(lambda: next(ticks))

    monkeypatch.setattr(device, "RunClock", fake_clock)
    metrics: db.RunMetrics = scrape.scrape_once(feed_device(), con)["metrics"]
    warning: str | None = metrics.get("warning")
    assert warning is not None
    assert "stopped early: run has taken 31 min (RUN_MAX_MINUTES=30)" in warning
    monkeypatch.setattr(config, "RUN_MAX_MINUTES", 0)
    assert real(lambda: 10**9).exceeded() is None  # 0 disables


def test_oom_kills_during_a_run_are_reported(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_caps(monkeypatch, stories=0, scrolls=1)
    d: FakeDevice = with_cgroup(cgroup_output(900, oom_kill=7), cgroup_output(1000, oom_kill=9))
    metrics: db.RunMetrics = scrape.scrape_once(d, con)["metrics"]
    assert metrics.get("oom_kills") == 2
    warning: str | None = metrics.get("warning")
    assert warning is not None
    assert "redroid OOM-killed 2 Android process(es)" in warning


def test_redroid_memory_is_off_when_the_cgroup_read_itself_fails() -> None:
    d: FakeDevice = FakeDevice({}, "launcher", shell_replies={"": RuntimeError("adb: device offline")})
    assert device._redroid_memory(d) is None
    guard: device.MemoryGuard = device.MemoryGuard(d)
    assert guard.exceeded() is None and guard.peak_mb() is None and guard.oom_kills() is None
