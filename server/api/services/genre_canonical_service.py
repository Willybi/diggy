"""
Canonical genre service (C16 L9): display, filters and admin corrections of the
Beatport-referenced track genre (``catalog.genre_id`` / ``sub_genre_id`` /
``genre_family`` / ``genre_detail`` / ``genre_source``).

- Display: names come from the ``genre_taxonomy`` rows, loaded ONCE per process
  (``workers.genre_taxonomy.load_taxonomy_rows``, per-bind cache) — never a join
  per row.
- Filters: the « Autre » family (``workers.genre_families.OTHER``) is hidden by
  default on the lists; an unclassified (NULL) or mixed item is NEVER hidden.
  Playlists have no family column: their dominant family is computed on the fly
  with the SAME rule and thresholds as ``workers.genre_dominance``.
- Admin: writes go through ``workers.genre_authority`` (single authority rule).

Services raise LookupError (404) or ValueError (400), never HTTPException.
:class:`GenreConflictError` maps to 409 (Beatport genre without « forcer »).
"""

import json
import logging
from datetime import datetime, timezone

from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from workers.genre_authority import apply_genre, can_write, clear_genre
from workers.genre_dominance import dominant_family, read_thresholds
from workers.genre_families import FAMILY_LABELS, FAMILY_ORDER, OTHER
from workers.genre_taxonomy import load_taxonomy_rows

FAMILY_KEYS = frozenset(FAMILY_ORDER)

logger = logging.getLogger(__name__)

# Tracks per canonical family, shown next to each filter box. A global
# aggregate (one GROUP BY on the indexed genre_family), cached in Redis.
FAMILY_TRACK_COUNTS_KEY = "genres:family_track_counts"
FAMILY_TRACK_COUNTS_TTL = 3600

# Display fields of a track's canonical genre (CatalogEntryOut).
GENRE_DISPLAY_FIELDS = (
    "genre",
    "sub_genre",
    "genre_family",
    "genre_detail",
    "genre_source",
)


class GenreConflictError(Exception):
    """The track carries a Beatport genre and the admin did not tick « forcer »."""


# ── Parsing / filter helpers ─────────────────────────────────────────────────


def parse_family_csv(raw: str | None) -> list[str] | None:
    """CSV of family keys → list, None when empty. Unknown key → ValueError."""
    if not raw:
        return None
    out = [tok.strip() for tok in raw.split(",") if tok.strip()]
    unknown = [f for f in out if f not in FAMILY_KEYS]
    if unknown:
        raise ValueError(f"Famille inconnue : {', '.join(unknown)}")
    return list(dict.fromkeys(out)) or None


def parse_genre_id_csv(raw: str | None) -> list[int] | None:
    """CSV of taxonomy ids, defensively (non-int tokens dropped; empty → None)."""
    if not raw:
        return None
    out: list[int] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.append(int(tok))
        except ValueError:
            continue
    return out or None


def hides_other(family: list[str] | None, include_other: bool) -> bool:
    """True when the « Autre » items must be excluded.

    ``include_other=false`` (the list default) hides them, unless the explicit
    ``family`` filter asks for ``other`` — which is worth ``include_other=true``.
    """
    return not include_other and not (family and OTHER in family)


def not_other(column):
    """SQL predicate keeping NULL (unclassified / mixed) and non-« Autre » rows."""
    return or_(column.is_(None), column != OTHER)


def genre_selection_predicate(family, genre_id, *, family_col, genre_col, sub_genre_col):
    """SQL predicate of the family / genre selection, or None when neither is set.

    ``family`` (families checked whole) and ``genre_id`` (genres / sub-genres
    picked, matched on the genre OR the sub-genre) are a UNION: a row passes when
    it belongs to one of the families OR carries one of the genre ids. A single
    one alone restricts to it. The « Autre » rule (:func:`hides_other`) is applied
    separately by the caller.
    """
    clauses = []
    if family:
        clauses.append(family_col.in_(family))
    if genre_id:
        clauses.append(genre_col.in_(genre_id))
        clauses.append(sub_genre_col.in_(genre_id))
    return or_(*clauses) if clauses else None


