"""Import the canonical Beatport genre of the catalog from the C16 re-read (OPS).

WHY — C16 gives each catalog row a canonical genre (``genre_id`` /
``sub_genre_id`` / ``genre_family``, source ``beatport``) pointing to the
``genre_taxonomy`` table. New enrichments write it on the fly
(``beatport.enrich.enrich_from_beatport``), but the ~830k titles already linked
to Beatport were enriched when only the genre NAME was kept. Their Beatport
genre + sub-genre ids were re-read OFFLINE (one Beatport call per title, done
once, outside the VPS) into an NDJSON file; this script writes that file into
the catalog. ZERO network call, ZERO Beatport quota.

Input (stdin, or ``--input FILE``) — one JSON object per line::

    {"catalog_id": 123, "beatport_id": "19431036", "found": true,
     "genre": [90, "Melodic House & Techno"] | {"id": 90, "name": "..."} | null,
     "sub_genre": [12, "Melodic House"] | {"id": 12, "name": "..."} | null,
     "stored": ..., "fetched_at": "..."}

``stored`` / ``fetched_at`` are informative and ignored.

What is written — for each ``found`` line carrying a genre, the canonical genre
block through ``workers.genre_authority.apply_genre(source="beatport")`` (the
family is the genre's, ``genre_detail``/``genre_confidence`` None). NOTHING else
is touched: not ``catalog.genres`` (raw signal of similarity/trends), not
bpm/key, not artwork.

Guards (a line is skipped and counted, never written, when):
  - the catalog row no longer exists (merged/deleted since the re-read) →
    ``catalog_missing``;
  - the row's ``beatport_id`` is no longer the line's (re-enriched or merged
    since) → ``beatport_id_changed``: the re-read describes another recording;
  - the genre id is unknown to ``genre_taxonomy`` → ``unknown_genre`` (ids and
    counts listed in the report: re-seed the taxonomy, then re-run);
  - the authority rule refuses it (a FORCED admin genre) → ``refused_authority``.
An unknown sub-genre only drops ``sub_genre_id`` (genre still written, counted
``unknown_sub_genre``). Check precedence for one line: malformed > found=false >
no genre > unknown genre > catalog missing > beatport_id changed > authority >
identical > written.

Refuses to run (clear message, exit code 2, nothing written) when
``genre_taxonomy`` is empty: the seed must pass first.

Volume / resume — lines are processed in batches (``--batch-size``, default
2000): one SELECT of the useful columns per batch, one commit per batch in
``--apply``, a progress line per batch on stderr. Processing is ORDER-INDEPENDENT
and idempotent (each line is decided on its own, an already-identical row is
just counted), so re-running the whole file after a crash is always safe.
``--after-id N`` skips every line whose ``catalog_id <= N``: an accelerator for
an input SORTED by ``catalog_id`` — resume from the ``last catalog_id`` of the
last progress line (committed in ``--apply``). On an unsorted file it stays
correct but only skips the lines below N; re-running the whole file is the safe
default.

Dry-run by default: everything is computed then rolled back (per batch, to keep
memory flat). ``--apply`` commits. Idempotent: a second pass writes nothing
(every line lands in ``identical``).

OPS sequence (from the VPS — ships in the image under api/):
    1. seed the taxonomy:      docker compose exec api python scripts/seed_genre_taxonomy.py --apply
    2. dry-run:                cat genres.ndjson | docker compose exec -T api python scripts/import_beatport_genres.py
    3. DUMP PROD (docs/restore.md)
    4. apply:                  cat genres.ndjson | docker compose exec -T api python scripts/import_beatport_genres.py --apply
    5. re-dry-run (convergence: written = 0)
"""

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> models
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
)  # server/ -> workers

from models import CatalogEntry
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, load_only
from workers.genre_authority import GENRE_FIELDS, apply_genre, can_write
from workers.genre_taxonomy import beatport_ref_id, load_taxonomy_map

DEFAULT_BATCH_SIZE = 2000

_STAT_KEYS = (
    "read",
    "malformed",
    "skipped_after_id",
    "not_found",
    "no_genre",
    "unknown_genre",
    "catalog_missing",
    "beatport_id_changed",
    "refused_authority",
    "identical",
    "written",
    "unknown_sub_genre",
)

# Sentinel yielded by _read_ndjson for a line that is not valid JSON.
_MALFORMED = object()

_engine = None


class TaxonomyEmpty(RuntimeError):
    """``genre_taxonomy`` has no row: the seed script must run first."""


