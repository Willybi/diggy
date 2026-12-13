"""
Catalog service: list, detail, preview URL, avis update, crawl logs.

Services raise LookupError (404) or ValueError (400), never HTTPException.
"""

import asyncio
import json as _json
import logging
from collections import defaultdict
from datetime import date, datetime, timezone

import httpx
from sqlalchemy import String, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from services import genre_canonical_service
from services.genre_service import ensure_pillar_cache, genre_pillar

logger = logging.getLogger(__name__)

DEEZER_API = "https://api.deezer.com"

# Deezer signals failures (quota, gone resource) as HTTP 200 + {"error": ...}.
# Code 800 / type "DataException" is a *genuine* absence; every other error
# (quota code 4, "service busy" 700, ...) is transient. Mirror of
# workers/source_clients._deezer_get so this live endpoint stops treating a
# throttled response as "no preview" (intermittent 404s in prod).
DEEZER_ERROR_NO_DATA = 800

# One retry with a small backoff before surfacing a 503 on a transient failure.
# Module-level so tests can zero it (no real sleep).
_PREVIEW_RETRY_BACKOFF = 0.5  # seconds

# Resolved preview URLs are cached in Redis, keyed by Deezer track id: it takes
# the per-IP Deezer quota off the hot play path. TTL well under the ~1h exp that
# Deezer bakes into the preview URL itself. Fail-open (Redis down → recompute).
_PREVIEW_CACHE_PREFIX = "preview"
_PREVIEW_CACHE_TTL = 1800  # 30 min


class PreviewUnavailableError(Exception):
    """A preview could not be resolved for a *transient* reason (Deezer quota,
    5xx, network). Distinct from ``LookupError`` (genuine absence → 404): the
    router maps this to 503 so the client retries instead of the player treating
    the track as preview-less and closing."""


def catalog_visible(user_id: int | None):
    """SQLAlchemy predicate limiting catalog rows to those visible to a viewer.

    A guest (``user_id is None``) sees only shared, non-hidden rows. An
    authenticated user sees shared non-hidden rows, their own private rows, plus
    any row they hold a ``user_track`` for (their imported library). We branch
    explicitly on ``user_id is None`` rather than matching ``owner_id IS NULL``
    for guests, so a private row mistagged with a NULL owner never leaks.

    ``hidden_reason`` (reversible masking of undesirable rows) only gates the
    shared branch: a masked track disappears for every reader EXCEPT its owner
    and a viewer holding it in their library, whose library stays intact.

    The ``user_track`` clause is what un-blinds a Rekordbox importer whose track,
    deduped on the globally-UNIQUE ``normalized_key``, already points at another
    user's private row: the importer sees it through their own ``user_track``
    without that foreign row ever being mutated or promoted.
    """
    from models import CatalogEntry, UserTrack
    from sqlalchemy import and_, or_

    shared_visible = and_(
        CatalogEntry.scope == "shared", CatalogEntry.hidden_reason.is_(None)
    )
    if user_id is None:
        return shared_visible
    return or_(
        shared_visible,
        CatalogEntry.owner_id == user_id,
        select(UserTrack.user_id)
        .where(
            UserTrack.catalog_id == CatalogEntry.id,
            UserTrack.user_id == user_id,
        )
        .exists(),
    )


def catalog_visible_sql(user_id: int | None, alias: str = "c") -> str:
    """Raw-SQL twin of :func:`catalog_visible` for ``text()`` queries.

    Returns a boolean SQL fragment scoping the catalog rows of table ``alias``.
    When ``user_id`` is not None the caller must bind ``:viewer_id`` to it — the
    same bind is reused by the ``user_track`` EXISTS clause, so no extra parameter
    is introduced. The subquery's internal alias ``utv`` is chosen to avoid any
    collision with the catalog aliases used at the call sites (``c`` / ``catalog``).

    Same masking semantics as the ORM twin: ``{alias}.hidden_reason IS NULL``
    gates the shared branch only, so ``alias`` MUST designate a ``catalog`` table
    (the column exists nowhere else). No extra bind parameter is introduced.
    """
    shared_visible = f"({alias}.scope = 'shared' AND {alias}.hidden_reason IS NULL)"
    if user_id is None:
        return shared_visible
    return (
        f"({shared_visible} OR {alias}.owner_id = :viewer_id"
        f" OR EXISTS (SELECT 1 FROM user_tracks utv"
        f" WHERE utv.catalog_id = {alias}.id AND utv.user_id = :viewer_id))"
    )


def resolve_import_catalog_entry(existing, user_id: int, title, artist):
    """Bind an incoming Rekordbox track to a catalog row, honouring scope.

    ``existing`` is the row matched on ``normalized_key`` (globally UNIQUE, so at
    most one) or ``None``. Returns the row the importer's ``user_track`` should
    point at — or ``None`` when the caller must create a fresh ``private`` row
    owned by ``user_id``. Kept free of any session so the sync import worker and
    the async test suite share one decision.

    Rules:

    * no match           -> ``None`` (caller creates a private row, owner = importer)
    * ``shared`` match     -> reuse as-is; a shared canonical row is never mutated
      by an import
    * own ``private``      -> reuse and refresh its title/artist
    * foreign ``private``  -> reuse as-is, WITHOUT any mutation

    ``normalized_key`` is globally UNIQUE, so two users cannot each hold a private
    row for the same track: we cannot "separate" the importer onto a second
    private row. We also never mutate another user's row — not scope, not
    ``owner_id``, not title/artist: promoting it would leak A's private track to
    guests and every other user. The importer's blindness is fixed at the read
    layer instead — :func:`catalog_visible` grants sight of any row the viewer
    holds a ``user_track`` for, so the importer sees the track through their own
    ``user_track`` while the row stays ``private`` and owned by A. This honours
    "err toward separation": the foreign row is left completely untouched.
    """
    if existing is None:
        return None

    if existing.scope == "shared":
        return existing  # shared canonical row: never mutated by an import

    # existing.scope == "private"
    if existing.owner_id != user_id:
        # Another user's private row. Never mutate it (no promotion, no field
        # write) — that would leak their track. The importer sees it through
        # their own user_track via catalog_visible's user_track clause.
        return existing

    # The importer's own private row: refresh its title/artist.
    existing.title = title or existing.title
    existing.artist = artist or existing.artist
    return existing


