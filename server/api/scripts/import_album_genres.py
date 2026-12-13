#!/usr/bin/env python
"""OPS import: write the Deezer album genres fetched by the LOCAL tool into the DB.

WHY (C16 L4) — Diggy classifies tracks by genre. ~441k visible tracks have no
Beatport genre; for them the best external hint measured is the GENRE OF THE DEEZER
ALBUM (``genres.data[].name`` of ``GET /album/{id}``), present on ~75 % of tracks.
L1 created ``albums.deezer_genres`` (NULL = never read, ``[]`` = Deezer has no genre).
The fil-de-l'eau paths that ALREADY read ``/album/{id}`` (release watch, covers drain)
now capture it for free; the existing stock needs ~714k Deezer calls — a mass-Deezer
workload FORBIDDEN on the VPS (fair-use CPU + rate limiting, the AV10 lesson). So the
LOCAL tool ``worker/genre_backfill/`` fetches from the operator's residential IP and
emits an NDJSON; this script imports it on the server with ZERO network call.

It writes NO canonical genre on ``catalog`` (no ``apply_genre``): the classifier (next
lot) consumes ``albums.deezer_genres``.

NDJSON CONTRACT (one JSON object per line, stdin by default or ``--input``):

    {"kind": "album", "deezer_album_id": "<id>", "album": {"id": <id>, "title": <str>,
        "record_type": <str|null>, "release_date": <str|null>, "label": <str|null>,
        "genres": [<str>, ...]}}
    {"kind": "track_album", "catalog_id": <int>, "deezer_track_id": "<id>",
        "deezer_album_id": "<id>"}

  * ``album`` — get-or-create the Album by ``deezer_album_id`` (identity = the Deezer
    id ONLY, invariant #4) via ``deezer_enrich._resolve_or_create_album`` VERBATIM, then
    ``apply_album_release_metadata`` (conservative: never overwrites a present value)
    and ``apply_album_genres`` (``[]`` is written — Deezer answered "no genre"). An
    album that only got a blank title (created earlier by a ``track_album`` line) has
    its title filled.
  * ``track_album`` — applied ONLY if the catalog row still exists AND still carries
    that ``deezer_id`` (else counted ``track_gone`` / ``deezer_id_changed`` and
    skipped: the fetch is a snapshot). The album is get-or-created by
    ``deezer_album_id`` and the ``catalog_albums`` link inserted if absent.

ZERO network: no Deezer call, no cover upload (``ImageService`` is never touched —
the underlying get-or-create + link code is used, not ``link_catalog_album_from_hit``
whose cover branch fetches a URL). A new album keeps ``has_artwork = false`` and the
existing covers drain (``backfill_albums.py --source deezer``) picks it up later.

DRY-RUN by default: everything is computed then ROLLED BACK. ``--apply`` commits per
batch of ``--batch-size`` lines. Idempotent: a re-run reports 0 album created / 0
genre changed / 0 link created.

OPS SEQUENCE:
  1. deploy this script (push → CI → image);
  2. LOCAL: ``python worker/genre_backfill/backfill_album_genres.py pull`` then
     ``fetch`` by salvos (2-3 shards in parallel) — see the tool README;
  3. dry-run:  cat album_genres.ndjson | ssh diggy-vps "cd /root/diggy && docker
     compose exec -T api python scripts/import_album_genres.py"   — read the counters;
  4. ENCRYPTED DUMP (docs/restore.md);
  5. same command with ``--apply``;
  6. re-dry-run → 0 change expected.

>>> ``--apply`` MUTATES ``albums`` + ``catalog_albums``. DUMP PROD FIRST. <<<

Usage (from the VPS — ships in the image under api/):
    cat f.ndjson | docker compose exec -T api python scripts/import_album_genres.py
    cat f.ndjson | docker compose exec -T api python scripts/import_album_genres.py --apply
    docker compose exec api python scripts/import_album_genres.py --input /tmp/f.ndjson
"""

import argparse
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> models
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
)  # server/ -> workers

from models import Album, CatalogAlbum, CatalogEntry
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from utils import normalize
from workers.deezer_enrich import (
    _resolve_or_create_album,
    apply_album_genres,
    apply_album_release_metadata,
)

