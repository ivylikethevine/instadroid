"""Selector drift: a run's cards-per-screen compared with a baseline of recent successful runs."""

import sqlite3

import pytest
from instadroid import db

from tests.support import record_drift_baseline, record_run_ago


def _check(
    con: sqlite3.Connection, cards: float, captioned: float, complete: float, baseline_runs: int = 10
) -> str | None:
    """check_selector_drift() at the shipped defaults, but for `baseline_runs`."""
    return db.check_selector_drift(
        con, cards, captioned, complete, baseline_runs=baseline_runs, min_runs=3, threshold=0.5
    )


def test_selector_drift_flags_a_drop_below_the_baseline(con: sqlite3.Connection) -> None:
    record_drift_baseline(con)
    warning: str | None = _check(con, 1.0, 0.8, 0.9)
    assert warning is not None and "cards/screen 1.00 vs 4.00 baseline (5 runs)" in warning


@pytest.mark.parametrize(
    ("runs", "failed_run", "baseline_runs", "yields"),
    [
        (5, False, 10, (3.6, 0.75, 0.85)),
        (2, False, 10, (0.0, 0.0, 0.0)),  # below min_runs: nothing to judge against yet
        # A failed run has no parse stats (cards_per_screen NULL): it must not count toward, or break,
        # the baseline query.
        (4, True, 10, (3.6, 0.75, 0.85)),
        (5, False, 0, (0.0, 0.0, 0.0)),
    ],
    ids=["in line with the baseline", "too few baseline runs", "failed runs ignored", "turned off"],
)
def test_selector_drift_stays_silent(
    con: sqlite3.Connection,
    runs: int,
    failed_run: bool,
    baseline_runs: int,
    yields: tuple[float, float, float],
) -> None:
    record_drift_baseline(con, runs=runs)
    if failed_run:
        record_run_ago(con, 0, error="DeviceNotReady")
    assert _check(con, *yields, baseline_runs=baseline_runs) is None