def _get_engine():
    """Lazy sync engine (mirrors workers/db.py: strip the +asyncpg driver)."""
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
        _engine = create_engine(url, pool_pre_ping=True)
    return _engine


def _read_ndjson(stream):
    """Yield one parsed dict per non-blank line, ``_MALFORMED`` for bad JSON."""
    for line in stream:
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            yield _MALFORMED


def new_stats():
    stats = {k: 0 for k in _STAT_KEYS}
    stats["unknown_genre_ids"] = Counter()
    stats["unknown_sub_genre_ids"] = Counter()
    stats["families"] = Counter()
    stats["last_catalog_id"] = None
    return stats


def _classify(record, taxonomy, after_id, stats):
    """Pre-DB decision of one record → ``(catalog_id, beatport_id, values)`` or None.

    None = the record was counted and needs no DB lookup.
    """
    if record is _MALFORMED or not isinstance(record, dict):
        stats["malformed"] += 1
        return None
    catalog_id = record.get("catalog_id")
    if isinstance(catalog_id, bool) or not isinstance(catalog_id, int):
        stats["malformed"] += 1
        return None
    if after_id is not None and catalog_id <= after_id:
        stats["skipped_after_id"] += 1
        return None
    if not record.get("found"):
        stats["not_found"] += 1
        return None
    genre = record.get("genre")
    if genre is None:
        stats["no_genre"] += 1
        return None
    beatport_id = record.get("beatport_id")
    genre_bp_id = beatport_ref_id(genre)
    if beatport_id in (None, "") or genre_bp_id is None:
        stats["malformed"] += 1
        return None
    known = taxonomy.get(("genre", genre_bp_id))
    if known is None:
        stats["unknown_genre"] += 1
        stats["unknown_genre_ids"][genre_bp_id] += 1
        return None

    sub_genre_id = None
    sub_bp_id = beatport_ref_id(record.get("sub_genre"))
    if sub_bp_id is not None:
        sub = taxonomy.get(("sub_genre", sub_bp_id))
        if sub is None:
            stats["unknown_sub_genre"] += 1
            stats["unknown_sub_genre_ids"][sub_bp_id] += 1
        else:
            sub_genre_id = sub[0]

    values = {
        "genre_id": known[0],
        "sub_genre_id": sub_genre_id,
        "family": known[1],
        "detail": None,
        "confidence": None,
    }
    return catalog_id, str(beatport_id), values


def _process_batch(session, pending, *, apply, now, stats):
    """Apply one batch of classified records; commit (apply) or roll back."""
    if not pending:
        return
    ids = sorted({catalog_id for catalog_id, _bp, _v in pending})
    rows = session.execute(
        select(CatalogEntry)
        .options(load_only(CatalogEntry.id, CatalogEntry.beatport_id, *(
            getattr(CatalogEntry, f) for f in GENRE_FIELDS
        )))
        .where(CatalogEntry.id.in_(ids))
    ).scalars()
    by_id = {row.id: row for row in rows}

    for catalog_id, beatport_id, values in pending:
        entry = by_id.get(catalog_id)
        if entry is None:
            stats["catalog_missing"] += 1
            continue
        if entry.beatport_id != beatport_id:
            stats["beatport_id_changed"] += 1
            continue
        if not can_write(entry.genre_source, bool(entry.genre_forced), "beatport"):
            stats["refused_authority"] += 1
            continue
        if apply_genre(entry, source="beatport", now=now, **values):
            stats["written"] += 1
            stats["families"][values["family"]] += 1
        else:
            stats["identical"] += 1

    if apply:
        session.commit()
    else:
        session.rollback()
    stats["last_catalog_id"] = max(ids[-1], stats["last_catalog_id"] or ids[-1])
    session.expunge_all()


def import_genres(
    session,
    records,
    *,
    apply=False,
    batch_size=DEFAULT_BATCH_SIZE,
    after_id=None,
    now=None,
    progress=None,
):
    """Import an iterable of NDJSON ``records`` (parsed dicts / ``_MALFORMED``).

    The single testable core, extracted from ``main``. Raises ``TaxonomyEmpty``
    BEFORE reading any record when ``genre_taxonomy`` is empty. ``progress`` is
    an optional callable ``(batch_no, stats)`` called after each batch.
    Returns the stats dict (see ``new_stats``).
    """
    taxonomy = load_taxonomy_map(session)
    if not taxonomy:
        raise TaxonomyEmpty(
            "genre_taxonomy is empty — run scripts/seed_genre_taxonomy.py --apply first"
        )
    now = now or datetime.now(timezone.utc)
    stats = new_stats()
    pending = []
    batch_no = 0

    def _flush():
        nonlocal pending, batch_no
        _process_batch(session, pending, apply=apply, now=now, stats=stats)
        pending = []
        batch_no += 1
        if progress is not None:
            progress(batch_no, stats)

    for record in records:
        stats["read"] += 1
        classified = _classify(record, taxonomy, after_id, stats)
        if classified is not None:
            pending.append(classified)
            if len(pending) >= batch_size:
                _flush()
    if pending:
        _flush()
    return stats