async def list_catalog(
    db: AsyncSession,
    user_id: int | None,
    skip: int,
    limit: int,
    in_lib: bool | None = None,
    search: str | None = None,
    genre: list[str] | None = None,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    key: list[str] | None = None,
    artist_id: list[int] | None = None,
    duration_min: int | None = None,
    duration_max: int | None = None,
    has_preview: bool | None = None,
    avis: str | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    label: str | None = None,
    sort: str | None = None,
    order: str = "desc",
    catalog_ids: list[int] | None = None,
    family: list[str] | None = None,
    genre_id: list[int] | None = None,
    include_other: bool = True,
):
    """Paginated Explorer listing (also the canonical row builder of the Radar
    trend rows, via ``catalog_ids``).

    C16 canonical-genre filters: ``family`` (family keys), ``genre_id`` (taxonomy
    ids, matched on the genre OR the sub-genre) and ``include_other``. When both
    ``family`` and ``genre_id`` are given they combine as a UNION (a row in one of
    the families OR carrying one of the ids); ``other`` in ``family`` is worth
    ``include_other=True`` and brings the « Autre » rows into that union. The service
    default ``include_other=True`` keeps internal callers unchanged; the public
    route defaults it to False (« Autre » hidden, unclassified always shown).
    """
    from models import (
        Artist,
        CatalogArtist,
        CatalogEntry,
        DJSet,
        RadarTrack,
        RadarTrend,
        SetTrack,
        UserOpinion,
        UserTrack,
    )
    from schemas import ArtistRef, CatalogEntryOut, CatalogList, GenreRef
    from sqlalchemy import or_
    from trackid.reliability import set_reliable
    from utils import like_escape

    ut_sub = (
        select(
            UserTrack.catalog_id,
            UserTrack.rb_bpm,
            UserTrack.rb_key,
            UserTrack.rb_mytags,
            UserTrack.has_artwork.label("ut_has_artwork"),
            UserTrack.avis.label("ut_avis"),
        )
        .where(UserTrack.user_id == user_id)
        .subquery()
    )
    # Canonical opinions: covers tracks outside the library (no user_tracks row)
    uo_sub = (
        select(
            UserOpinion.entity_key,
            UserOpinion.opinion,
        )
        .where(UserOpinion.user_id == user_id, UserOpinion.entity_type == "track")
        .subquery()
    )
    avis_col = func.coalesce(uo_sub.c.opinion, ut_sub.c.ut_avis)
    # Rekordbox values are authoritative for the viewer (project invariant):
    # filters and sorts on bpm/key go through the same coalesce as the output.
    bpm_col = func.coalesce(ut_sub.c.rb_bpm, CatalogEntry.bpm)
    key_col = func.coalesce(ut_sub.c.rb_key, CatalogEntry.key)

    # nb_radar_playlists / nb_radar_sets / trend_* are NOT joined here anymore:
    # they were whole-table GROUP BY subqueries LEFT-JOINed to the paginated
    # query (aggregating ALL of radar_tracks / set_tracks / radar_trends on
    # every request) — ~8.5s/page once the catalog reached ~683k rows and
    # set_tracks ~1.4M. They are batch-fetched AFTER pagination for the page
    # ids only (same pattern as the artists batch below), identical values.
    select_cols = [
        CatalogEntry,
        ut_sub.c.catalog_id.label("ut_catalog_id"),
        ut_sub.c.rb_bpm.label("ut_bpm"),
        ut_sub.c.rb_key.label("ut_key"),
        ut_sub.c.rb_mytags.label("ut_tags"),
        ut_sub.c.ut_has_artwork.label("ut_has_artwork"),
        avis_col.label("avis"),
    ]

    query = (
        select(*select_cols)
        .outerjoin(ut_sub, CatalogEntry.id == ut_sub.c.catalog_id)
        .outerjoin(uo_sub, uo_sub.c.entity_key == cast(CatalogEntry.id, String))
        .where(catalog_visible(user_id))
    )

    # Additive restriction to an explicit id set (Radar bi-score feed reuses this
    # canonical builder for its trend rows). None = Explorer behaviour unchanged;
    # an empty list correctly yields no rows.
    if catalog_ids is not None:
        query = query.where(CatalogEntry.id.in_(catalog_ids))

    if in_lib is True:
        query = query.where(ut_sub.c.catalog_id.isnot(None))
    elif in_lib is False:
        query = query.where(ut_sub.c.catalog_id.is_(None))

    if genre:
        query = query.where(or_(*[CatalogEntry.genres.any(g) for g in genre]))
    if search:
        pattern = f"%{like_escape(search)}%"
        # X4.g: mirror the artist search fix (X4.f) — also match a space-insensitive
        # "compact" form on TITLE and ARTIST so a track by a letter-spaced stylised
        # name ("t e s t p r e s s") is found by its collapsed spelling
        # ("testpress"). Additive OR — never removes an existing result. Label is
        # out of scope (title + artist only). Stripping spaces before escaping is
        # correct: a space is not a LIKE metacharacter.
        compact = f"%{like_escape(search.replace(' ', ''))}%"
        query = query.where(
            CatalogEntry.title.ilike(pattern, escape="\\")
            | CatalogEntry.artist.ilike(pattern, escape="\\")
            | CatalogEntry.label.ilike(pattern, escape="\\")
            | func.replace(CatalogEntry.title, " ", "").ilike(compact, escape="\\")
            | func.replace(CatalogEntry.artist, " ", "").ilike(compact, escape="\\")
        )
    if bpm_min is not None:
        query = query.where(bpm_col >= bpm_min)
    if bpm_max is not None:
        query = query.where(bpm_col <= bpm_max)
    if key:
        query = query.where(key_col.in_(key))
    if artist_id:
        query = query.where(
            select(CatalogArtist.catalog_id)
            .where(
                CatalogArtist.catalog_id == CatalogEntry.id,
                CatalogArtist.artist_id.in_(artist_id),
            )
            .exists()
        )
    if duration_min is not None:
        query = query.where(CatalogEntry.duration_ms >= duration_min)
    if duration_max is not None:
        query = query.where(CatalogEntry.duration_ms <= duration_max)
    if has_preview is True:
        query = query.where(CatalogEntry.has_preview.is_(True))
    if avis == "none":
        # No opinion at all for this viewer (neither canonical nor denormalized)
        query = query.where(avis_col.is_(None))
    elif avis:
        query = query.where(avis_col == avis)
    # Year bounds expressed as date bounds (cross-DB, no extract())
    if year_min is not None:
        query = query.where(CatalogEntry.release_date >= date(year_min, 1, 1))
    if year_max is not None:
        query = query.where(CatalogEntry.release_date <= date(year_max, 12, 31))
    if label:
        query = query.where(
            CatalogEntry.label.ilike(f"%{like_escape(label)}%", escape="\\")
        )
    # C16 canonical genre filters: family ∪ genre ids (see the docstring).
    genre_pred = genre_canonical_service.genre_selection_predicate(
        family,
        genre_id,
        family_col=CatalogEntry.genre_family,
        genre_col=CatalogEntry.genre_id,
        sub_genre_col=CatalogEntry.sub_genre_id,
    )
    if genre_pred is not None:
        query = query.where(genre_pred)
    if genre_canonical_service.hides_other(family, include_other):
        query = query.where(genre_canonical_service.not_other(CatalogEntry.genre_family))

    await ensure_pillar_cache(db)

    def dir_fn(c):
        return c.desc() if order != "asc" else c.asc()

    if sort == "title":
        # Case-insensitive + leading/trailing spaces trimmed so ' Baseline' sorts
        # as "baseline", not before the letters. lower/trim are cross-DB (PG+SQLite).
        order_cols = [func.lower(func.trim(CatalogEntry.title))]
    elif sort == "artist":
        # Same case/trim normalization; nullif(trim, '') turns an empty artist into
        # NULL so the existing .nulls_last() pushes value-less rows to the end.
        order_cols = [func.lower(func.nullif(func.trim(CatalogEntry.artist), ""))]
    elif sort == "bpm":
        # bpm_col keeps its rb/catalog coalesce; the bare column lets .nulls_last()
        # push value-less tracks to the end (a coalesce(..., 0) would sink them to
        # the top in asc, inconsistent with title/artist/key/release_date).
        order_cols = [bpm_col]
    elif sort == "key":
        # Harmonic (Camelot) order, cross-DB: length() first puts 2A before 10A
        order_cols = [func.length(key_col), key_col]
    elif sort == "duration_ms":
        order_cols = [CatalogEntry.duration_ms]
    elif sort == "release_date":
        order_cols = [CatalogEntry.release_date]
    else:
        # Default: newest catalog entries first
        order_cols = [CatalogEntry.created_at]

    # NULLs always last + stable id tiebreak for pagination (lesson A1-02)
    query = query.order_by(
        *[dir_fn(c).nulls_last() for c in order_cols],
        dir_fn(CatalogEntry.id),
    )

    total_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = total_result.scalar()

    result = await db.execute(query.offset(skip).limit(limit))
    rows = result.all()

    page_ids = [row[0].id for row in rows]
    taxonomy = await genre_canonical_service.load_taxonomy(db) if page_ids else {}
    artists_by_catalog: dict[int, list] = defaultdict(list)
    nb_playlists_by_id: dict[int, int] = {}
    nb_sets_by_id: dict[int, int] = {}
    trend_by_id: dict[int, tuple[int | None, float | None]] = {}
    if page_ids:
        ca_result = await db.execute(
            select(
                CatalogArtist.catalog_id,
                Artist.id,
                Artist.name,
                CatalogArtist.role,
                Artist.has_artwork,
            )
            .join(Artist, Artist.id == CatalogArtist.artist_id)
            .where(CatalogArtist.catalog_id.in_(page_ids))
            .order_by(CatalogArtist.catalog_id, CatalogArtist.position)
        )
        for ca_cid, a_id, a_name, a_role, a_art in ca_result.all():
            artists_by_catalog[ca_cid].append(
                ArtistRef(id=a_id, name=a_name, role=a_role, has_artwork=a_art)
            )

        rc_rows = await db.execute(
            select(
                RadarTrack.catalog_id,
                func.count(func.distinct(RadarTrack.watched_entity_id)),
            )
            .where(RadarTrack.catalog_id.in_(page_ids))
            .group_by(RadarTrack.catalog_id)
        )
        nb_playlists_by_id = dict(rc_rows.all())

        sc_rows = await db.execute(
            select(SetTrack.catalog_id, func.count(func.distinct(SetTrack.set_id)))
            # C8: join `sets` to drop unreliable TrackID sets from the count. No
            # roots-only filter on purpose — it counts every set holding the track.
            .join(DJSet, DJSet.id == SetTrack.set_id)
            .where(SetTrack.catalog_id.in_(page_ids), set_reliable())
            .group_by(SetTrack.catalog_id)
        )
        nb_sets_by_id = dict(sc_rows.all())

        # trend_score_10 normalizes against the GLOBAL radar_trends max — same
        # semantics as the old max() OVER () window over the whole table.
        max_trend = (
            await db.execute(select(func.max(RadarTrend.trend_score)))
        ).scalar()
        tr_rows = await db.execute(
            select(
                RadarTrend.catalog_id, RadarTrend.rank_global, RadarTrend.trend_score
            ).where(RadarTrend.catalog_id.in_(page_ids))
        )
        for t_cid, t_rank, t_score in tr_rows.all():
            score_10 = None
            if t_score is not None and max_trend:
                score_10 = t_score / max_trend * 10
            trend_by_id[t_cid] = (t_rank, score_10)

    entries = []
    for row in rows:
        entry = row[0]
        is_in_lib = row[1] is not None
        ut_bpm = row[2]
        ut_key = row[3]
        ut_tags = row[4]
        ut_has_artwork = row[5]
        row_avis = row[6]
        nb_playlists = nb_playlists_by_id.get(entry.id, 0)
        nb_sets = nb_sets_by_id.get(entry.id, 0)
        t_rank, t_score_10 = trend_by_id.get(entry.id, (None, None))
        entry_artists = artists_by_catalog.get(entry.id, [])
        art_id = entry_artists[0].id if entry_artists else None

        lib_style = None
        if ut_tags:
            try:
                tags = ut_tags if isinstance(ut_tags, list) else _json.loads(ut_tags)
                lib_style = tags[0] if tags else None
            except Exception:
                pass

        genre_refs = []
        for g in entry.genres or []:
            p, d = genre_pillar(g)
            genre_refs.append(GenreRef(name=g, pillar=p, depth=d))

        entries.append(
            CatalogEntryOut(
                id=entry.id,
                title=entry.title,
                artist=entry.artist,
                isrc=entry.isrc,
                bpm=ut_bpm if ut_bpm is not None else entry.bpm,
                key=ut_key if ut_key is not None else entry.key,
                # When the shown BPM is the viewer's Rekordbox value (coalesce hit),
                # its provenance is 'rekordbox', not the catalog's bpm_source — so the
                # front only flags "estimé" when the displayed value is the catalog
                # 'analysis' bpm. key_source is untouched (key is not backfilled).
                bpm_source="rekordbox" if ut_bpm is not None else entry.bpm_source,
                duration_ms=entry.duration_ms,
                genres=genre_refs,
                release_date=entry.release_date,
                has_artwork=ut_has_artwork if ut_has_artwork else entry.has_artwork,
                lib_track_id=None,
                has_preview=entry.has_preview,
                beatport_id=entry.beatport_id,
                created_at=entry.created_at,
                in_lib=is_in_lib,
                nb_radar_playlists=nb_playlists or 0,
                nb_radar_sets=nb_sets or 0,
                style=lib_style,
                avis=row_avis,
                trend_rank=t_rank,
                trend_score_10=round(t_score_10, 1) if t_score_10 is not None else None,
                artist_id=art_id,
                artists=entry_artists,
                **genre_canonical_service.genre_block(entry, taxonomy),
            )
        )

    return CatalogList(total=total, items=entries)


