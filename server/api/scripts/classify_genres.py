"""Classify the catalog stock with the C16 genre model (OPS catch-up, C16 L6).

WHY — the ~441k visible tracks without a Beatport genre get a canonical genre from
the statistical model (``server/workers/genre_model/model.json``, invariant #5: no
LLM): electronic (fine genre or family), « Autre », or unclassified. The nightly task
(next lot) classifies NEW tracks, with pgvector audio neighbours on a small budget;
the STOCK cannot afford that on the VPS (~0.6 s of pgvector per track ≈ 73 h, fair-use
CPU). So the audio neighbours of the stock are computed EXACTLY on the operator's PC
(``worker/genre_backfill/knn_backfill.py``) and injected here; every other signal is
read from the DB by the shared chain ``workers.genre_classify.classify_tracks``
(signals → decision → ``apply_genre(source="model")``) — the very code of the nightly
task.

Input — audio neighbours, OPTIONAL: ``--input FILE`` (or ``--input -`` for stdin), one
JSON object per line, as produced by ``knn_backfill.py knn``::

    {"catalog_id": 123, "knn": [genre_id, genre_id, ...]}   # nearest first

Several shard files can be concatenated; for a duplicated catalog_id the last line
wins. Without ``--input`` NO audio neighbour is used (stated at the top of the
report): the model then decides like for a track without embedding.

Population — visible tracks (``hidden_reason IS NULL``) whose genre is empty or comes
from the model itself, keyset by id (``--after-id``, ``--limit``, ``--batch-size``
default 500). Never above a ``beatport`` / ``admin`` / forced genre (the authority
rule of ``workers.genre_authority`` is applied, never recoded).

Refuses to run (clear message, exit code 2, nothing written) when the model file is
absent or invalid (``--model PATH``, default env ``GENRE_MODEL_PATH`` then
``server/workers/genre_model/model.json``).

Dry-run by default: every batch is computed then ROLLED BACK. ``--apply`` commits per
batch. ``--max-writes N`` stops once N catalog rows were MODIFIED — genre or marker:
a genre written, a genre cleared, or only ``genre_model_at`` stamped, each row counted
once (``rows_updated``) — to spread the catch-up over several passes: a big UPDATE
wave on ``catalog`` means days of autovacuum churn, AV10. The report prints the
``--after-id`` to resume from. Idempotent: a second pass with the same model and the
same neighbours modifies nothing (``rows_updated = 0``; an unchanged row is never
UPDATEd).

Report — the counters, a confidence histogram per decision (for « unclassified »:
the probability of the binary side, which stayed under ``binary_min``), and a STABLE
sample (~30 tracks per decision, chosen by a hash of the catalog id — the same tracks
from one run to the next, whatever the batching) for a human read before ``--apply``.

OPS sequence:
    1. LOCAL (operator PC):
         python worker/genre_backfill/knn_backfill.py pull
         python worker/genre_backfill/knn_backfill.py knn
       → worker/genre_backfill/data/knn/*.ndjson
    2. dry-run (VPS, from the PC):
         cat worker/genre_backfill/data/knn/*.ndjson | ssh diggy-vps \\
           "cd /root/diggy && docker compose exec -T api python scripts/classify_genres.py --input -"
       → read the counters, the histograms and the samples.
    3. DUMP PROD (docs/restore.md)
    4. apply, possibly in several passes (``--max-writes 100000``, then
       ``--after-id <printed value>`` on the next pass, a few days apart):
         ... classify_genres.py --input - --apply --max-writes 100000
    5. re-dry-run (convergence: rows_updated = 0).
"""

import argparse
import json
import os
import sys
import zlib
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> models
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
)  # server/ -> workers

from models import CatalogEntry, GenreTaxonomy
from sqlalchemy import create_engine, or_, select
from sqlalchemy.orm import Session
from workers.genre_classifier import (
    DEFAULT_MODEL_PATH,
    KIND_ELECTRONIC,
    KIND_OTHER,
    KIND_UNCLASSIFIED,
    load_model,
    thresholds,
)
from workers.genre_classify import classify_tracks, merge_stats, new_stats

DEFAULT_BATCH_SIZE = 500
SAMPLE_PER_KIND = 30
KINDS = (KIND_ELECTRONIC, KIND_OTHER, KIND_UNCLASSIFIED)
# Histogram bins: [0.0, 0.1), …, [0.9, 1.0].
N_BINS = 10