def _print_progress(batch_no, stats):
    print(
        f"  batch {batch_no}: read {stats['read']}, written {stats['written']}, "
        f"identical {stats['identical']}, last catalog_id "
        f"{stats['last_catalog_id']}",
        file=sys.stderr,
        flush=True,
    )


def _print_report(stats, apply):
    verb = "written" if apply else "would write"
    print(f"\nRead {stats['read']} NDJSON line(s):")
    print(f"    {verb:<20}: {stats['written']}")
    print(f"    identical           : {stats['identical']}  (already up to date)")
    print(f"    refused_authority   : {stats['refused_authority']}  (forced admin genre kept)")
    print(f"    catalog_missing     : {stats['catalog_missing']}  (row merged/deleted since)")
    print(f"    beatport_id_changed : {stats['beatport_id_changed']}  (row re-linked since)")
    print(f"    unknown_genre       : {stats['unknown_genre']}  (genre id not in genre_taxonomy)")
    print(f"    unknown_sub_genre   : {stats['unknown_sub_genre']}  (genre written, sub-genre dropped)")
    print(f"    not_found           : {stats['not_found']}  (found=false)")
    print(f"    no_genre            : {stats['no_genre']}  (found, genre null)")
    print(f"    skipped_after_id    : {stats['skipped_after_id']}")
    print(f"    malformed           : {stats['malformed']}")
    if stats["unknown_genre_ids"]:
        print("\nUnknown genre ids (beatport_id: lines):")
        for gid, n in stats["unknown_genre_ids"].most_common():
            print(f"    {gid}: {n}")
    if stats["unknown_sub_genre_ids"]:
        print("\nUnknown sub-genre ids (beatport_id: lines):")
        for sid, n in stats["unknown_sub_genre_ids"].most_common():
            print(f"    {sid}: {n}")
    if stats["families"]:
        print(f"\nFamilies of the {verb} titles:")
        for family, n in stats["families"].most_common():
            print(f"    {family or '(no family)'}: {n}")


def main(apply, input_path=None, batch_size=DEFAULT_BATCH_SIZE, after_id=None):
    engine = _get_engine()
    try:
        with Session(engine) as session:
            print(
                "=== APPLY — writing canonical Beatport genres ==="
                if apply
                else "=== DRY-RUN — nothing will be committed (use --apply) ==="
            )
            try:
                if input_path:
                    with open(input_path, "r", encoding="utf-8") as fh:
                        stats = import_genres(
                            session, _read_ndjson(fh), apply=apply,
                            batch_size=batch_size, after_id=after_id,
                            progress=_print_progress,
                        )
                else:
                    stats = import_genres(
                        session, _read_ndjson(sys.stdin), apply=apply,
                        batch_size=batch_size, after_id=after_id,
                        progress=_print_progress,
                    )
            except TaxonomyEmpty as exc:
                session.rollback()
                print(f"REFUSED: {exc}", file=sys.stderr)
                return 2
            _print_report(stats, apply)
            if apply:
                print(
                    "\nDone. Idempotent: a re-run counts every written row as identical."
                )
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
        description="Write the canonical Beatport genre (genre_taxonomy ids) of the "
        "catalog from the offline Beatport re-read NDJSON (stdin or --input). "
        "No network call. Dry-run by default; --apply to commit."
    )
    parser.add_argument("--apply", action="store_true", help="commit (default: dry-run)")
    parser.add_argument("--input", dest="input_path", default=None, help="NDJSON file (default: stdin)")
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
        help=f"lines per batch / commit (default {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--after-id", type=int, default=None,
        help="skip lines whose catalog_id <= this value (resume a sorted input)",
    )
    args = parser.parse_args()
    sys.exit(
        main(
            apply=args.apply,
            input_path=args.input_path,
            batch_size=args.batch_size,
            after_id=args.after_id,
        )
    )
