"""Shared import logic for TrackID.net audiostreams into Diggy DB."""

import logging
from datetime import datetime, timezone

from models import Artist, ArtistAlias, DJSet, SetArtist, SetTrack
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from utils import normalize, search_fold
from workers.set_title_meta import canonicalize_channel, extract_event_date

from trackid.client import TrackIDClient
from trackid.coverage import resolve_time_coverage
from trackid.parsing import is_id_track, parse_timespan_to_ms, parse_trackid_date
from trackid.reliability import compute_set_unreliable, is_placeholder_artwork_url

logger = logging.getLogger(__name__)

SET_ARTWORK_BUCKET = "set-artworks"


def _normalize_styles(raw) -> list[str]:
    """Normalize a TrackID ``styles`` value to the list-of-names ``sets.styles``
    (StringArray) expects. The DETAIL payload gives style objects
    (``[{"id": .., "name": "Deep House", ..}]``) whereas the listing form
    (``trackid_index.styles``) is already a list of names — accept both, drop any
    entry without a usable name."""
    names: list[str] = []
    for s in raw or []:
        name = s.get("name") if isinstance(s, dict) else s
        if name:
            names.append(name)
    return names


async def get_or_create_artist(
    db: AsyncSession, name: str, trackid_id: str | None = None
) -> Artist:
    """Find or create an Artist by normalized_name."""
    norm = normalize(name)

    # Check main name
    result = await db.execute(select(Artist).where(Artist.normalized_name == norm))
    artist = result.scalar_one_or_none()
    if artist:
        if trackid_id and not artist.trackid_id:
            artist.trackid_id = trackid_id
        return artist

    # Check aliases
    result = await db.execute(
        select(ArtistAlias).where(ArtistAlias.normalized_alias == norm)
    )
    alias = result.scalar_one_or_none()
    if alias:
        return await db.get(Artist, alias.artist_id)

    # Create new
    artist = Artist(
        name=name,
        normalized_name=norm,
        trackid_id=trackid_id,
        created_at=datetime.now(timezone.utc),
    )
    db.add(artist)
    await db.flush()
    return artist


