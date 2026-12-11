"""Time coverage of a DJ set — the share of its DURATION that is identified.

A set's "% identified" used to be ``identified_tracks / total_tracks``, which is
always ~100% (or 0%) because the TrackID import only stores identified tracks
(``merge_tracklist`` drops the unidentified portion). The meaningful figure is
the share of the set's TIME covered by identified tracks: 50 min identified on a
100 min set = 50%. TrackID computes exactly that as ``timeHitRate``.

``sets.time_hit_rate`` is the single stored value read by every surface. It holds
TrackID's own ``timeHitRate`` when the payload carries one, else the same ratio
recomputed from the track timecodes (measured on prod 2026-12-11 over 82k sets
having both: mean absolute gap 0.022, 87% within 5 points).

Pure module: stdlib only, no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable


def compute_time_coverage(
    duration_ms: int | None,
    intervals: Iterable[tuple[int | None, int | None]],
) -> float | None:
    """Share of ``duration_ms`` covered by the union of ``(start_ms, end_ms)``.

    Overlapping intervals are merged (never counted twice) and clipped to the
    set duration. Returns ``None`` (unknown) when the duration is missing or when
    any interval lacks a start or an end — a partial timeline would understate
    the coverage. A set with no interval at all is 0.0.
    """
    if not duration_ms or duration_ms <= 0:
        return None
    clipped: list[tuple[int, int]] = []
    for start, end in intervals:
        if start is None or end is None:
            return None
        lo = max(0, start)
        hi = min(duration_ms, end)
        if hi > lo:
            clipped.append((lo, hi))
    if not clipped:
        return 0.0
    clipped.sort()
    covered = 0
    cur_lo, cur_hi = clipped[0]
    for lo, hi in clipped[1:]:
        if lo <= cur_hi:
            cur_hi = max(cur_hi, hi)
        else:
            covered += cur_hi - cur_lo
            cur_lo, cur_hi = lo, hi
    covered += cur_hi - cur_lo
    return min(1.0, covered / duration_ms)


def resolve_time_coverage(
    payload_rate: float | None,
    duration_ms: int | None,
    intervals: Iterable[tuple[int | None, int | None]],
) -> float | None:
    """TrackID's ``timeHitRate`` when present (clamped to [0, 1]), else the
    coverage recomputed from the track timecodes."""
    if payload_rate is not None:
        try:
            return min(1.0, max(0.0, float(payload_rate)))
        except (TypeError, ValueError):
            pass
    return compute_time_coverage(duration_ms, intervals)
