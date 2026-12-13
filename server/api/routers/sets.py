import re
from datetime import datetime, timezone

from celery_client import celery
from database import get_db
from dependencies import get_current_user, get_current_user_optional, get_redis
from dependencies import uid as _uid
from fastapi import APIRouter, Depends, HTTPException, Query
from models import (
    Artist,
    CatalogArtist,
    CatalogEntry,
    DJSet,
    SetArtist,
    SetTrack,
    User,
    UserOpinion,
    UserTrack,
)
from schemas import (
    ArtistRef,
    DJSetDetailOut,
    SetArtistDetailOut,
    SetImportIn,
    SetImportResponse,
    SetListResponse,
    SetTrackDetailOut,
    SimilarSetOut,
    TrackIDSearchResult,
)
from services import genre_canonical_service, set_service
from services.catalog_service import catalog_visible
from services.genre_service import aggregate_top_genres, ensure_pillar_cache
from services.opinion_sync import sync_set_opinion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

router = APIRouter(prefix="/sets", tags=["sets"])


# ---------- Search TrackID ----------


@router.get("/search", response_model=list[TrackIDSearchResult])
async def search_trackid_sets(
    q: str,
    page: int = 0,
    db: AsyncSession = Depends(get_db),
):
    """Search sets on TrackID.net and indicate which are already imported."""
    from trackid.client import TrackIDClient

    async with TrackIDClient() as client:
        audiostreams, _ = await client.search_sets(keywords=q, current_page=page)

    # Check which are already imported
    ext_ids = [str(a["id"]) for a in audiostreams]
    imported = set()
    if ext_ids:
        result = await db.execute(
            select(DJSet.external_id).where(
                DJSet.external_id.in_(ext_ids), DJSet.source == "trackid"
            )
        )
        imported = {r[0] for r in result.all()}

    return [
        TrackIDSearchResult(
            trackid_id=a["id"],
            slug=a.get("slug", ""),
            title=a.get("title", ""),
            channel=a.get("channel"),
            artwork_url=a.get("artworkUrl"),
            track_count=a.get("trackCount", 0),
            duration=a.get("duration"),
            created_on=a.get("createdOn"),
            already_imported=str(a["id"]) in imported,
        )
        for a in audiostreams
    ]


# ---------- List ----------


def _parse_id_csv(raw: str | None) -> list[int] | None:
    """Parse a CSV of ints defensively. Non-int tokens are dropped; an empty or
    all-junk CSV yields ``None`` (param ignored, no ``IN ()`` degenerate filter)."""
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


def _parse_str_csv(raw: str | None) -> list[str] | None:
    """Parse a CSV of strings defensively. Blank tokens are dropped; an empty or
    all-blank CSV yields ``None`` (param ignored). Used for the ``genres`` filter,
    sent CSV-joined because the app's axios default can't emit repeated params."""
    if not raw:
        return None
    out = [tok.strip() for tok in raw.split(",") if tok.strip()]
    return out or None


@router.get("/", response_model=SetListResponse)
async def list_sets(
    q: str | None = None,
    sort: str = Query("-date"),
    ids: str | None = None,
    exclude_ids: str | None = None,
    genres: str | None = None,
    artist_id: str | None = None,
    channel: str | None = None,
    duration_min: int | None = Query(None, ge=0),
    duration_max: int | None = Query(None, ge=0),
    year_min: int | None = Query(None, ge=1900, le=2100),
    year_max: int | None = Query(None, ge=1900, le=2100),
    tracks_min: int | None = Query(None, ge=0),
    tracks_max: int | None = Query(None, ge=0),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    family: str | None = Query(None, max_length=200),
    include_other: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user_optional),
):
    """C16: ``family`` (CSV of family keys, unknown → 400) filters on the set's
    dominant family; ``include_other`` (default false) hides « mostly Autre »
    sets — a ``family`` containing ``other`` is worth ``include_other=true``."""
    try:
        families = genre_canonical_service.parse_family_csv(family)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return await set_service.list_sets(
        db,
        _uid(user),
        q=q,
        sort=sort,
        ids=_parse_id_csv(ids),
        exclude_ids=_parse_id_csv(exclude_ids),
        genres=_parse_str_csv(genres),
        artist_ids=_parse_id_csv(artist_id),
        channel=(channel.strip() or None) if channel else None,
        duration_min=duration_min,
        duration_max=duration_max,
        year_min=year_min,
        year_max=year_max,
        tracks_min=tracks_min,
        tracks_max=tracks_max,
        limit=limit,
        offset=offset,
        families=families,
        include_other=include_other,
    )


