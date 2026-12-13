#!/usr/bin/env python
"""OPS: seed the Beatport genre taxonomy into ``genre_taxonomy`` (C16, lot 2).

C16 gives each track a canonical genre taken from the Beatport taxonomy. Lot 1
created the ``genre_taxonomy`` table empty; this script FILLS it: every Beatport
genre (``kind='genre'``, ~47) and sub-genre (``kind='sub_genre'``, ~139), read
from the Beatport API v4, each tagged with its Diggy ``family`` and its
``category`` (electronic / open_format) via ``workers.genre_families`` — keyed by
Beatport GENRE ID. A sub-genre points to its genre row (``parent_id``) and
inherits that genre's family and category.

Source: ``/catalog/genres/`` (paginated) through the counted, authenticated pool
``HttpPool.beatport_api_get`` (``beatport_curation.run_beatport``, editorial
side = whole daily cap, no reserve; a handful of calls). Sub-genres are taken
NESTED in each genre payload (``sub_genres``) when the API ships them there,
else read from ``/catalog/sub-genres/`` (paginated) and attached to their genre
through their ``genre`` reference (``{id}`` dict, bare id, or ``genre_id``).
A description is stored when the payload carries one (first non-empty of
``description`` / ``summary`` / ``bio`` / ``about``); otherwise it stays NULL
and the report says so. Never scrapes beatport.com (Cloudflare blocks it).

Upsert on ``(kind, beatport_id)``: ``name``, ``parent_id``, ``category``,
``family``, ``description`` — ``created_at`` on creation, ``updated_at`` when a
value changes. A description already stored is never cleared by a payload that
carries none. Rows are NEVER deleted: a genre gone from Beatport is only listed
in the report. Idempotent: a second run changes nothing.

The report lists the Beatport genres WITHOUT a known family (id + name): the
sign Beatport added a genre and ``workers/genre_families.GENRE_FAMILY`` must be
completed (those rows are still stored, family/category NULL).

Convention: DRY-RUN by default (reads the API, computes, writes nothing — rolled
back), ``--apply`` to write. ``--from-json FILE`` replays a saved API answer
instead of the network; ``--save-json FILE`` saves the API answer read. A
Beatport stop error (auth unavailable, 429, daily cap) or any API error →
clear message, non-zero exit code, nothing written.

>>> ``--apply`` mutates rows. DUMP PROD FIRST (see docs/restore.md). <<<

Usage (from the VPS — ships in the image under api/):
    docker compose exec api python scripts/seed_genre_taxonomy.py            # dry-run
    docker compose exec api python scripts/seed_genre_taxonomy.py --apply    # write
    docker compose exec api python scripts/seed_genre_taxonomy.py --from-json /tmp/bp_genres.json
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> models
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
)  # server/ -> workers

from models import GenreTaxonomy
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from workers.genre_families import category_for_genre, family_for_genre

KIND_GENRE = "genre"
KIND_SUB_GENRE = "sub_genre"

CATALOG_GENRES_PATH = "/catalog/genres/"
CATALOG_SUB_GENRES_PATH = "/catalog/sub-genres/"

# Payload fields tried, in order, for a genre / sub-genre description.
_DESCRIPTION_FIELDS = ("description", "summary", "bio", "about")
# Payload fields that may hold the nested sub-genres of a genre.
_NESTED_SUB_GENRE_FIELDS = ("sub_genres", "subgenres")

# Columns compared/written by the upsert.
_FIELDS = ("name", "parent_id", "category", "family", "description")

_engine = None


def _get_engine():
    """Lazy sync engine (mirrors the sibling OPS scripts: strip the +asyncpg driver)."""
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
        _engine = create_engine(url, pool_pre_ping=True)
    return _engine


class TaxonomyFetchError(Exception):
    """The Beatport taxonomy could not be read — nothing must be written."""


# ──────────────────────────────────────────────────────────────
# Payload parsing (tolerant)
# ──────────────────────────────────────────────────────────────


def _results(data) -> list:
    """Items of a payload: a bare list, or a page dict's ``results``."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        return data["results"]
    return []


