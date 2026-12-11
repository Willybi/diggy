#!/usr/bin/env python
"""One-shot OPS backfill: fill ``sets.time_hit_rate`` (time coverage) where NULL.

``sets.time_hit_rate`` is the share of a set's DURATION that is identified — the
"% identified" every surface now displays (see ``trackid/coverage.py``). It is
written at the import funnel, but on 2026-12-11 only ~47k of ~140k TrackID root
sets carried it. This script fills the NULL rows, never overwriting a value:

  pass 1 — TrackID sets (``source='trackid'``): ``trackid_index.time_hit_rate``
           when the listing mirror has one, else the coverage recomputed from the
           set's own identified track timecodes (``timecode_ms``/``end_time_ms``
           vs ``duration_ms``; left NULL when any timing is missing);
  pass 2 — virtual dedup parents: the best-covered child (same rule as
           ``set_dedup_service.sync_parent_metadata``), run after pass 1.

No network. Convention: DRY-RUN by default, ``--apply`` to write, ``--limit N``
caps the sets scanned per pass. Idempotent (only NULL rows are touched), keyset by
``id``, committed every batch.

>>> ``--apply`` mutates rows. DUMP PROD FIRST (see docs/restore.md). <<<

Usage (from the VPS):
    docker compose exec api python scripts/backfill_set_coverage.py              # dry-run
    docker compose exec api python scripts/backfill_set_coverage.py --limit 500  # sample
    docker compose exec api python scripts/backfill_set_coverage.py --apply      # write
"""

import argparse
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api on path

from models import DJSet, SetTrack, TrackIdIndex
from sqlalchemy import String, cast, create_engine, func, select
from sqlalchemy.orm import Session
from trackid.coverage import compute_time_coverage

_BATCH = 1000

_engine = None


def _get_engine():
    """Lazy sync engine (mirrors the sibling OPS scripts: strip the +asyncpg driver)."""
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
        _engine = create_engine(url, pool_pre_ping=True)
    return _engine


def _bucket(rate: float) -> str:
    return f"{min(9, int(rate * 10)) * 10:>3}-{min(9, int(rate * 10)) * 10 + 10}%"


def fill_trackid_sets(session, *, apply: bool, limit: int | None) -> dict:
    """Pass 1 — TrackID sets with a NULL time_hit_rate."""
    stats = Counter()
    hist = Counter()
    after = 0
    while True:
        rows = session.execute(
            select(DJSet.id, DJSet.duration_ms, TrackIdIndex.time_hit_rate)
            .outerjoin(
                TrackIdIndex,
                cast(TrackIdIndex.trackid_id, String) == DJSet.external_id,
            )
            .where(
                DJSet.source == "trackid",
                DJSet.time_hit_rate.is_(None),
                DJSet.id > after,
            )
            .order_by(DJSet.id)
            .limit(_BATCH)
        ).all()
        if not rows:
            break
        after = rows[-1][0]
        need_tracks = [sid for sid, _, idx_rate in rows if idx_rate is None]
        intervals: dict[int, list] = defaultdict(list)
        if need_tracks:
            for sid, start, end in session.execute(
                select(SetTrack.set_id, SetTrack.timecode_ms, SetTrack.end_time_ms).where(
                    SetTrack.set_id.in_(need_tracks), SetTrack.is_id.is_(False)
                )
            ).all():
                intervals[sid].append((start, end))
        updates = []
        for sid, duration_ms, idx_rate in rows:
            stats["scanned"] += 1
            if idx_rate is not None:
                rate = min(1.0, max(0.0, idx_rate))
                stats["from_index"] += 1
            else:
                rate = compute_time_coverage(duration_ms, intervals.get(sid, []))
                if rate is None:
                    stats["unknown"] += 1
                    continue
                stats["computed"] += 1
            hist[_bucket(rate)] += 1
            updates.append({"id": sid, "time_hit_rate": rate})
        if apply and updates:
            session.bulk_update_mappings(DJSet, updates)
            session.commit()
        if limit is not None and stats["scanned"] >= limit:
            break
    stats["histogram"] = dict(sorted(hist.items()))
    return dict(stats)


def fill_virtual_parents(session, *, apply: bool, limit: int | None) -> dict:
    """Pass 2 — virtual parents with a NULL time_hit_rate: best child."""
    stats = Counter()
    after = 0
    while True:
        rows = session.execute(
            select(DJSet.id)
            .where(
                DJSet.is_virtual.is_(True),
                DJSet.time_hit_rate.is_(None),
                DJSet.id > after,
            )
            .order_by(DJSet.id)
            .limit(_BATCH)
        ).scalars().all()
        if not rows:
            break
        after = rows[-1]
        best = dict(
            session.execute(
                select(DJSet.parent_set_id, func.max(DJSet.time_hit_rate))
                .where(DJSet.parent_set_id.in_(rows))
                .group_by(DJSet.parent_set_id)
            ).all()
        )
        updates = []
        for pid in rows:
            stats["scanned"] += 1
            rate = best.get(pid)
            if rate is None:
                stats["unknown"] += 1
                continue
            stats["filled"] += 1
            updates.append({"id": pid, "time_hit_rate": rate})
        if apply and updates:
            session.bulk_update_mappings(DJSet, updates)
            session.commit()
        if limit is not None and stats["scanned"] >= limit:
            break
    return dict(stats)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fill sets.time_hit_rate (share of the set duration identified)."
    )
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument("--limit", type=int, default=None, help="cap sets scanned per pass")
    args = parser.parse_args()

    verb = "WROTE" if args.apply else "WOULD WRITE"
    with Session(_get_engine()) as session:
        p1 = fill_trackid_sets(session, apply=args.apply, limit=args.limit)
        print(f"[pass 1 · trackid sets] {verb}: {p1}")
        if not args.apply:
            print(
                "  (dry-run: pass 2 below only sees parents whose children ALREADY "
                "carry a value — it fills more after an --apply of pass 1)"
            )
        p2 = fill_virtual_parents(session, apply=args.apply, limit=args.limit)
        print(f"[pass 2 · virtual parents] {verb}: {p2}")
        if not args.apply:
            session.rollback()
            print("\nDry-run only — nothing written. Re-run with --apply (DUMP FIRST).")


if __name__ == "__main__":
    main()