_engine = None


class ModelUnavailable(RuntimeError):
    """The model file is absent or invalid: nothing may be classified."""


def _get_engine():
    """Lazy sync engine (mirrors workers/db.py: strip the +asyncpg driver)."""
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
        _engine = create_engine(url, pool_pre_ping=True)
    return _engine


# ── input ───────────────────────────────────────────────────────────────────


def read_knn(stream):
    """``{catalog_id: [genre_id, …]}`` from an NDJSON stream; returns
    ``(knn_by_id, malformed_lines)``. The last line wins on a duplicated id."""
    knn_by_id = {}
    malformed = 0
    for line in stream:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            cid = obj["catalog_id"]
            knn = obj["knn"]
            if isinstance(cid, bool) or not isinstance(cid, int):
                raise TypeError
            if not isinstance(knn, list) or not all(
                isinstance(g, int) and not isinstance(g, bool) for g in knn
            ):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            malformed += 1
            continue
        knn_by_id[cid] = knn
    return knn_by_id, malformed


# ── population ──────────────────────────────────────────────────────────────


def _target_page(session, after_id, size):
    """Next keyset page of candidate ids (visible, empty or model genre)."""
    return list(
        session.execute(
            select(CatalogEntry.id)
            .where(
                CatalogEntry.hidden_reason.is_(None),
                or_(
                    CatalogEntry.genre_source.is_(None),
                    CatalogEntry.genre_source == "model",
                ),
                CatalogEntry.id > after_id,
            )
            .order_by(CatalogEntry.id)
            .limit(size)
        ).scalars()
    )


# ── report helpers ──────────────────────────────────────────────────────────


def _bin(value):
    if value is None:
        return None
    return min(max(int(float(value) * N_BINS), 0), N_BINS - 1)


def _hist_value(decision):
    """Confidence shown in the histogram (binary side for an unclassified)."""
    if decision.kind == KIND_UNCLASSIFIED:
        p = decision.p_other
        return None if p is None else max(p, 1.0 - p)
    return decision.confidence


def _sample_key(catalog_id):
    """Stable pseudo-random rank of a track (same across runs and batchings)."""
    return (zlib.crc32(str(catalog_id).encode("ascii")), catalog_id)


def new_report():
    return {
        "stats": new_stats(),
        "hist": {k: Counter() for k in KINDS},
        "picks": {k: {} for k in KINDS},  # kind -> {catalog_id: decision}
        "batches": 0,
        "stopped_on_max_writes": False,
    }


def _collect(report, decisions):
    for cid, decision in decisions.items():
        b = _bin(_hist_value(decision))
        report["hist"][decision.kind][b] += 1
        picks = report["picks"][decision.kind]
        picks[cid] = decision
        if len(picks) > SAMPLE_PER_KIND:
            worst = max(picks, key=_sample_key)
            del picks[worst]


def classify_stock(
    session,
    model,
    *,
    knn_by_id=None,
    apply=False,
    batch_size=DEFAULT_BATCH_SIZE,
    after_id=0,
    limit=None,
    max_writes=None,
    now=None,
    progress=None,
):
    """Keyset walk of the population, ``classify_tracks`` per batch; commit (apply)
    or roll back each batch. The single testable core, extracted from ``main``.
    ``progress`` = optional callable ``(report)`` after each batch. Returns the
    report dict (see ``new_report``)."""
    if model is None:
        raise ModelUnavailable("no valid genre model")
    now = now or datetime.now(timezone.utc)
    report = new_report()
    stats = report["stats"]
    after = after_id or 0
    remaining = limit
    while remaining is None or remaining > 0:
        budget = None
        if max_writes is not None:
            budget = max_writes - stats["rows_updated"]
            if budget <= 0:
                report["stopped_on_max_writes"] = True
                break
        want = batch_size if remaining is None else min(batch_size, remaining)
        page = _target_page(session, after, want)
        if not page:
            break
        part, decisions = classify_tracks(
            session, page, model, knn_by_id=knn_by_id, now=now, max_writes=budget
        )
        if apply:
            session.commit()
        else:
            session.rollback()
        session.expunge_all()
        merge_stats(stats, part)
        _collect(report, decisions)
        report["batches"] += 1
        if progress is not None:
            progress(report)
        if part["deferred"]:
            report["stopped_on_max_writes"] = True
            break
        after = page[-1]
        if remaining is not None:
            remaining -= len(page)
    return report


