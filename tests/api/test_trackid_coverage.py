"""Tests for server/api/trackid/coverage.py — time coverage of a set (pure)."""

from trackid.coverage import compute_time_coverage, resolve_time_coverage

MIN = 60_000


def test_half_of_the_set_identified():
    # 50 min identified on a 100 min set = 50 %.
    assert compute_time_coverage(100 * MIN, [(0, 30 * MIN), (60 * MIN, 80 * MIN)]) == 0.5


def test_overlaps_are_counted_once():
    assert compute_time_coverage(100 * MIN, [(0, 40 * MIN), (20 * MIN, 50 * MIN)]) == 0.5


def test_intervals_clipped_to_duration():
    assert compute_time_coverage(10 * MIN, [(5 * MIN, 30 * MIN), (-MIN, MIN)]) == 0.6


def test_unknown_without_duration_or_timing():
    assert compute_time_coverage(None, [(0, MIN)]) is None
    assert compute_time_coverage(0, [(0, MIN)]) is None
    assert compute_time_coverage(10 * MIN, [(0, MIN), (2 * MIN, None)]) is None


def test_no_track_is_zero():
    assert compute_time_coverage(10 * MIN, []) == 0.0


def test_payload_rate_wins_and_is_clamped():
    assert resolve_time_coverage(0.42, 10 * MIN, [(0, 10 * MIN)]) == 0.42
    assert resolve_time_coverage(1.3, None, []) == 1.0


def test_fallback_on_timecodes_when_payload_absent():
    assert resolve_time_coverage(None, 10 * MIN, [(0, 5 * MIN)]) == 0.5