async def import_audiostream(
    db: AsyncSession,
    client: TrackIDClient,
    audiostream: dict,
    artist_id: int | None = None,
    *,
    prefetched_detail: dict | None = None,
    min_age_hours: int = 168,
) -> tuple[DJSet | None, int]:
    """Import a single TrackID audiostream into the database.

    Returns (dj_set, track_count). Returns (None, 0) if skipped.
    min_age_hours: skip re-crawl if last_crawled_at is younger (default 168 = 7 days).
    """
    ext_id = str(audiostream["id"])
    slug = audiostream.get("slug", "")

    # Check if set already exists
    result = await db.execute(
        select(DJSet).where(DJSet.external_id == ext_id, DJSet.source == "trackid")
    )
    existing = result.scalar_one_or_none()

    # Skip if recently crawled
    if existing and existing.last_crawled_at:
        age_hours = (
            datetime.now(timezone.utc) - existing.last_crawled_at
        ).total_seconds() / 3600
        if age_hours < min_age_hours:
            return existing, 0

    # Fetch detail (use prefetched if provided)
    detail = prefetched_detail or await client.get_set_detail(slug)
    if not detail:
        return None, 0

    # Parse fields
    duration_ms = parse_timespan_to_ms(detail.get("duration"))
    played_date = parse_trackid_date(detail.get("createdOn"))
    detail_slug = detail.get("slug") or slug
    now = datetime.now(timezone.utc)

    if existing:
        dj_set = existing
        dj_set.title = detail.get("title", dj_set.title)
        dj_set.source_url = detail.get("url")
        dj_set.duration_ms = duration_ms
        dj_set.last_crawled_at = now
        dj_set.can_reprocess = detail.get("canReprocess")
        if detail_slug and not dj_set.external_slug:
            dj_set.external_slug = detail_slug
    else:
        dj_set = DJSet(
            external_id=ext_id,
            source="trackid",
            source_url=detail.get("url"),
            external_slug=detail_slug or None,
            title=detail.get("title", "Untitled"),
            duration_ms=duration_ms,
            played_date=played_date.date() if played_date else None,
            can_reprocess=detail.get("canReprocess"),
            created_at=now,
            last_crawled_at=now,
        )
        db.add(dj_set)
        await db.flush()

    # Keep the search-only folded form of the finalized title in sync on every
    # (re-)import — set in both the create and update branches above.
    dj_set.search_text = search_fold(dj_set.title)

    # C13.a: mirror the TrackID set signals from the detail payload on every
    # (re-)import (the detail carries all six: channel, styles[], timeHitRate,
    # trackHitRate, favouriteCount, likeCount). channel/styles feed the UI, the
    # rest are data-only.
    dj_set.channel = detail.get("channel")
    dj_set.styles = _normalize_styles(detail.get("styles"))
    # time_hit_rate is resolved after the tracklist loop below (it falls back on
    # the track timecodes when the payload has no timeHitRate).
    dj_set.track_hit_rate = detail.get("trackHitRate")
    dj_set.favourite_count = detail.get("favouriteCount")
    dj_set.like_count = detail.get("likeCount")

    # C13.e derived set metadata — recomputed on every (re-)import from the (just
    # refreshed) title/channel: the event date parsed out of the title when
    # unambiguous, and the channel canonicalized through the curated gazetteer.
    dj_set.event_date = extract_event_date(dj_set.title)
    dj_set.channel_canonical = canonicalize_channel(dj_set.channel)

    # Fetch artwork from TrackID if available and not yet stored
    artwork_url = detail.get("artworkUrl")
    if artwork_url and not dj_set.has_artwork:
        try:
            from services.image_service import ImageService

            ImageService.ensure_bucket(SET_ARTWORK_BUCKET)
            if ImageService.upload_from_url(artwork_url, SET_ARTWORK_BUCKET, f"{dj_set.id}.jpg"):
                dj_set.has_artwork = True
        except Exception:
            logger.warning(
                "artwork upload failed for set %s", dj_set.id, exc_info=True
            )

    # Link artist if provided
    if artist_id:
        result = await db.execute(
            select(SetArtist).where(
                SetArtist.set_id == dj_set.id, SetArtist.artist_id == artist_id
            )
        )
        if not result.scalar_one_or_none():
            db.add(
                SetArtist(set_id=dj_set.id, artist_id=artist_id, role="dj", position=0)
            )

    # Import tracklist — delete existing and re-insert
    await db.execute(delete(SetTrack).where(SetTrack.set_id == dj_set.id))

    merged = client.merge_tracklist(detail)
    track_count = 0
    id_track_count = 0
    intervals: list[tuple[int | None, int | None]] = []

    for idx, track in enumerate(merged):
        raw_title = track.get("title")
        raw_artist = track.get("artist")
        timecode_ms = parse_timespan_to_ms(track.get("startTime"))
        end_time_ms = parse_timespan_to_ms(track.get("endTime"))
        mtid = track.get("musicTrackId")
        label = track.get("label")

        is_id = is_id_track(raw_title, raw_artist)
        st = SetTrack(
            set_id=dj_set.id,
            position=idx + 1,
            timecode_ms=timecode_ms,
            raw_title=raw_title,
            raw_artist=raw_artist,
            is_id=is_id,
            trackid_music_track_id=mtid,
            label=label,
            end_time_ms=end_time_ms,
        )
        db.add(st)
        track_count += 1
        if is_id:
            id_track_count += 1
        else:
            intervals.append((timecode_ms, end_time_ms))

    # Time coverage = share of the set's DURATION that is identified (see
    # trackid/coverage.py) — the "% identified" every surface displays.
    dj_set.time_hit_rate = resolve_time_coverage(
        detail.get("timeHitRate"), dj_set.duration_ms, intervals
    )

    # C8 reliability: dominant signal is the ID ratio; the secondary signal is a
    # missing source_url combined with the generic TrackID placeholder cover.
    # Recomputed on every (re-)import, so the recrawl path — which comes back
    # through this function — refreshes the flag from freshly-observed signals.
    dj_set.unreliable = compute_set_unreliable(
        track_count,
        id_track_count,
        detail.get("url"),
        is_placeholder_artwork_url(artwork_url),
    )

    await db.flush()

    # Post-import: normalize title then run dedup matching
    try:
        from services.set_dedup_service import (
            apply_match_results,
            match_set,
            normalize_set_title,
        )

        # Normalize THIS set inline (idempotent — only when unset), instead of
        # the old backfill_normalized_titles(db) that full-table-scanned every
        # NULL-title set as ORM entities on EVERY import (AV12 memory fix: that
        # first-of-run scan was a landmine growing with non-TrackID sources).
        # Each source now normalizes its own sets (workers/youtube.upsert_youtube_set);
        # backfill_normalized_titles survives as the OPS catch-up path
        # (scripts/audit_set_dedup.py). Scoring tolerates a NULL candidate title
        # (`row.normalized_title or ""`) so a not-yet-normalized candidate only
        # scores conservatively — never a bad merge (invariant #4).
        if (
            dj_set.normalized_title is None
            and dj_set.title
            and not dj_set.is_virtual
        ):
            _meta = normalize_set_title(dj_set.title)
            dj_set.normalized_title = _meta.text
            if dj_set.part_number is None and _meta.part_number is not None:
                dj_set.part_number = _meta.part_number
            if dj_set.part_total is None and _meta.part_total is not None:
                dj_set.part_total = _meta.part_total
        if dj_set.id is not None and not dj_set.is_virtual:
            pair_results, group_results = await match_set(db, dj_set.id)
            if pair_results or group_results:
                await apply_match_results(db, dj_set.id, pair_results, group_results)
    except Exception:
        # matching failure must never abort import
        logger.warning(
            "post-import dedup failed for set %s", dj_set.id, exc_info=True
        )

    # Twin control against the YouTube sets, which have no tracklist for match_set
    # to compare. Database only, so it holds for the offline clean import too.
    try:
        from services.set_twin_service import reconcile_twins_best_effort

        await reconcile_twins_best_effort(db, dj_set)
    except Exception:
        # a failure must never abort import
        logger.warning(
            "post-import twin reconcile failed for set %s", dj_set.id, exc_info=True
        )

    return dj_set, track_count