def sample_rows(session, report):
    """``{kind: [row dict, …]}`` — the stable sample with title / artist / genre name,
    ordered by sample rank."""
    ids = [cid for picks in report["picks"].values() for cid in picks]
    if not ids:
        return {k: [] for k in KINDS}
    tracks = {
        r.id: r
        for r in session.execute(
            select(CatalogEntry.id, CatalogEntry.title, CatalogEntry.artist).where(
                CatalogEntry.id.in_(ids)
            )
        ).all()
    }
    gids = {
        d.genre_id
        for picks in report["picks"].values()
        for d in picks.values()
        if d.genre_id is not None
    }
    names = {}
    if gids:
        names = dict(
            session.execute(
                select(GenreTaxonomy.id, GenreTaxonomy.name).where(
                    GenreTaxonomy.id.in_(gids)
                )
            ).all()
        )
    out = {}
    for kind in KINDS:
        rows = []
        for cid in sorted(report["picks"][kind], key=_sample_key):
            d = report["picks"][kind][cid]
            t = tracks.get(cid)
            rows.append(
                {
                    "catalog_id": cid,
                    "title": t.title if t else None,
                    "artist": t.artist if t else None,
                    "kind": d.kind,
                    "genre": names.get(d.genre_id, d.genre_id) if d.genre_id else None,
                    "family": d.family,
                    "detail": d.detail,
                    "confidence": _hist_value(d),
                }
            )
        out[kind] = rows
    return out


def _print_progress(report):
    s = report["stats"]
    print(
        f"  batch {report['batches']}: seen {s['seen']}, written {s['written']}, "
        f"cleared {s['cleared']}, unchanged {s['unchanged']}, "
        f"rows updated {s['rows_updated']}, last catalog_id "
        f"{s['last_id']}",
        file=sys.stderr,
        flush=True,
    )


def describe_model(model, path):
    th = thresholds(model)
    return (
        f"Model: {path} — format {model.get('format')} v{model.get('version')}, "
        f"created {model.get('created_at') or '?'}, "
        f"{len(model['featurize']['classes'])} classes; thresholds "
        f"binary_min={th['binary_min']} fine_min={th['fine_min']} "
        f"family_min={th['family_min']}"
    )


def _print_report(report, samples, apply):
    s = report["stats"]
    verb = "written" if apply else "would write"
    clr = "cleared" if apply else "would clear"
    print(f"\nSeen {s['seen']} track(s) in {report['batches']} batch(es):")
    print(f"    {verb:<22}: {s['written']}")
    print(f"    {clr:<22}: {s['cleared']}  (old model genre, now unclassified)")
    print(f"    unchanged             : {s['unchanged']}")
    print(f"    stamped               : {s['stamped']}  (genre_model_at set, first evaluation)")
    upd = "rows_updated" if apply else "rows_would_update"
    print(f"    {upd:<22}: {s['rows_updated']}  "
          "(rows modified, genre or marker — bounded by --max-writes)")
    print(f"    skipped_authority     : {s['skipped_authority']}  (beatport/admin/forced genre)")
    print(f"    skipped_hidden        : {s['skipped_hidden']}  (masked rows)")
    print(f"    skipped_missing       : {s['skipped_missing']}")
    print(f"    deferred              : {s['deferred']}  (--max-writes reached)")
    print(f"    knn_missing_embedded  : {s['knn_missing_embedded']}  "
          "(embedded but absent from the neighbours file)")
    print("\nDecisions:")
    print(f"    electronic            : {s['electronic']}  "
          f"(fine genre {s['electronic_fine']}, family only {s['electronic_family_only']})")
    for fam, n in s["electronic_by_family"].most_common():
        print(f"        {fam or '(no family)'}: {n}")
    print(f"    other (« Autre »)     : {s['other']}  (with detail {s['other_with_detail']})")
    print(f"    unclassified          : {s['unclassified']}")

    print("\nConfidence histograms (unclassified = probability of the binary side):")
    for kind in KINDS:
        hist = report["hist"][kind]
        if not sum(hist.values()):
            continue
        print(f"    {kind}:")
        for b in range(N_BINS):
            if hist[b]:
                print(f"        [{b / N_BINS:.1f}, {(b + 1) / N_BINS:.1f}) : {hist[b]}")
        if hist[None]:
            print(f"        (none)     : {hist[None]}")

    for kind in KINDS:
        rows = samples.get(kind) or []
        if not rows:
            continue
        print(f"\nSample — {kind} ({len(rows)}):")
        for r in rows:
            conf = "—" if r["confidence"] is None else f"{r['confidence']:.3f}"
            what = r["genre"] or r["family"] or ""
            if r["detail"]:
                what = f"{what} / {r['detail']}"
            print(f"    #{r['catalog_id']:<9} {conf}  {what:<28} "
                  f"{r['artist'] or '?'} — {r['title'] or '?'}")

    if report["stopped_on_max_writes"]:
        print(
            f"\n--max-writes reached: resume the next pass with --after-id {s['last_id']}"
        )