def item_passes_genre_filters(
    item, *, family=None, genre_id=None, include_other=True
) -> bool:
    """In-memory twin of the catalog SQL genre filters (Radar « Pour toi » rows).

    ``item`` carries ``genre_family`` and ``genre`` / ``sub_genre`` refs (dict or
    model with an ``id``) like a ``CatalogEntryOut``. Same UNION semantics as
    :func:`genre_selection_predicate`.
    """
    fam = getattr(item, "genre_family", None)
    if family or genre_id:
        in_family = bool(family) and fam in family
        in_genre = False
        if genre_id:
            ids = {
                _ref_id(getattr(item, "genre", None)),
                _ref_id(getattr(item, "sub_genre", None)),
            }
            in_genre = bool(ids & set(genre_id))
        if not (in_family or in_genre):
            return False
    if hides_other(family, include_other) and fam == OTHER:
        return False
    return True


def _ref_id(ref):
    if ref is None:
        return None
    if isinstance(ref, dict):
        return ref.get("id")
    return getattr(ref, "id", None)


# ── Display ──────────────────────────────────────────────────────────────────


async def load_taxonomy(db: AsyncSession) -> dict:
    """``{taxonomy_id: row}`` (cached per process, see module docstring)."""
    return await db.run_sync(load_taxonomy_rows)


def _ref(taxonomy: dict, taxonomy_id):
    if taxonomy_id is None:
        return None
    row = taxonomy.get(taxonomy_id)
    if row is None:
        return None
    return {"id": row["id"], "name": row["name"]}


def genre_block(entry, taxonomy: dict) -> dict:
    """Display fields of ``entry``'s canonical genre (names resolved)."""
    return {
        "genre": _ref(taxonomy, getattr(entry, "genre_id", None)),
        "sub_genre": _ref(taxonomy, getattr(entry, "sub_genre_id", None)),
        "genre_family": getattr(entry, "genre_family", None),
        "genre_detail": getattr(entry, "genre_detail", None),
        "genre_source": getattr(entry, "genre_source", None),
    }


def admin_genre_block(entry) -> dict:
    """Admin-only fields of the canonical genre (Track Detail)."""
    return {
        "genre_confidence": entry.genre_confidence,
        "genre_forced": bool(entry.genre_forced),
        "ai_flagged_at": entry.ai_flagged_at,
    }


async def genre_blocks_for_ids(db: AsyncSession, catalog_ids) -> dict[int, dict]:
    """``{catalog_id: genre_block}`` for a bounded id set, in one query."""
    from models import CatalogEntry

    ids = list(catalog_ids)
    if not ids:
        return {}
    taxonomy = await load_taxonomy(db)
    rows = await db.execute(
        select(
            CatalogEntry.id,
            CatalogEntry.genre_id,
            CatalogEntry.sub_genre_id,
            CatalogEntry.genre_family,
            CatalogEntry.genre_detail,
            CatalogEntry.genre_source,
        ).where(CatalogEntry.id.in_(ids))
    )
    return {row.id: genre_block(row, taxonomy) for row in rows.all()}


# ── Public taxonomy ──────────────────────────────────────────────────────────


async def family_track_counts(db: AsyncSession, redis=None) -> dict[str, int]:
    """``{family: classified track count}`` over shared, non-masked rows.

    Aggregate only (accepted visibility residual, like the genre stats): the
    filter boxes show it so a family with nothing in it does not surprise.
    Cached ``FAMILY_TRACK_COUNTS_TTL`` in Redis, fail-open both ways.
    """
    if redis is not None:
        try:
            raw = await redis.get(FAMILY_TRACK_COUNTS_KEY)
        except Exception as exc:  # fail-open: Redis down → recompute
            logger.warning("family track counts cache read skipped: %s", exc)
            raw = None
        if raw:
            try:
                return {str(k): int(v) for k, v in json.loads(raw).items()}
            except Exception:  # corrupt payload → recompute
                pass

    from models import CatalogEntry

    rows = await db.execute(
        select(CatalogEntry.genre_family, func.count())
        .where(CatalogEntry.genre_family.is_not(None))
        .where(CatalogEntry.scope == "shared")
        .where(CatalogEntry.hidden_reason.is_(None))
        .group_by(CatalogEntry.genre_family)
    )
    counts = {fam: int(n) for fam, n in rows.all()}

    if redis is not None:
        try:
            await redis.setex(
                FAMILY_TRACK_COUNTS_KEY, FAMILY_TRACK_COUNTS_TTL, json.dumps(counts)
            )
        except Exception as exc:  # fail-open
            logger.warning("family track counts cache write skipped: %s", exc)
    return counts