# ---------- Import ----------


@router.post("/import", response_model=SetImportResponse)
async def import_set_url(
    body: SetImportIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Import a set from a TrackID URL or slug, and auto-follow it."""
    slug = None
    if body.slug:
        slug = body.slug.strip().rstrip("/")
    elif body.url:
        match = re.search(r"trackid\.net/audiostream/(.+?)(?:\?|$)", body.url.strip())
        if match:
            slug = match.group(1).rstrip("/")
    if not slug:
        raise HTTPException(status_code=422, detail="URL TrackID ou slug requis")

    from trackid.client import TrackIDClient
    from trackid.importer import import_audiostream

    async with TrackIDClient() as client:
        detail = await client.get_set_detail(slug)
        if not detail:
            raise HTTPException(status_code=404, detail="Set introuvable sur TrackID")

        ext_id = str(detail.get("id") or slug.split("/")[-1])

        # Check if already imported
        existing = await db.execute(
            select(DJSet).where(DJSet.external_id == ext_id, DJSet.source == "trackid")
        )
        dj_set = existing.scalar_one_or_none()

        if not dj_set:
            audiostream = {"id": ext_id, "slug": slug}
            dj_set, _ = await import_audiostream(
                db, client, audiostream, prefetched_detail=detail
            )

        if not dj_set:
            raise HTTPException(status_code=500, detail="Import échoué")

        # Auto-like (which also auto-follows via sync_set_opinion)
        eo = await db.execute(
            select(UserOpinion).where(
                UserOpinion.user_id == user.id,
                UserOpinion.entity_type == "set",
                UserOpinion.entity_key == str(dj_set.id),
            )
        )
        if not eo.scalar_one_or_none():
            db.add(
                UserOpinion(
                    user_id=user.id,
                    entity_type="set",
                    entity_key=str(dj_set.id),
                    opinion="liked",
                    created_at=datetime.now(timezone.utc),
                )
            )
            await sync_set_opinion(db, user.id, dj_set.id, "liked")

        await db.commit()
        await db.refresh(dj_set)

        # Fire track resolution in background
        celery.send_task("workers.tasks.resolve_set_tracks")

        return {"id": dj_set.id, "title": dj_set.title}


# ---------- Detail ----------


@router.get("/{set_id}", response_model=DJSetDetailOut)
async def get_set_detail(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user_optional),
):
    uid = _uid(user)

    # Warm the pillar cache up front (mirrors watchlist detail): its loader rolls
    # the session back on failure, so it must run BEFORE we hold any ORM row we
    # still need — never between the DJSet fetch and the final serialization.
    await ensure_pillar_cache(db)

    # 1. DJSet
    result = await db.execute(
        select(DJSet)
        .options(
            selectinload(DJSet.artist_links).selectinload(SetArtist.artist),
            selectinload(DJSet.tracks).selectinload(SetTrack.catalog),
        )
        .where(DJSet.id == set_id)
    )
    dj_set = result.scalar_one_or_none()
    if not dj_set:
        raise HTTPException(status_code=404, detail="Set not found")

    # 2. Artists
    artists = [
        SetArtistDetailOut(
            artist_id=sa.artist_id,
            artist_name=sa.artist.name if sa.artist else "",
            has_artwork=sa.artist.has_artwork if sa.artist else False,
            role=sa.role,
            position=sa.position,
        )
        for sa in sorted(dj_set.artist_links, key=lambda x: x.position or 99)
    ]

    # 3. Collect catalog_ids to batch-check lib status + artists.
    # in_lib is scoped to the current user; guests (uid None) never own tracks.
    catalog_ids = [t.catalog_id for t in dj_set.tracks if t.catalog_id]
    lib_set = set()
    if uid is not None and catalog_ids:
        lib_result = await db.execute(
            select(UserTrack.catalog_id).where(
                UserTrack.user_id == uid,
                UserTrack.catalog_id.in_(catalog_ids),
            )
        )
        lib_set = {r[0] for r in lib_result.all()}

    # Batch-fetch linked artists for tracklist
    from collections import defaultdict

    track_artists_map: dict[int, list[ArtistRef]] = defaultdict(list)
    if catalog_ids:
        ca_result = await db.execute(
            select(
                CatalogArtist.catalog_id,
                Artist.id,
                Artist.name,
                CatalogArtist.role,
                Artist.has_artwork,
            )
            .join(Artist, Artist.id == CatalogArtist.artist_id)
            .where(CatalogArtist.catalog_id.in_(catalog_ids))
            .order_by(CatalogArtist.catalog_id, CatalogArtist.position)
        )
        for ca_cid, a_id, a_name, a_role, a_art in ca_result.all():
            track_artists_map[ca_cid].append(
                ArtistRef(id=a_id, name=a_name, role=a_role, has_artwork=a_art)
            )

    # 4. Tracklist
    tracklist = []
    total = 0
    identified = 0
    for t in dj_set.tracks:
        total += 1
        cat = t.catalog
        is_identified = cat is not None and not t.is_id
        if is_identified:
            identified += 1

        tracklist.append(
            SetTrackDetailOut(
                id=t.id,
                set_id=t.set_id,
                catalog_id=t.catalog_id,
                position=t.position,
                timecode_ms=t.timecode_ms,
                raw_title=t.raw_title,
                raw_artist=t.raw_artist,
                is_id=t.is_id,
                catalog_title=cat.title if cat else None,
                catalog_artist=cat.artist if cat else None,
                catalog_artists=track_artists_map.get(t.catalog_id, [])
                if t.catalog_id
                else [],
                bpm=cat.bpm if cat else None,
                key=cat.key if cat else None,
                # Catalog bpm (no rb coalesce); provenance carries through so the
                # front flags "estimé" on an 'analysis' value.
                bpm_source=cat.bpm_source if cat else None,
                duration_ms=cat.duration_ms if cat else None,
                has_artwork=cat.has_artwork if cat else False,
                in_lib=t.catalog_id in lib_set if t.catalog_id else False,
                has_preview=cat.has_preview if cat else False,
                beatport_id=cat.beatport_id if cat else None,
            )
        )

    # 5. top_genres: genres deduced from the identified tracks (catalog_id set,
    # not an "ID" placeholder) RESTRICTED to the viewer's visible perimeter (C3).
    # A foreign private track therefore never leaks its genres into the aggregate,
    # even though the tracklist itself stays unfiltered (accepted C3 residual).
    identified_ids = {t.catalog_id for t in dj_set.tracks if t.catalog_id and not t.is_id}
    genres_by_id: dict[int, list[str]] = {}
    if identified_ids:
        gres = await db.execute(
            select(CatalogEntry.id, CatalogEntry.genres).where(
                CatalogEntry.id.in_(identified_ids), catalog_visible(uid)
            )
        )
        genres_by_id = {cid: (g or []) for cid, g in gres.all()}
    top_genres = aggregate_top_genres(
        genres_by_id[t.catalog_id]
        for t in dj_set.tracks
        if t.catalog_id and not t.is_id and t.catalog_id in genres_by_id
    )

    return DJSetDetailOut(
        id=dj_set.id,
        external_id=dj_set.external_id,
        source=dj_set.source,
        source_url=dj_set.source_url,
        source_urls=await set_service.list_source_urls(db, dj_set.id),
        title=dj_set.title,
        played_date=dj_set.played_date,
        duration_ms=dj_set.duration_ms,
        has_artwork=dj_set.has_artwork,
        created_at=dj_set.created_at,
        last_crawled_at=dj_set.last_crawled_at,
        total_tracks=total,
        identified_tracks=identified,
        coverage=dj_set.time_hit_rate,
        artists=artists,
        tracklist=tracklist,
        top_genres=top_genres,
        channel=dj_set.channel,
        styles=dj_set.styles or [],
        channel_canonical=dj_set.channel_canonical,
        event_date=dj_set.event_date,
        tracklist_source=dj_set.tracklist_source,
        genre_family=dj_set.genre_family,
    )


# ---------- Similar sets ----------


@router.get("/{set_id}/similar", response_model=list[SimilarSetOut])
async def get_similar_sets(
    set_id: int,
    limit: int = Query(8, ge=1, le=24),
    db: AsyncSession = Depends(get_db),
    redis=Depends(get_redis),
    user: User | None = Depends(get_current_user_optional),
):
    """Sets closest to this one — the C2 track engine aggregated at set level.

    Guest-accessible exactly like ``GET /sets/{id}``: the ``/api/sets`` public
    GET prefix in the JWT middleware allowlist already covers this sub-path, so no
    allowlist change is needed. Returns ``[]`` when nothing is close enough. The
    result is cached per (set_id, viewer) — see ``similarity_service.similar_sets``.
    """
    from services.similarity_service import similar_sets

    try:
        return await similar_sets(db, set_id, _uid(user), limit=limit, redis=redis)
    except LookupError:
        raise HTTPException(status_code=404, detail="Set not found")