def main(
    apply=False,
    input_path=None,
    model_path=None,
    batch_size=DEFAULT_BATCH_SIZE,
    after_id=0,
    limit=None,
    max_writes=None,
):
    path = os.path.abspath(
        model_path or os.environ.get("GENRE_MODEL_PATH") or DEFAULT_MODEL_PATH
    )
    model = load_model(path)
    if model is None:
        print(
            f"REFUSED: no valid genre model at {path} (absent, unreadable or of an "
            "incompatible format/version) — train it with worker/genre_classifier/"
            "train.py and ship it under server/workers/genre_model/.",
            file=sys.stderr,
        )
        return 2

    knn_by_id, malformed = None, 0
    if input_path == "-":
        knn_by_id, malformed = read_knn(sys.stdin)
    elif input_path:
        with open(input_path, encoding="utf-8") as fh:
            knn_by_id, malformed = read_knn(fh)

    engine = _get_engine()
    try:
        with Session(engine) as session:
            print(
                "=== APPLY — writing model genres ==="
                if apply
                else "=== DRY-RUN — nothing will be committed (use --apply) ==="
            )
            print(describe_model(model, path))
            if knn_by_id is None:
                print(
                    "WARNING: no neighbours file (--input) — NO audio neighbour is used, "
                    "every track is decided as if it had no embedding."
                )
            else:
                print(
                    f"Audio neighbours: {len(knn_by_id)} track(s) read "
                    f"({malformed} malformed line(s) skipped)."
                )
            report = classify_stock(
                session,
                model,
                knn_by_id=knn_by_id,
                apply=apply,
                batch_size=batch_size,
                after_id=after_id,
                limit=limit,
                max_writes=max_writes,
                progress=_print_progress,
            )
            samples = sample_rows(session, report)
            session.rollback()
            _print_report(report, samples, apply)
            if apply:
                print("\nDone. Idempotent: a re-run with the same model writes nothing.")
            else:
                print(
                    "\nDry-run only — every batch was rolled back, nothing written. "
                    "Re-run with --apply — DUMP PROD FIRST (docs/restore.md)."
                )
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Classify the catalog stock with the C16 genre model (audio "
        "neighbours from the local knn_backfill NDJSON). Dry-run by default; --apply "
        "to commit."
    )
    parser.add_argument("--apply", action="store_true", help="commit (default: dry-run)")
    parser.add_argument(
        "--input", dest="input_path", default=None,
        help="neighbours NDJSON file, '-' for stdin (default: no audio neighbour)",
    )
    parser.add_argument("--model", dest="model_path", default=None, help="model.json path")
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
        help=f"tracks per batch / commit (default {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument("--after-id", type=int, default=0, help="keyset start (exclusive)")
    parser.add_argument("--limit", type=int, default=None, help="max tracks examined")
    parser.add_argument(
        "--max-writes", type=int, default=None,
        help="stop after N modified rows — genre or marker (genre written, genre "
        "cleared, or only genre_model_at stamped); spreads the catch-up",
    )
    args = parser.parse_args()
    if args.batch_size <= 0:
        raise SystemExit("--batch-size must be > 0")
    sys.exit(
        main(
            apply=args.apply,
            input_path=args.input_path,
            model_path=args.model_path,
            batch_size=args.batch_size,
            after_id=args.after_id,
            limit=args.limit,
            max_writes=args.max_writes,
        )
    )
