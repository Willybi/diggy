#!/usr/bin/env python
"""OPS export (READ-ONLY): the genre-classifier signals of catalog tracks as NDJSON.

WHY (C16 L5a) — the genre classifier (next lot) learns on Beatport-labeled tracks and
predicts the ~441k visible tracks without a Beatport genre. Both sides must use the
SAME signals, computed by ``workers.genre_signals.collect_signals`` (leave-one-out
built in). This script dumps them so the model can be trained / evaluated offline, and
the gold set re-scored, without any ad-hoc SQL.

STRICTLY READ-ONLY: every batch runs in its own transaction, declared ``READ ONLY`` on
PostgreSQL, and is ROLLED BACK — nothing is ever written nor committed. One transaction
per batch (not one for the whole run) so a multi-hour export never pins an old snapshot
(which would hold back autovacuum on ``catalog``).

POPULATIONS (exactly one):
  * ``--population beatport --sample N --seed S`` — a reproducible random sample of
    N labeled (``genre_source='beatport'``, ``genre_id`` set) VISIBLE tracks (training);
  * ``--population target`` — visible tracks WITHOUT a Beatport genre
    (``genre_source`` NULL or not 'beatport'), keyset by id: ``--after-id`` /
    ``--limit`` (catch-up salvos);
  * ``--ids-file PATH`` — explicit ids (comma / whitespace separated), e.g. the gold set.

OUTPUT (stdout) — one JSON object per track, ordered by id:
    {"catalog_id": 123, "groups": {"artist": {"<genre_id>": n, ...}, ...,
     "set_neighbours": {"<genre_id>": w}}, "knn": [genre_id, ...] | null,
     "deezer_album_genres": [str, ...] | [] | null, "n_sets": int,
     "raw": {"bpm", "bpm_source", "duration_ms", "release_date", "title",
             "has_deezer", "has_embedding"},
     "label": {"genre_id", "sub_genre_id"} | null}
JSON object keys are strings: genre ids come back as "12", not 12. Progress and the
final counters go to stderr.

COST — without KNN, a batch of ~1000 tracks is a dozen grouped SQL statements (the
heaviest: ``isrc_reg`` and ``album_label`` scan their whole key space, ``artist_mates``
fans out through big artists' sets). ``--knn`` adds ONE pgvector query PER embedded
track (~0.6 s each measured): only turn it on for small volumes (a training sample of a
few thousand, the gold set) on the VPS — never for the 441k target in one go.

Usage (from the VPS — ships in the image under api/):
    docker compose exec -T api python scripts/export_genre_signals.py \\
        --population beatport --sample 20000 --seed 7 > /tmp/train.ndjson
    docker compose exec -T api python scripts/export_genre_signals.py \\
        --population target --after-id 0 --limit 50000 > /tmp/target_0.ndjson
    docker compose exec -T api python scripts/export_genre_signals.py \\
        --ids-file /tmp/gold_ids.txt --knn > /tmp/gold.ndjson
"""

import argparse
import json
import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> models
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
)  # server/ -> workers

from models import CatalogEntry
from sqlalchemy import create_engine, or_, select, text
from sqlalchemy.orm import Session
from workers.genre_signals import collect_signals

_DEFAULT_BATCH = 500

_engine = None


def _get_engine():
    """Lazy sync engine (mirrors workers/db.py: strip the +asyncpg driver)."""
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
        _engine = create_engine(url, pool_pre_ping=True)
    return _engine


def _begin_read_only(session):
    """Open the batch transaction, READ ONLY where the dialect supports it."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SET TRANSACTION READ ONLY"))


def _visible():
    return CatalogEntry.hidden_reason.is_(None)


def _labeled():
    return (CatalogEntry.genre_source == "beatport") & CatalogEntry.genre_id.isnot(None)


def parse_ids(raw):
    """Ints out of a comma / whitespace separated text (blank and junk tokens skipped)."""
    return sorted({int(t) for t in re.split(r"[\s,;]+", raw) if t.strip().isdigit()})


def sample_beatport_ids(session, sample, seed):
    """Reproducible random sample of labeled visible ids (sorted)."""
    ids = sorted(
        session.execute(select(CatalogEntry.id).where(_labeled(), _visible())).scalars()
    )
    if sample is not None and sample < len(ids):
        ids = sorted(random.Random(seed).sample(ids, sample))
    return ids


def _target_page(session, after_id, size):
    return list(
        session.execute(
            select(CatalogEntry.id)
            .where(
                _visible(),
                or_(
                    CatalogEntry.genre_source.is_(None),
                    CatalogEntry.genre_source != "beatport",
                ),
                CatalogEntry.id > after_id,
            )
            .order_by(CatalogEntry.id)
            .limit(size)
        ).scalars()
    )


def _batches(session, args):
    """Yield id batches for the chosen population (each read in its own txn)."""
    size = args.batch_size
    if args.ids_file is not None:
        with open(args.ids_file, encoding="utf-8") as fh:
            ids = parse_ids(fh.read())
        for i in range(0, len(ids), size):
            yield ids[i : i + size]
        return
    if args.population == "beatport":
        _begin_read_only(session)
        ids = sample_beatport_ids(session, args.sample, args.seed)
        session.rollback()
        for i in range(0, len(ids), size):
            yield ids[i : i + size]
        return
    # target: keyset by id
    after, remaining = args.after_id, args.limit
    while remaining is None or remaining > 0:
        want = size if remaining is None else min(size, remaining)
        _begin_read_only(session)
        page = _target_page(session, after, want)
        session.rollback()
        if not page:
            return
        yield page
        after = page[-1]
        if remaining is not None:
            remaining -= len(page)


def export(session, out, args, *, progress=sys.stderr):
    """Write one NDJSON line per track to ``out``; returns the counters. Never writes
    to the database: each batch is read inside a rolled-back (read-only) txn."""
    stats = {"batches": 0, "tracks": 0, "labeled": 0, "last_id": None}
    t0 = time.monotonic()
    for batch in _batches(session, args):
        _begin_read_only(session)
        try:
            records = collect_signals(session, batch, with_knn=args.knn)
        finally:
            session.rollback()
        for cid in sorted(records):
            rec = records[cid]
            out.write(json.dumps({"catalog_id": cid, **rec}, ensure_ascii=False) + "\n")
            stats["tracks"] += 1
            stats["labeled"] += rec["label"] is not None
        stats["batches"] += 1
        stats["last_id"] = batch[-1]
        out.flush()
        print(
            f"[export_genre_signals] batch {stats['batches']} tracks={stats['tracks']} "
            f"last_id={stats['last_id']} elapsed={time.monotonic() - t0:.0f}s",
            file=progress,
            flush=True,
        )
    return stats


def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--population", choices=("beatport", "target"))
    src.add_argument("--ids-file", help="file of catalog ids (comma/space separated)")
    p.add_argument("--sample", type=int, default=None, help="beatport: sample size")
    p.add_argument("--seed", type=int, default=0, help="beatport: sample seed")
    p.add_argument("--after-id", type=int, default=0, help="target: keyset start")
    p.add_argument("--limit", type=int, default=None, help="target: max tracks")
    p.add_argument("--knn", action="store_true", help="audio KNN (~0.6 s/track, PG)")
    p.add_argument("--batch-size", type=int, default=_DEFAULT_BATCH)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.batch_size <= 0:
        raise SystemExit("--batch-size must be > 0")
    with Session(_get_engine()) as session:
        stats = export(session, sys.stdout, args)
    print(f"[export_genre_signals] done {json.dumps(stats)}", file=sys.stderr)


if __name__ == "__main__":
    main()