def _int_id(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _description(item: dict):
    for field in _DESCRIPTION_FIELDS:
        value = item.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _parent_ref(item: dict):
    """Beatport id of a sub-genre's genre: ``genre`` dict/id, or ``genre_id``."""
    ref = item.get("genre")
    if isinstance(ref, dict):
        ref = ref.get("id")
    if ref in (None, ""):
        ref = item.get("genre_id")
    return _int_id(ref)


def _nested_sub_genres(item: dict):
    """The nested sub-genre list of a genre payload, or None when absent."""
    for field in _NESTED_SUB_GENRE_FIELDS:
        value = item.get(field)
        if isinstance(value, list):
            return value
    return None


def parse_taxonomy(payload) -> tuple[list[dict], list[dict], str]:
    """Normalise a raw API answer into ``(genres, sub_genres, sub_genre_source)``.

    ``payload`` is ``{"genres": <list|page>, "sub_genres": <list|page>?}`` or a
    bare genre list. Each genre → ``{beatport_id, name, description}``; each
    sub-genre → ``{beatport_id, name, description, parent_beatport_id}``.
    Sub-genres come from the genres' nested lists when ANY genre carries one
    (``sub_genre_source='nested'``), else from ``payload["sub_genres"]``
    (``'endpoint'``), else none (``'none'``). Items without an integer id or a
    name are skipped; duplicates keep their first occurrence.
    """
    if isinstance(payload, dict) and "genres" in payload:
        raw_genres = _results(payload.get("genres"))
        raw_subs = payload.get("sub_genres")
    else:
        raw_genres = _results(payload)
        raw_subs = None

    genres, subs = [], []
    seen_genres, seen_subs = set(), set()
    nested_found = False

    def _add_sub(item, parent_id):
        if not isinstance(item, dict):
            return
        sid = _int_id(item.get("id"))
        name = (item.get("name") or "").strip()
        if sid is None or not name or sid in seen_subs:
            return
        seen_subs.add(sid)
        subs.append(
            {
                "beatport_id": sid,
                "name": name,
                "description": _description(item),
                "parent_beatport_id": parent_id,
            }
        )

    for item in raw_genres:
        if not isinstance(item, dict):
            continue
        gid = _int_id(item.get("id"))
        name = (item.get("name") or "").strip()
        if gid is None or not name or gid in seen_genres:
            continue
        seen_genres.add(gid)
        genres.append(
            {"beatport_id": gid, "name": name, "description": _description(item)}
        )
        nested = _nested_sub_genres(item)
        if nested is not None:
            nested_found = True
            for sub in nested:
                if isinstance(sub, dict):
                    _add_sub(sub, _parent_ref(sub) or gid)

    if nested_found:
        return genres, subs, "nested"
    if raw_subs is not None:
        for sub in _results(raw_subs):
            if isinstance(sub, dict):
                _add_sub(sub, _parent_ref(sub))
        return genres, subs, "endpoint"
    return genres, subs, "none"


# ──────────────────────────────────────────────────────────────
# Network read (Beatport API v4, counted pool)
# ──────────────────────────────────────────────────────────────


def fetch_taxonomy_payload() -> dict:
    """Read the raw taxonomy from the API: genres, plus the sub-genre endpoint
    only when the genres do not carry their sub-genres nested.

    Raises :class:`TaxonomyFetchError` on any Beatport error (stop errors
    included) — the caller writes nothing.
    """
    from workers.async_http import BeatportHTTPError, BeatportStopError
    from workers.beatport_curation import (
        BeatportPaginationTruncated,
        paginate,
        run_beatport,
    )

    async def _fetch(pool):
        genres = await paginate(pool, CATALOG_GENRES_PATH)
        payload = {"genres": genres}
        if not any(
            isinstance(g, dict) and _nested_sub_genres(g) is not None for g in genres
        ):
            payload["sub_genres"] = await paginate(pool, CATALOG_SUB_GENRES_PATH)
        return payload

    try:
        # Editorial side: whole daily cap (no reserve), a handful of calls.
        return run_beatport(_fetch, beatport_reserve=0)
    except BeatportStopError as err:
        raise TaxonomyFetchError(
            f"arrêt Beatport ({type(err).__name__}, HTTP {err.status_code} sur "
            f"{err.path}) — auth indisponible, 429 ou plafond quotidien atteint"
        ) from err
    except BeatportHTTPError as err:
        raise TaxonomyFetchError(
            f"erreur API Beatport HTTP {err.status_code} sur {err.path}"
        ) from err
    except BeatportPaginationTruncated as err:
        raise TaxonomyFetchError(str(err)) from err


# ──────────────────────────────────────────────────────────────
# Upsert
# ──────────────────────────────────────────────────────────────


def _new_stats() -> dict:
    return {
        "sub_genre_source": None,
        "genres_read": 0,
        "sub_genres_read": 0,
        "created": {KIND_GENRE: 0, KIND_SUB_GENRE: 0},
        "updated": {KIND_GENRE: 0, KIND_SUB_GENRE: 0},
        "unchanged": {KIND_GENRE: 0, KIND_SUB_GENRE: 0},
        "disappeared": [],  # (kind, beatport_id, name)
        "unknown_family": [],  # (beatport_id, name) of genres
        "orphan_sub_genres": [],  # (beatport_id, name, parent_beatport_id)
        "descriptions_found": 0,
        "updated_examples": [],  # (kind, beatport_id, changed fields)
    }


def _upsert(session, existing, kind, beatport_id, values, now, stats):
    """Create or update one row; returns it. ``values`` holds the _FIELDS."""
    row = existing.get((kind, beatport_id))
    if row is None:
        row = GenreTaxonomy(
            kind=kind, beatport_id=beatport_id, created_at=now, updated_at=now, **values
        )
        session.add(row)
        existing[(kind, beatport_id)] = row
        stats["created"][kind] += 1
        return row
    changed = []
    for field in _FIELDS:
        new = values[field]
        if field == "description" and new is None:
            continue  # never clear a stored description with an absent one
        if getattr(row, field) != new:
            setattr(row, field, new)
            changed.append(field)
    if changed:
        row.updated_at = now
        stats["updated"][kind] += 1
        if len(stats["updated_examples"]) < 20:
            stats["updated_examples"].append((kind, beatport_id, changed))
    else:
        stats["unchanged"][kind] += 1
    return row


def seed_taxonomy(session, payload, *, now=None) -> dict:
    """Upsert the taxonomy of ``payload`` (see :func:`parse_taxonomy`).

    Mutates the session (flushes to get genre ids) but does NOT commit — the
    caller commits (``--apply``) or rolls back (dry-run). Returns the stats.
    """
    now = now or datetime.now(timezone.utc)
    genres, subs, source = parse_taxonomy(payload)
    stats = _new_stats()
    stats["sub_genre_source"] = source
    stats["genres_read"] = len(genres)
    stats["sub_genres_read"] = len(subs)

    existing = {
        (row.kind, row.beatport_id): row
        for row in session.execute(select(GenreTaxonomy)).scalars()
    }
    seen = set()

    genre_rows = {}
    for g in genres:
        gid = g["beatport_id"]
        family = family_for_genre(gid)
        if family is None:
            stats["unknown_family"].append((gid, g["name"]))
        if g["description"]:
            stats["descriptions_found"] += 1
        values = {
            "name": g["name"],
            "parent_id": None,
            "category": category_for_genre(gid),
            "family": family,
            "description": g["description"],
        }
        genre_rows[gid] = _upsert(session, existing, KIND_GENRE, gid, values, now, stats)
        seen.add((KIND_GENRE, gid))
    session.flush()  # genre ids for the sub-genres' parent_id

    for s in subs:
        sid, parent_bp = s["beatport_id"], s["parent_beatport_id"]
        parent = genre_rows.get(parent_bp) if parent_bp is not None else None
        if parent is None and parent_bp is not None:
            # Parent known in base but absent from this answer: keep the link.
            parent = existing.get((KIND_GENRE, parent_bp))
        if parent is None:
            stats["orphan_sub_genres"].append((sid, s["name"], parent_bp))
        if s["description"]:
            stats["descriptions_found"] += 1
        values = {
            "name": s["name"],
            "parent_id": parent.id if parent is not None else None,
            # A sub-genre inherits the family/category of its genre (by id).
            "category": category_for_genre(parent_bp),
            "family": family_for_genre(parent_bp),
            "description": s["description"],
        }
        _upsert(session, existing, KIND_SUB_GENRE, sid, values, now, stats)
        seen.add((KIND_SUB_GENRE, sid))
    session.flush()

    # Sub-genres are only "disappeared" when the answer carried sub-genres at all.
    for (kind, bp_id), row in sorted(existing.items()):
        if (kind, bp_id) in seen:
            continue
        if kind == KIND_SUB_GENRE and source == "none":
            continue
        stats["disappeared"].append((kind, bp_id, row.name))
    return stats


# ──────────────────────────────────────────────────────────────
# Report / CLI
# ──────────────────────────────────────────────────────────────


def _print_report(stats, apply):
    verb = "écrits" if apply else "à écrire (dry-run)"
    print("\n=== Rapport taxonomie Beatport ===")
    print(f"  genres lus       : {stats['genres_read']}")
    print(
        f"  sous-genres lus  : {stats['sub_genres_read']}  "
        f"(source : {stats['sub_genre_source']})"
    )
    for kind, label in ((KIND_GENRE, "genres"), (KIND_SUB_GENRE, "sous-genres")):
        print(
            f"  {label:<12} {verb} — créés {stats['created'][kind]}, "
            f"mis à jour {stats['updated'][kind]}, "
            f"inchangés {stats['unchanged'][kind]}"
        )
    for kind, bp_id, fields in stats["updated_examples"]:
        print(f"    maj {kind} {bp_id} : {', '.join(fields)}")

    if stats["descriptions_found"]:
        print(f"  descriptions trouvées : {stats['descriptions_found']}")
    else:
        print("  descriptions trouvées : 0 — aucune description fournie par l'API")

    if stats["unknown_family"]:
        print(
            f"  ⚠ genres SANS famille connue ({len(stats['unknown_family'])}) — "
            "compléter workers/genre_families.GENRE_FAMILY :"
        )
        for gid, name in stats["unknown_family"]:
            print(f"    {gid}  {name}")
    else:
        print("  genres sans famille connue : 0")

    if stats["orphan_sub_genres"]:
        print(
            f"  ⚠ sous-genres sans genre parent trouvé "
            f"({len(stats['orphan_sub_genres'])}) :"
        )
        for sid, name, parent in stats["orphan_sub_genres"]:
            print(f"    {sid}  {name}  (genre annoncé : {parent})")

    if stats["disappeared"]:
        print(
            f"  disparus de Beatport ({len(stats['disappeared'])}) — "
            "conservés en base, rien supprimé :"
        )
        for kind, bp_id, name in stats["disappeared"]:
            print(f"    {kind} {bp_id}  {name}")
    else:
        print("  disparus de Beatport : 0")


def _load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main(apply=False, from_json=None, save_json=None) -> int:
    if from_json:
        try:
            payload = _load_json(from_json)
        except (OSError, ValueError) as err:
            print(f"ÉCHEC : lecture de {from_json} impossible ({err}) — rien écrit")
            return 1
    else:
        try:
            payload = fetch_taxonomy_payload()
        except TaxonomyFetchError as err:
            print(f"ÉCHEC : {err} — rien écrit")
            return 2
        if save_json:
            with open(save_json, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
            print(f"Réponse API sauvegardée dans {save_json}")

    genres, _subs, _src = parse_taxonomy(payload)
    if not genres:
        print("ÉCHEC : la réponse ne contient aucun genre — rien écrit")
        return 1

    engine = _get_engine()
    try:
        with Session(engine) as session:
            print(
                "=== APPLY — écriture de genre_taxonomy ==="
                if apply
                else "=== DRY-RUN — rien ne sera écrit (utiliser --apply) ==="
            )
            stats = seed_taxonomy(session, payload)
            if apply:
                session.commit()
            else:
                session.rollback()
            _print_report(stats, apply)
            if not apply:
                print("\nDry-run : transaction annulée. Relancer avec --apply pour écrire.")
            else:
                print("\nTerminé. Idempotent : une relance ne change rien.")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Seed genre_taxonomy from the Beatport API v4 genres and "
        "sub-genres (families via workers.genre_families). Dry-run by default; "
        "--apply to commit."
    )
    parser.add_argument(
        "--apply", action="store_true", help="write (default: dry-run, rolled back)"
    )
    parser.add_argument(
        "--from-json",
        dest="from_json",
        default=None,
        help="read the API answer from this JSON file instead of the network",
    )
    parser.add_argument(
        "--save-json",
        dest="save_json",
        default=None,
        help="save the API answer read from the network to this JSON file",
    )
    args = parser.parse_args()
    sys.exit(main(apply=args.apply, from_json=args.from_json, save_json=args.save_json))