# Lines per committed transaction in --apply mode.
_BATCH = 500
# Progress line every N lines read.
_PROGRESS_EVERY = 10000

_STAT_KEYS = (
    "lines",
    "album_lines",
    "track_album_lines",
    "malformed",
    "albums_created",
    "albums_updated",
    "genres_set",
    "genres_set_empty",
    "links_created",
    "links_present",
    "track_gone",
    "deezer_id_changed",
)

_MALFORMED = object()

_engine = None


def _get_engine():
    """Lazy sync engine (mirrors workers/db.py: strip the +asyncpg driver)."""
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
        _engine = create_engine(url, pool_pre_ping=True)
    return _engine


def _read_ndjson(stream):
    """Yield one parsed object per non-blank line, ``_MALFORMED`` on bad JSON."""
    for line in stream:
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            yield _MALFORMED


def _dz_id(value):
    """Normalise a Deezer id (int or numeric str) to its string form, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return value.strip()
    return None


def _album_exists(session, dz_album_id):
    return (
        session.execute(
            select(Album.id).where(Album.deezer_album_id == dz_album_id)
        ).scalar_one_or_none()
        is not None
    )


def _get_or_create_album(session, album_obj, stats):
    """Get-or-create through the funnel's ``_resolve_or_create_album`` (verbatim),
    counting a creation."""
    dz_album_id = str(album_obj["id"])
    existed = _album_exists(session, dz_album_id)
    album = _resolve_or_create_album(session, album_obj)
    if album is not None and not existed:
        stats["albums_created"] += 1
    return album


def _import_album(session, record, stats, genre_counter):
    """Apply one ``album`` line. Returns False when malformed."""
    dz_album_id = _dz_id(record.get("deezer_album_id"))
    payload = record.get("album")
    if dz_album_id is None or not isinstance(payload, dict):
        return False
    genres = payload.get("genres")
    if genres is not None and not (
        isinstance(genres, list) and all(isinstance(g, str) for g in genres)
    ):
        return False

    album_obj = dict(payload)
    album_obj["id"] = dz_album_id
    created_before = stats["albums_created"]
    album = _get_or_create_album(session, album_obj, stats)
    if album is None:
        return False
    created = stats["albums_created"] > created_before

    before = (album.title, album.record_type, album.release_date, album.label)
    title = (payload.get("title") or "").strip() if isinstance(
        payload.get("title"), str
    ) else ""
    if title and not (album.title or "").strip():
        album.title = title
        album.normalized_title = normalize(title)
    apply_album_release_metadata(session, album_obj)
    meta_changed = before != (
        album.title,
        album.record_type,
        album.release_date,
        album.label,
    )

    genres_changed = False
    if genres is not None:
        # Re-shape into the /album/{id} payload form the shared helper reads.
        genres_changed = apply_album_genres(
            album, {"genres": {"data": [{"name": g} for g in genres]}}
        )
    if genres_changed:
        stats["genres_set"] += 1
        if album.deezer_genres:
            genre_counter.update(album.deezer_genres)
        else:
            stats["genres_set_empty"] += 1
    if not created and (meta_changed or genres_changed):
        stats["albums_updated"] += 1
    session.flush()
    return True


def _import_track_album(session, record, stats):
    """Apply one ``track_album`` line. Returns False when malformed."""
    catalog_id = record.get("catalog_id")
    dz_track_id = _dz_id(record.get("deezer_track_id"))
    dz_album_id = _dz_id(record.get("deezer_album_id"))
    if (
        not isinstance(catalog_id, int)
        or isinstance(catalog_id, bool)
        or dz_track_id is None
        or dz_album_id is None
    ):
        return False

    entry = session.get(CatalogEntry, catalog_id)
    if entry is None:
        stats["track_gone"] += 1
        return True
    if str(entry.deezer_id or "") != dz_track_id:
        stats["deezer_id_changed"] += 1
        return True

    album = _get_or_create_album(session, {"id": dz_album_id}, stats)
    if album is None:
        return False
    existing = session.execute(
        select(CatalogAlbum).where(
            CatalogAlbum.catalog_id == catalog_id,
            CatalogAlbum.album_id == album.id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        stats["links_present"] += 1
    else:
        session.add(CatalogAlbum(catalog_id=catalog_id, album_id=album.id))
        session.flush()
        stats["links_created"] += 1
    return True


def import_album_genres(
    session, records, *, apply=False, batch_size=_BATCH, progress=None
):
    """Import an iterable of NDJSON records (parsed dicts / ``_MALFORMED``).

    The testable core. In ``--apply`` commits every ``batch_size`` lines (plus a
    trailing commit); in dry-run commits NOTHING (the caller rolls back). Returns
    ``(stats, genre_counter)``.
    """
    stats = {k: 0 for k in _STAT_KEYS}
    genre_counter = Counter()
    pending = 0

    for record in records:
        stats["lines"] += 1
        ok = False
        if isinstance(record, dict):
            kind = record.get("kind")
            if kind == "album":
                stats["album_lines"] += 1
                ok = _import_album(session, record, stats, genre_counter)
            elif kind == "track_album":
                stats["track_album_lines"] += 1
                ok = _import_track_album(session, record, stats)
        if not ok:
            stats["malformed"] += 1

        pending += 1
        if apply and pending >= batch_size:
            session.commit()
            pending = 0
        if progress and stats["lines"] % _PROGRESS_EVERY == 0:
            progress(stats)

    if apply and pending:
        session.commit()
    return stats, genre_counter


def _print_progress(stats):
    print(
        f"  … {stats['lines']} lines (albums created {stats['albums_created']}, "
        f"genres set {stats['genres_set']}, links created {stats['links_created']})",
        flush=True,
    )


def _print_report(stats, genre_counter, apply):
    verb = "" if apply else " (would be)"
    print(f"\nRead {stats['lines']} line(s):")
    print(f"    album lines        : {stats['album_lines']}")
    print(f"    track_album lines  : {stats['track_album_lines']}")
    print(f"    malformed          : {stats['malformed']}  (bad line, skipped)")
    print(f"Albums{verb}:")
    print(f"    created            : {stats['albums_created']}")
    print(f"    updated            : {stats['albums_updated']}  (metadata or genres)")
    print(
        f"    genres set         : {stats['genres_set']}  "
        f"(of which [] = {stats['genres_set_empty']})"
    )
    print(f"Links catalog_albums{verb}:")
    print(f"    created            : {stats['links_created']}")
    print(f"    already present    : {stats['links_present']}")
    print(f"    track gone         : {stats['track_gone']}  (catalog row deleted)")
    print(f"    deezer_id changed  : {stats['deezer_id_changed']}  (skipped)")
    if genre_counter:
        print("Top 20 Deezer genres set:")
        for name, n in genre_counter.most_common(20):
            print(f"    {n:>8}  {name}")


def main(apply, input_path=None, batch_size=_BATCH):
    engine = _get_engine()
    try:
        with Session(engine) as session:
            if apply:
                print("=== APPLY — writing album genres + catalog_albums links ===")
            else:
                print("=== DRY-RUN — nothing will be committed (use --apply) ===")

            if input_path:
                with open(input_path, encoding="utf-8") as fh:
                    stats, counter = import_album_genres(
                        session,
                        _read_ndjson(fh),
                        apply=apply,
                        batch_size=batch_size,
                        progress=_print_progress,
                    )
            else:
                stats, counter = import_album_genres(
                    session,
                    _read_ndjson(sys.stdin),
                    apply=apply,
                    batch_size=batch_size,
                    progress=_print_progress,
                )
            if not apply:
                session.rollback()

            _print_report(stats, counter, apply)
            if apply:
                print("\nDone. Idempotent: a re-dry-run should report 0 change.")
            else:
                print(
                    "\nDry-run only — rolled back, NO write. Re-run with --apply — "
                    "DUMP PROD FIRST (docs/restore.md)."
                )
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Import the Deezer album genres (+ track→album links) fetched by "
        "the LOCAL worker/genre_backfill tool. Zero network. Dry-run by default."
    )
    parser.add_argument(
        "--apply", action="store_true", help="commit (default: dry-run, rolled back)"
    )
    parser.add_argument(
        "--input", dest="input_path", default=None, help="NDJSON path (default stdin)"
    )
    parser.add_argument(
        "--batch-size", type=int, default=_BATCH, help="lines per commit in --apply"
    )
    args = parser.parse_args()
    main(apply=args.apply, input_path=args.input_path, batch_size=args.batch_size)
