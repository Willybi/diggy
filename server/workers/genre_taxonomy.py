"""Beatport genre taxonomy lookup for the canonical track genre (C16, sync).

WHY — the Beatport API gives a track a genre id and a sub-genre id, each in its
own id space. The canonical genre stored on ``catalog`` points to OUR
``genre_taxonomy`` rows (seeded by ``scripts/seed_genre_taxonomy.py``), so every
Beatport enrichment path needs the ``(kind, beatport_id) → (taxonomy_id,
family)`` map. Reading the table for each title would be wasteful, so the map
is cached per process (per database bind) for ``TAXONOMY_CACHE_TTL_SECONDS``.

An EMPTY table is never cached: the taxonomy may be seeded after the worker
started, and the next call must see it.

``beatport_genre_values`` is PURE: it turns a normalized Beatport payload
(``beatport.client._normalize_api_track`` shape) into the keyword arguments of
``workers.genre_authority.apply_genre``.
"""

import time
import weakref

# One hour: the taxonomy only changes when the seed script is re-run.
TAXONOMY_CACHE_TTL_SECONDS = 3600

# {bind: (expires_at_monotonic, taxonomy map)} — keyed WEAKLY on the bind
# object itself (never on id(), which a new engine may reuse after a GC).
_CACHE = weakref.WeakKeyDictionary()
# Same keying for the full rows used by the API (names, descriptions — C16 L9).
_ROWS_CACHE = weakref.WeakKeyDictionary()


def _cache_key(session):
    """The session's bind (engine/connection), or None when not cacheable."""
    try:
        bind = session.get_bind()
        weakref.ref(bind)
    except Exception:  # noqa: BLE001 — stand-in session / non-weakrefable bind
        return None
    return bind


def clear_taxonomy_cache():
    """Forget every cached map (tests, or after a re-seed in the same process)."""
    _CACHE.clear()
    _ROWS_CACHE.clear()


def load_taxonomy_map(session, *, now=None) -> dict:
    """``{("genre"|"sub_genre", beatport_id): (taxonomy_id, family)}``.

    ``session`` is a sync SQLAlchemy Session (from the async side, call it via
    ``await db.run_sync(load_taxonomy_map)``). Cached per bind for
    ``TAXONOMY_CACHE_TTL_SECONDS``; an empty result is not cached.
    """
    from models import GenreTaxonomy
    from sqlalchemy import select

    clock = time.monotonic() if now is None else now
    key = _cache_key(session)
    if key is not None:
        hit = _CACHE.get(key)
        if hit is not None and hit[0] > clock:
            return hit[1]

    rows = session.execute(
        select(
            GenreTaxonomy.kind,
            GenreTaxonomy.beatport_id,
            GenreTaxonomy.id,
            GenreTaxonomy.family,
        )
    ).all()
    taxonomy = {
        (kind, beatport_id): (taxonomy_id, family)
        for kind, beatport_id, taxonomy_id, family in rows
    }
    if taxonomy and key is not None:
        _CACHE[key] = (clock + TAXONOMY_CACHE_TTL_SECONDS, taxonomy)
    return taxonomy


def load_taxonomy_rows(session, *, now=None) -> dict:
    """``{taxonomy_id: row dict}`` — every genre / sub-genre with its display fields.

    Row keys: ``id``, ``kind``, ``beatport_id``, ``name``, ``parent_id``,
    ``category``, ``family``, ``description``. Used by the API to resolve the
    names of a track's canonical genre without a per-row join, and to serve the
    public taxonomy. Same cache policy as :func:`load_taxonomy_map` (per bind,
    ``TAXONOMY_CACHE_TTL_SECONDS``, empty result never cached, cleared by
    :func:`clear_taxonomy_cache`). The returned dict is shared: never mutate it.
    """
    from models import GenreTaxonomy
    from sqlalchemy import select

    clock = time.monotonic() if now is None else now
    key = _cache_key(session)
    if key is not None:
        hit = _ROWS_CACHE.get(key)
        if hit is not None and hit[0] > clock:
            return hit[1]

    rows = session.execute(
        select(
            GenreTaxonomy.id,
            GenreTaxonomy.kind,
            GenreTaxonomy.beatport_id,
            GenreTaxonomy.name,
            GenreTaxonomy.parent_id,
            GenreTaxonomy.category,
            GenreTaxonomy.family,
            GenreTaxonomy.description,
        )
    ).all()
    taxonomy = {row.id: dict(row._mapping) for row in rows}
    if taxonomy and key is not None:
        _ROWS_CACHE[key] = (clock + TAXONOMY_CACHE_TTL_SECONDS, taxonomy)
    return taxonomy


def beatport_ref_id(obj):
    """Integer Beatport id of a ``{"id", "name"}`` dict, else None.

    Tolerates an old payload (``{"name"}`` only, or a bare string) and a
    ``[id, name]`` pair.
    """
    if isinstance(obj, dict):
        raw = obj.get("id")
    elif isinstance(obj, (list, tuple)) and obj:
        raw = obj[0]
    else:
        return None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def beatport_genre_values(bp_track, taxonomy):
    """``apply_genre`` keyword arguments for a Beatport payload, or None.

    None when the payload carries no genre id (no genre, or a payload produced
    before the id was kept) or when that id is unknown to the taxonomy. An
    unknown sub-genre only drops ``sub_genre_id``; the genre is still written.
    The family is the genre's. ``detail`` and ``confidence`` stay None
    (Beatport has no precise genre nor confidence).
    """
    if not bp_track or not taxonomy:
        return None
    genre_bp_id = beatport_ref_id(bp_track.get("genre"))
    if genre_bp_id is None:
        return None
    genre = taxonomy.get(("genre", genre_bp_id))
    if genre is None:
        return None
    genre_id, family = genre

    sub_genre_id = None
    sub_bp_id = beatport_ref_id(bp_track.get("sub_genre"))
    if sub_bp_id is not None:
        sub = taxonomy.get(("sub_genre", sub_bp_id))
        if sub is not None:
            sub_genre_id = sub[0]

    return {
        "genre_id": genre_id,
        "sub_genre_id": sub_genre_id,
        "family": family,
        "detail": None,
        "confidence": None,
    }