async def get_detail(
    db: AsyncSession, catalog_id: int, user_id: int | None, is_admin: bool = False
):
    """Track Detail. ``is_admin`` adds the admin-only canonical-genre fields
    (confidence, forced, AI flag) — None for every other viewer."""
    from models import (
        Artist,
        CatalogArtist,
        CatalogEntry,
        DJSet,
        RadarTrack,
        SetTrack,
        UserOpinion,
        UserTrack,
        WatchedEntity,
    )
    from schemas import (
        ArtistRef,
        CatalogDetailOut,
        GenreRef,
        RadarAppearanceOut,
        SameArtistTrackOut,
        SetAppearanceOut,
    )
    from trackid.reliability import set_reliable

    result = await db.execute(
        select(CatalogEntry).where(
            CatalogEntry.id == catalog_id, catalog_visible(user_id)
        )
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise LookupError("Catalog entry not found")

    ut_result = await db.execute(
        select(UserTrack)
        .where(UserTrack.catalog_id == catalog_id, UserTrack.user_id == user_id)
        .limit(1)
    )
    ut = ut_result.scalar_one_or_none()
    in_lib = ut is not None

    # Canonical opinion (covers tracks outside the library); fall back to
    # the denormalized user_tracks.avis for consistency with list_catalog.
    avis = None
    if user_id is not None:
        op_result = await db.execute(
            select(UserOpinion)
            .where(
                UserOpinion.user_id == user_id,
                UserOpinion.entity_type == "track",
                UserOpinion.entity_key == str(catalog_id),
            )
            .limit(1)
        )
        op = op_result.scalar_one_or_none()
        avis = op.opinion if op else (ut.avis if ut else None)
    ut_tags: list[str] = []
    lib_style = None
    if ut and ut.rb_mytags:
        try:
            ut_tags = (
                ut.rb_mytags
                if isinstance(ut.rb_mytags, list)
                else _json.loads(ut.rb_mytags)
            )
            lib_style = ut_tags[0] if ut_tags else None
        except Exception:
            pass

    radar_result = await db.execute(
        select(
            RadarTrack.watched_entity_id,
            WatchedEntity.title,
            WatchedEntity.source,
            RadarTrack.detected_at,
        )
        .join(WatchedEntity, WatchedEntity.id == RadarTrack.watched_entity_id)
        .where(RadarTrack.catalog_id == catalog_id)
        .order_by(RadarTrack.detected_at.desc())
        .limit(10)
    )
    radar_appearances = [
        RadarAppearanceOut(
            playlist_id=r[0],
            playlist_title=r[1],
            playlist_source=r[2],
            detected_at=r[3],
        )
        for r in radar_result.all()
    ]

    # C8: exclude unreliable TrackID sets from the appearances (and thus from
    # nb_radar_sets = len(set_appearances) below). Only reliability is added:
    # set_appearances carries no roots-only filter today, so it is left iso on
    # that axis to keep the direct-track view unchanged apart from reliability.
    set_result = await db.execute(
        select(DJSet.id, DJSet.title, DJSet.played_date, SetTrack.timecode_ms)
        .join(DJSet, DJSet.id == SetTrack.set_id)
        .where(SetTrack.catalog_id == catalog_id, set_reliable())
        .order_by(DJSet.played_date.desc().nulls_last())
        .limit(10)
    )
    set_appearances = [
        SetAppearanceOut(
            set_id=r[0], set_title=r[1], played_date=r[2], timecode_ms=r[3]
        )
        for r in set_result.all()
    ]

    ca_result = await db.execute(
        select(Artist.id, Artist.name, CatalogArtist.role, Artist.has_artwork)
        .join(Artist, Artist.id == CatalogArtist.artist_id)
        .where(CatalogArtist.catalog_id == catalog_id)
        .order_by(CatalogArtist.position)
    )
    entry_artists = [
        ArtistRef(id=a_id, name=a_name, role=a_role, has_artwork=a_art)
        for a_id, a_name, a_role, a_art in ca_result.all()
    ]
    entry_artist_id = entry_artists[0].id if entry_artists else None

    same_artist = []
    entry_artist_ids = [a.id for a in entry_artists]
    if entry_artist_ids:
        shared_catalog_ids = (
            select(CatalogArtist.catalog_id)
            .where(CatalogArtist.artist_id.in_(entry_artist_ids))
            .where(CatalogArtist.catalog_id != catalog_id)
            .distinct()
            .subquery()
        )
        sa_ut_sub = (
            select(UserTrack.catalog_id)
            .where(UserTrack.user_id == user_id)
            .subquery()
        )
        sa_result = await db.execute(
            select(
                CatalogEntry.id,
                CatalogEntry.title,
                CatalogEntry.artist,
                CatalogEntry.bpm,
                CatalogEntry.key,
                CatalogEntry.duration_ms,
                CatalogEntry.has_artwork,
                CatalogEntry.has_preview,
                CatalogEntry.bpm_source,
                sa_ut_sub.c.catalog_id.label("sa_ut_cid"),
                CatalogEntry.beatport_id,
            )
            .outerjoin(sa_ut_sub, CatalogEntry.id == sa_ut_sub.c.catalog_id)
            .where(CatalogEntry.id.in_(select(shared_catalog_ids.c.catalog_id)))
            .where(catalog_visible(user_id))
            .order_by(sa_ut_sub.c.catalog_id.desc().nulls_last(), CatalogEntry.id)
            .limit(10)
        )
        sa_rows = sa_result.all()
        sa_ids = [r[0] for r in sa_rows]
        sa_artists_map: dict[int, list] = defaultdict(list)
        if sa_ids:
            sa_ca = await db.execute(
                select(
                    CatalogArtist.catalog_id,
                    Artist.id,
                    Artist.name,
                    CatalogArtist.role,
                    Artist.has_artwork,
                )
                .join(Artist, Artist.id == CatalogArtist.artist_id)
                .where(CatalogArtist.catalog_id.in_(sa_ids))
                .order_by(CatalogArtist.catalog_id, CatalogArtist.position)
            )
            for ca_cid, a_id, a_name, a_role, a_art in sa_ca.all():
                sa_artists_map[ca_cid].append(
                    ArtistRef(id=a_id, name=a_name, role=a_role, has_artwork=a_art)
                )
        same_artist = [
            SameArtistTrackOut(
                id=r[0],
                title=r[1],
                artist=r[2],
                bpm=r[3],
                key=r[4],
                duration_ms=r[5],
                has_artwork=r[6],
                has_preview=r[7],
                # These related tracks show the catalog bpm (no rb coalesce), so the
                # catalog provenance carries straight through.
                bpm_source=r[8],
                in_lib=r[9] is not None,
                beatport_id=r[10],
                artists=sa_artists_map.get(r[0], []),
            )
            for r in sa_rows
        ]

    genre_refs = [
        GenreRef(name=g, pillar=p, depth=d)
        for g in (entry.genres or [])
        for p, d in [genre_pillar(g)]
    ]
    taxonomy = await genre_canonical_service.load_taxonomy(db)
    canonical = genre_canonical_service.genre_block(entry, taxonomy)
    if is_admin:
        canonical.update(genre_canonical_service.admin_genre_block(entry))

    return CatalogDetailOut(
        id=entry.id,
        title=entry.title,
        artist=entry.artist,
        isrc=entry.isrc,
        bpm=ut.rb_bpm if ut and ut.rb_bpm else entry.bpm,
        key=ut.rb_key if ut and ut.rb_key else entry.key,
        # Same override as list_catalog: a coalesced Rekordbox bpm is 'rekordbox',
        # otherwise the catalog provenance (may be 'analysis' → front flags "estimé").
        bpm_source="rekordbox" if ut and ut.rb_bpm else entry.bpm_source,
        duration_ms=entry.duration_ms,
        genres=genre_refs,
        label=entry.label,
        deezer_id=entry.deezer_id,
        beatport_id=entry.beatport_id,
        release_date=entry.release_date,
        has_artwork=ut.has_artwork if ut and ut.has_artwork else entry.has_artwork,
        has_preview=entry.has_preview,
        created_at=entry.created_at,
        in_lib=in_lib,
        nb_radar_playlists=len(radar_appearances),
        nb_radar_sets=len(set_appearances),
        style=lib_style,
        avis=avis,
        artist_id=entry_artist_id,
        artists=entry_artists,
        lib_track_id=ut.rekordbox_id if ut else None,
        radar_appearances=radar_appearances,
        set_appearances=set_appearances,
        same_artist_tracks=same_artist,
        tags=ut_tags,
        **canonical,
    )


async def _preview_cache_get(redis, deezer_track_id: str) -> str | None:
    if redis is None:
        return None
    try:
        return await redis.get(f"{_PREVIEW_CACHE_PREFIX}:{deezer_track_id}")
    except Exception as exc:  # fail-open: Redis down/unsupported → recompute
        logger.warning("preview cache read skipped (Redis unavailable): %s", exc)
        return None


async def _preview_cache_set(redis, deezer_track_id: str, url: str) -> None:
    if redis is None:
        return
    try:
        await redis.setex(f"{_PREVIEW_CACHE_PREFIX}:{deezer_track_id}", _PREVIEW_CACHE_TTL, url)
    except Exception as exc:  # fail-open
        logger.warning("preview cache write skipped (Redis unavailable): %s", exc)


async def _fetch_deezer_preview(deezer_track_id: str) -> str:
    """One live fetch of a track's preview URL from Deezer.

    Both the HTTP status *and* the JSON error payload are inspected, because
    Deezer reports failures as HTTP 200 + ``{"error": ...}`` (mirror of
    ``workers/source_clients._deezer_get``). Raises ``PreviewUnavailableError``
    on a transient failure (quota / 5xx / network) and ``LookupError`` on a
    genuine absence (DataException / code 800). Returns the preview URL string
    otherwise (possibly empty when the track simply has none)."""
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(f"{DEEZER_API}/track/{deezer_track_id}")
        if resp.status_code != 200:
            raise PreviewUnavailableError(f"Deezer HTTP {resp.status_code}")
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:  # network/timeout/bad JSON → transient
        raise PreviewUnavailableError(str(exc)) from exc

    error = data.get("error") if isinstance(data, dict) else None
    if error:
        if error.get("code") == DEEZER_ERROR_NO_DATA or error.get("type") == "DataException":
            raise LookupError("No preview available")  # confirmed gone
        raise PreviewUnavailableError(f"Deezer error {error}")  # quota / busy / ...

    return (data.get("preview") or "").strip()


async def _mark_no_preview(db: AsyncSession, catalog_id: int) -> None:
    """Best-effort self-heal: Deezer confirmed the track has no preview, so drop
    ``has_preview`` and stop the UI offering Play. Never fails the request."""
    from models import CatalogEntry

    try:
        await db.execute(
            update(CatalogEntry)
            .where(CatalogEntry.id == catalog_id)
            .values(has_preview=False)
        )
        await db.commit()
    except Exception as exc:
        logger.warning("could not stamp has_preview=False for %s: %s", catalog_id, exc)
        await db.rollback()


async def get_preview_url(
    db: AsyncSession, catalog_id: int, user_id: int | None, redis=None
) -> dict:
    from models import CatalogEntry, RadarTrack, UserOpinion, UserTrack

    # Visibility guard: a private entry owned by someone else is "not found".
    vis = await db.execute(
        select(CatalogEntry.id).where(
            CatalogEntry.id == catalog_id, catalog_visible(user_id)
        )
    )
    if not vis.scalar_one_or_none():
        raise LookupError("Catalog entry not found")

    # Current avis, resolved like get_detail (canonical UserOpinion first, then
    # the denormalized user_tracks.avis): the player bar shows like/dislike for
    # the playing track regardless of which listing launched it, so the play
    # request is the one moment every context shares to learn the truth.
    avis = None
    if user_id is not None:
        op = (
            await db.execute(
                select(UserOpinion.opinion)
                .where(
                    UserOpinion.user_id == user_id,
                    UserOpinion.entity_type == "track",
                    UserOpinion.entity_key == str(catalog_id),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        avis = op or (
            await db.execute(
                select(UserTrack.avis)
                .where(
                    UserTrack.user_id == user_id,
                    UserTrack.catalog_id == catalog_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    r = await db.execute(
        select(RadarTrack.external_track_id)
        .where(RadarTrack.catalog_id == catalog_id, RadarTrack.source == "deezer")
        .limit(1)
    )
    row = r.first()
    deezer_track_id = row[0] if row else None

    if not deezer_track_id:
        r2 = await db.execute(
            select(CatalogEntry.deezer_id).where(CatalogEntry.id == catalog_id)
        )
        row2 = r2.first()
        deezer_track_id = row2[0] if row2 and row2[0] else None

    if not deezer_track_id:
        raise LookupError("No Deezer source for this entry")

    deezer_track_id = str(deezer_track_id)

    cached = await _preview_cache_get(redis, deezer_track_id)
    if cached:
        return {"preview_url": cached, "avis": avis}

    try:
        try:
            preview = await _fetch_deezer_preview(deezer_track_id)
        except PreviewUnavailableError:
            # Transient (quota / 5xx / network): one retry with a small backoff
            # before surfacing 503. A genuine absence (LookupError) is not retried.
            await asyncio.sleep(_PREVIEW_RETRY_BACKOFF)
            preview = await _fetch_deezer_preview(deezer_track_id)
    except LookupError:
        # Deezer authoritatively reports the track gone (DataException/800).
        await _mark_no_preview(db, catalog_id)
        raise

    if not preview:
        # HTTP 200, no error, but no preview field: a genuine absence for this
        # request. Not stamped — it can be region-scoped rather than permanent.
        raise LookupError("No preview available")

    await _preview_cache_set(redis, deezer_track_id, preview)
    return {"preview_url": preview, "avis": avis}


async def update_avis(
    db: AsyncSession, catalog_id: int, user_id: int, avis: str | None, redis=None
) -> dict:
    from models import CatalogEntry, UserTrack

    from services import recommendation_service
    from services.opinion_sync import sync_track_opinion

    # Verify catalog entry exists and is visible to this user
    cat = await db.execute(
        select(CatalogEntry.id).where(
            CatalogEntry.id == catalog_id, catalog_visible(user_id)
        )
    )
    if not cat.scalar_one_or_none():
        raise LookupError("Catalog entry not found")

    # Update avis on existing UserTrack if present (don't create one)
    result = await db.execute(
        select(UserTrack).where(
            UserTrack.user_id == user_id, UserTrack.catalog_id == catalog_id
        )
    )
    ut = result.scalar_one_or_none()
    if ut:
        ut.avis = avis

    await sync_track_opinion(db, user_id, catalog_id, avis)
    await db.commit()

    # Invalidate the reco cache AFTER the commit: doing it before opens a race
    # where a concurrent GET recomputes and re-caches the pre-commit state for
    # the whole TTL. Track opinions only (they are the reco seeds).
    # Best-effort / fail-open (redis None tolerated).
    await recommendation_service.invalidate_user(redis, user_id)
    # Re-warm asynchronously right away (deduped, fail-open): the api never
    # computes inline, so the cache would otherwise stay cold until the next
    # nightly precompute.
    await recommendation_service.schedule_precompute(redis, user_id)

    return {"catalog_id": catalog_id, "avis": avis}


async def get_crawl_logs(
    db: AsyncSession,
    page: int,
    per_page: int,
    task_type: str | None,
    status: str | None,
) -> dict:
    from models import CrawlLog

    query = select(CrawlLog).order_by(CrawlLog.started_at.desc())
    if task_type:
        query = query.where(CrawlLog.task_type == task_type)
    if status:
        query = query.where(CrawlLog.status == status)

    count_query = select(func.count(CrawlLog.id))
    if task_type:
        count_query = count_query.where(CrawlLog.task_type == task_type)
    if status:
        count_query = count_query.where(CrawlLog.status == status)
    total = (await db.execute(count_query)).scalar() or 0

    offset = (page - 1) * per_page
    logs = (await db.execute(query.offset(offset).limit(per_page))).scalars().all()

    return {
        "items": [
            {
                "id": log.id,
                "task_type": log.task_type,
                "target_id": log.target_id,
                "target_label": log.target_label,
                "source": log.source,
                "status": log.status,
                "started_at": log.started_at.isoformat() if log.started_at else None,
                "finished_at": log.finished_at.isoformat() if log.finished_at else None,
                "duration_ms": log.duration_ms,
                "stats": log.stats,
                "error_message": log.error_message,
                "celery_task_id": log.celery_task_id,
            }
            for log in logs
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


async def get_or_create_catalog(
    db: AsyncSession,
    title: str,
    artist: str | None,
    isrc: str | None = None,
    duration_ms: int | None = None,
    genres: list[str] | None = None,
    release_date=None,
):
    """Find a catalog entry by ISRC or normalized_key, or create it (flushed, not committed)."""
    from models import CatalogEntry
    from utils import make_normalized_key

    # Trim before building the key and storing: .strip() removes ALL leading/trailing
    # whitespace (incl. \t\n\r) so stored title/artist stay clean. The key is
    # unaffected (normalize() already trims), only the stored columns get cleaner.
    title = (title or "").strip()
    artist = artist.strip() if artist else artist

    # 1. Cherche par ISRC si dispo
    if isrc:
        result = await db.execute(select(CatalogEntry).where(CatalogEntry.isrc == isrc))
        entry = result.scalar_one_or_none()
        if entry:
            return entry

    # 2. Cherche par normalized_key
    norm_key = make_normalized_key(title, artist)
    result = await db.execute(
        select(CatalogEntry).where(CatalogEntry.normalized_key == norm_key)
    )
    entry = result.scalar_one_or_none()
    if entry:
        # Met à jour l'ISRC si on l'a maintenant et qu'il manquait
        if isrc and not entry.isrc:
            entry.isrc = isrc
        return entry

    # 3. Crée une nouvelle entrée
    new = CatalogEntry(
        title=title,
        artist=artist,
        normalized_key=norm_key,
        isrc=isrc or None,
        duration_ms=duration_ms,
        genres=genres or [],
        release_date=release_date,
        created_at=datetime.now(timezone.utc),
    )
    db.add(new)
    await db.flush()
    return new


# ── Manual import (POST /catalog/import) ──────────────────────────────────────

# Deezer contributor role → CatalogArtist role (mirrors deezer_enrich._DEEZER_ROLE_MAP)
_DEEZER_ROLE_MAP = {"Main": "primary", "Featured": "featured"}


def _parse_release_date(value):
    """Parse Deezer's 'YYYY-MM-DD' release_date into a date, or None."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


async def _fetch_deezer_track(deezer_id: str) -> dict:
    """Fetch a Deezer track's full detail. Raises LookupError if it doesn't exist.

    Deezer answers an unknown id with HTTP 200 + an {"error": ...} body, so the
    payload must be inspected, not just the status code.
    """
    async with httpx.AsyncClient(timeout=8) as client:
        resp = await client.get(f"{DEEZER_API}/track/{deezer_id}")
        resp.raise_for_status()
        data = resp.json()

    if not isinstance(data, dict) or data.get("error"):
        raise LookupError("Track not found on Deezer")

    artist = data.get("artist") if isinstance(data.get("artist"), dict) else None
    album = data.get("album") if isinstance(data.get("album"), dict) else None
    duration = data.get("duration")
    cover = None
    if album:
        cover = (
            album.get("cover_xl")
            or album.get("cover_big")
            or album.get("cover_medium")
        )
    return {
        "deezer_id": str(data.get("id") or deezer_id),
        "title": data.get("title", ""),
        "artist": artist.get("name") if artist else None,
        "artists": [],
        "isrc": data.get("isrc") or None,
        "duration_ms": (duration or 0) * 1000 or None,
        "cover_url": cover,
        "release_date": _parse_release_date(data.get("release_date")),
        "preview": (data.get("preview") or "").strip() or None,
        "contributors": data.get("contributors") or [],
    }


async def _fetch_tidal_track(tidal_id: str) -> dict:
    """Fetch a TIDAL track's detail off the event loop (tidalapi is blocking)."""
    from workers import source_clients

    return await run_in_threadpool(source_clients.fetch_tidal_track, tidal_id)


async def _resolve_or_create_artist_async(db, name: str, deezer_id: str | None = None):
    """Async twin of deezer_enrich._resolve_or_create_artist.

    Lookup order — deezer_id FIRST (this is what keeps us from violating the
    partial-unique uq_artists_deezer_id), then normalized_name, then alias, then
    create (with deezer_id only when supplied).
    """
    from models import Artist, ArtistAlias
    from utils import normalize

    if deezer_id:
        result = await db.execute(select(Artist).where(Artist.deezer_id == deezer_id))
        artist = result.scalar_one_or_none()
        if artist:
            return artist

    norm = normalize(name)
    result = await db.execute(
        select(Artist).where(Artist.normalized_name == norm)
    )
    artist = result.scalar_one_or_none()

    if not artist:
        result = await db.execute(
            select(ArtistAlias).where(ArtistAlias.normalized_alias == norm)
        )
        alias = result.scalar_one_or_none()
        if alias:
            artist = await db.get(Artist, alias.artist_id)

    if not artist:
        artist = Artist(
            name=name,
            normalized_name=norm,
            created_at=datetime.now(timezone.utc),
        )
        if deezer_id:
            artist.deezer_id = deezer_id
        db.add(artist)
        await db.flush()

    return artist


async def _link_artist_async(
    db, catalog_id: int, artist_id: int, role: str, position: int
):
    """Insert a CatalogArtist link if it doesn't already exist (async)."""
    from models import CatalogArtist

    result = await db.execute(
        select(CatalogArtist).where(
            CatalogArtist.catalog_id == catalog_id,
            CatalogArtist.artist_id == artist_id,
        )
    )
    if not result.scalar_one_or_none():
        db.add(
            CatalogArtist(
                catalog_id=catalog_id,
                artist_id=artist_id,
                role=role,
                position=position,
            )
        )


async def import_external(db: AsyncSession, *, deezer_id=None, tidal_id=None):
    """Import a track from an external source into the shared catalog.

    Dedups by ISRC then normalized_key: an already-present track is returned as-is
    (created=False) without re-enriching or downgrading it. A newly created entry
    is enriched (scope, deezer_id, artwork, preview) and gets its artist links.
    Raises ValueError (bad input) or LookupError (track absent on the source).
    """
    from models import CatalogEntry
    from schemas import CatalogImportOut
    from utils import make_normalized_key

    if bool(deezer_id) == bool(tidal_id):
        raise ValueError("Provide exactly one of deezer_id or tidal_id")

    detail = (
        await _fetch_deezer_track(deezer_id)
        if deezer_id
        else await _fetch_tidal_track(tidal_id)
    )

    title = detail["title"]
    artist = detail.get("artist")
    isrc = detail.get("isrc")

    # Determine existence BEFORE create so `created` is accurate. Mirrors the
    # get_or_create_catalog lookup order (ISRC first, then normalized_key).
    #
    # This dedup lookup is DELIBERATELY not scoped by catalog_visible(): it must
    # see EVERY row — including another user's private one — to fold into it
    # instead of spawning a duplicate (invariant #4, applied in the create
    # direction: never a false-negative that breeds a duplicate). This is the
    # opposite trade-off from search_external's _match_catalog, which DOES apply
    # visibility so a search can't reveal the existence of a foreign private row.
    existing = None
    if isrc:
        result = await db.execute(
            select(CatalogEntry).where(CatalogEntry.isrc == isrc)
        )
        existing = result.scalar_one_or_none()
    if not existing:
        norm_key = make_normalized_key(title, artist)
        result = await db.execute(
            select(CatalogEntry).where(CatalogEntry.normalized_key == norm_key)
        )
        existing = result.scalar_one_or_none()
    if not existing and deezer_id:
        # X1/L2: also dedup by deezer_id so a manual re-import of a track already
        # in the catalog (matched on neither ISRC nor normalized_key) never spawns
        # a second duplicate. Folding a pre-existing normalized_key row is out of
        # scope here (rare, covered by the L4 unique index).
        dz = detail.get("deezer_id") or str(deezer_id)
        result = await db.execute(
            select(CatalogEntry).where(CatalogEntry.deezer_id == dz)
        )
        existing = result.scalar_one_or_none()

    if existing:
        # Never re-enrich or downgrade an entry that already exists.
        return CatalogImportOut(
            catalog_id=existing.id,
            created=False,
            title=existing.title,
            artist=existing.artist,
        )

    entry = await get_or_create_catalog(
        db,
        title,
        artist,
        isrc=isrc,
        duration_ms=detail.get("duration_ms"),
        release_date=detail.get("release_date"),
    )

    entry.scope = "shared"
    entry.owner_id = None
    if deezer_id:
        entry.deezer_id = detail.get("deezer_id") or str(deezer_id)
    if detail.get("preview"):
        entry.has_preview = True

    # Artwork upload is best-effort — a failure must never abort the import.
    cover_url = detail.get("cover_url")
    if cover_url:
        try:
            from services.image_service import BUCKET_CATALOG, ImageService

            await run_in_threadpool(ImageService.ensure_bucket, BUCKET_CATALOG)
            if await run_in_threadpool(
                ImageService.upload_from_url,
                cover_url,
                BUCKET_CATALOG,
                f"{entry.id}.jpg",
            ):
                entry.has_artwork = True
        except Exception:
            logger.warning(
                "catalog artwork upload failed for %s", entry.id, exc_info=True
            )

    # Link artists: Deezer contributors carry roles/positions; TIDAL (and Deezer
    # tracks with no contributor list) fall back to a plain artist-name list.
    contributors = detail.get("contributors") or []
    if contributors:
        seen_ids = set()
        for position, contrib in enumerate(contributors):
            name = contrib.get("name")
            dz_id = str(contrib["id"]) if contrib.get("id") else None
            if not name or (dz_id and dz_id in seen_ids):
                continue
            if dz_id:
                seen_ids.add(dz_id)
            art = await _resolve_or_create_artist_async(db, name, dz_id)
            role = _DEEZER_ROLE_MAP.get(contrib.get("role", ""), "primary")
            await _link_artist_async(db, entry.id, art.id, role, position)
    else:
        # TIDAL fallback: no deezer_id available on this path — resolve by name
        # only. Passing the TIDAL artist id as deezer_id would corrupt the
        # enrichment lookup and could violate uq_artists_deezer_id.
        for position, a in enumerate(detail.get("artists") or []):
            name = a.get("name")
            if not name:
                continue
            art = await _resolve_or_create_artist_async(db, name, None)
            await _link_artist_async(db, entry.id, art.id, "primary", position)

    await db.commit()
    return CatalogImportOut(
        catalog_id=entry.id,
        created=True,
        title=entry.title,
        artist=entry.artist,
    )