async def get_taxonomy(db: AsyncSession, redis=None) -> dict:
    """Families (display order, FR label, genre count, classified track count)
    and genres with their sub-genres, to build the filters. Served from the
    process taxonomy cache (+ Redis for the track counts)."""
    taxonomy = await load_taxonomy(db)
    rank = {f: i for i, f in enumerate(FAMILY_ORDER)}

    subs_by_parent: dict[int, list[dict]] = {}
    for row in taxonomy.values():
        if row["kind"] == "sub_genre" and row["parent_id"] is not None:
            subs_by_parent.setdefault(row["parent_id"], []).append(row)

    genres = []
    for row in taxonomy.values():
        if row["kind"] != "genre":
            continue
        subs = sorted(
            subs_by_parent.get(row["id"], []), key=lambda r: (r["name"].lower(), r["id"])
        )
        genres.append(
            {
                "id": row["id"],
                "name": row["name"],
                "family": row["family"],
                "category": row["category"],
                "description": row["description"],
                "sub_genres": [
                    {"id": s["id"], "name": s["name"], "description": s["description"]}
                    for s in subs
                ],
            }
        )
    genres.sort(
        key=lambda g: (rank.get(g["family"], len(rank)), g["name"].lower(), g["id"])
    )

    counts: dict[str, int] = {}
    for g in genres:
        counts[g["family"]] = counts.get(g["family"], 0) + 1
    track_counts = await family_track_counts(db, redis)
    families = [
        {
            "key": f,
            "label": FAMILY_LABELS[f],
            "genre_count": counts.get(f, 0),
            "track_count": track_counts.get(f, 0),
        }
        for f in FAMILY_ORDER
    ]
    return {"families": families, "genres": genres}


# ── Playlists: dominant family on the fly ────────────────────────────────────


def _playlist_family_counts_subquery(user_id: int | None):
    """``(watched_entity_id, genre_family, n)`` over the visible classified tracks,
    each track counted once per playlist (radar_tracks may repeat a catalog_id)."""
    from models import CatalogEntry, RadarTrack

    from services.catalog_service import catalog_visible

    return (
        select(
            RadarTrack.watched_entity_id.label("entity_id"),
            CatalogEntry.genre_family.label("family"),
            func.count(func.distinct(CatalogEntry.id)).label("n"),
        )
        .join(CatalogEntry, CatalogEntry.id == RadarTrack.catalog_id)
        .where(
            RadarTrack.catalog_id.isnot(None),
            CatalogEntry.genre_family.isnot(None),
            catalog_visible(user_id),
        )
        .group_by(RadarTrack.watched_entity_id, CatalogEntry.genre_family)
        .subquery()
    )


def mostly_other_playlists(user_id: int | None):
    """SELECT of the playlist ids whose dominant family is « Autre ».

    SQL twin of ``genre_dominance.dominant_family`` for the ``other`` outcome,
    with the shared thresholds: at least ``min_tracks`` classified tracks, the
    « Autre » share ``>= min_share``, and « Autre » strictly ahead of every other
    family (``other`` is LAST in the tie-break order, so a tie never hides).
    """
    min_share, min_tracks = read_thresholds()
    counts = _playlist_family_counts_subquery(user_id)
    total = func.sum(counts.c.n)
    other_n = func.sum(case((counts.c.family == OTHER, counts.c.n), else_=0))
    best_rival = func.max(case((counts.c.family != OTHER, counts.c.n), else_=0))
    return (
        select(counts.c.entity_id)
        .group_by(counts.c.entity_id)
        .having(
            total >= min_tracks,
            other_n * literal(1.0) >= total * literal(min_share),
            other_n > best_rival,
        )
    )


async def playlist_families(
    db: AsyncSession, user_id: int | None, entity_ids
) -> dict[int, str | None]:
    """``{watched_entity_id: dominant family | None}`` for a page of playlists."""
    ids = list(entity_ids)
    if not ids:
        return {}
    counts = _playlist_family_counts_subquery(user_id)
    rows = await db.execute(
        select(counts.c.entity_id, counts.c.family, counts.c.n).where(
            counts.c.entity_id.in_(ids)
        )
    )
    by_entity: dict[int, dict[str, int]] = {}
    for entity_id, family, n in rows.all():
        by_entity.setdefault(entity_id, {})[family] = int(n)
    min_share, min_tracks = read_thresholds()
    return {
        eid: dominant_family(
            by_entity.get(eid, {}), min_share=min_share, min_tracks=min_tracks
        )
        for eid in ids
    }


# ── Admin corrections (Track Detail) ─────────────────────────────────────────


async def _get_entry(db: AsyncSession, catalog_id: int):
    from models import CatalogEntry

    entry = (
        await db.execute(select(CatalogEntry).where(CatalogEntry.id == catalog_id))
    ).scalar_one_or_none()
    if entry is None:
        raise LookupError("Catalog entry not found")
    return entry


async def _block_out(db: AsyncSession, entry) -> dict:
    taxonomy = await load_taxonomy(db)
    return {"catalog_id": entry.id, **genre_block(entry, taxonomy), **admin_genre_block(entry)}


async def set_admin_genre(
    db: AsyncSession,
    catalog_id: int,
    *,
    genre_id: int | None = None,
    sub_genre_id: int | None = None,
    family: str | None = None,
    detail: str | None = None,
    force: bool = False,
) -> dict:
    """Write an admin genre on a track (``apply_genre(source="admin")``).

    An electronic genre is chosen by ``genre_id`` (the family follows from it);
    ``family`` alone is only accepted for « Autre » (with an optional ``detail``).
    ``sub_genre_id`` must belong to ``genre_id``. A Beatport genre is only
    replaced with ``force`` (→ stored forced), else :class:`GenreConflictError`.
    Never commits. Returns the updated genre block.
    """
    entry = await _get_entry(db, catalog_id)
    detail = (detail or "").strip() or None

    if genre_id is None:
        if sub_genre_id is not None:
            raise ValueError("Un sous-genre exige son genre (genre_id)")
        if family is None:
            raise ValueError("genre_id ou family requis")
        if family != OTHER:
            raise ValueError(
                "Seule la famille « Autre » se choisit sans genre : "
                "choisissez un genre (genre_id)"
            )
        target_family = OTHER
    else:
        taxonomy = await load_taxonomy(db)
        genre = taxonomy.get(genre_id)
        if genre is None or genre["kind"] != "genre":
            raise ValueError("Genre inconnu")
        target_family = genre["family"]
        if family is not None and family != target_family:
            raise ValueError("La famille découle du genre choisi")
        if sub_genre_id is not None:
            sub = taxonomy.get(sub_genre_id)
            if sub is None or sub["kind"] != "sub_genre":
                raise ValueError("Sous-genre inconnu")
            if sub["parent_id"] != genre_id:
                raise ValueError("Ce sous-genre n'appartient pas au genre choisi")

    if not can_write(entry.genre_source, bool(entry.genre_forced), "admin", force=force):
        raise GenreConflictError(
            "Ce titre a un genre Beatport : cochez « forcer » pour le remplacer"
        )

    apply_genre(
        entry,
        source="admin",
        genre_id=genre_id,
        sub_genre_id=sub_genre_id,
        family=target_family,
        detail=detail,
        confidence=None,
        forced=force,
        now=datetime.now(timezone.utc),
    )
    await db.flush()
    return await _block_out(db, entry)


async def clear_admin_genre(db: AsyncSession, catalog_id: int) -> tuple[dict, bool]:
    """Remove the admin correction (forced included — the admin undoes their own
    decision) and make the track eligible again for the nightly model
    (``genre_model_at`` → NULL). No-op when the genre is not an admin one.
    Never commits. Returns ``(block, changed)``."""
    entry = await _get_entry(db, catalog_id)
    changed = False
    if entry.genre_source == "admin":
        # clear_genre never erases a forced block (protection against writers):
        # here the admin removes their own decision, so lift the force first.
        entry.genre_forced = False
        changed = clear_genre(entry, source="admin")
        entry.genre_model_at = None
        await db.flush()
    return await _block_out(db, entry), changed


async def set_ai_flag(db: AsyncSession, catalog_id: int, flagged: bool) -> dict:
    """Set / remove the « musique IA » marker (marker only, never a masking).
    An already-flagged track keeps its first flag date. Never commits."""
    entry = await _get_entry(db, catalog_id)
    if flagged:
        if entry.ai_flagged_at is None:
            entry.ai_flagged_at = datetime.now(timezone.utc)
    else:
        entry.ai_flagged_at = None
    await db.flush()
    return await _block_out(db, entry)
