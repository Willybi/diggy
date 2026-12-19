"""Write side of the community-tracklist linking (C14.c, lot L5a).

The nightly L4 task (``workers.tasks.yt_tracklists.fetch_youtube_tracklists``)
stores the lines of a YouTube set's tracklist as TEXT ONLY (``set_tracks``
with ``catalog_id`` NULL, ``sets.tracklist_source='community'``). The L2 matcher
(:func:`workers.yt_tracklist_match.match_line`) decides which platform track a
line is. This module turns that decision into catalog rows and links:

- :func:`line_from_set_track` — rebuild the parsed line from its stored columns
  (inverse of ``line_to_columns``);
- :func:`catalog_entry_from_deezer` — get-or-create the catalog row of a Deezer
  ``/track/{id}`` payload, through ``tasks.artists._crawl_track`` AS IS (artists,
  album, cover, ISRC entry block);
- :func:`catalog_entry_from_beatport` — get-or-create the catalog row of a
  normalized Beatport track (ISRC, else ``normalized_key`` — NEVER the
  ``beatport_id`` alone, cf. X1/X3), then ``enrich_from_beatport`` AS IS;
- :func:`apply_line_link` / :func:`refresh_set_completion` — the link itself.

Shared by the nightly task ``match_community_tracklists`` and the OPS script of
the next lot: one write path, so the catch-up and the fil-de-l'eau cannot drift.

Sync, on a caller-provided SQLAlchemy ``Session``; NOTHING here commits.
"""

from datetime import datetime, timezone

from workers.yt_tracklist import KIND_CLEAN, KIND_ID, KIND_UNSPLIT, TracklistLine

__all__ = [
    "apply_line_link",
    "catalog_entry_from_beatport",
    "catalog_entry_from_deezer",
    "line_from_set_track",
    "refresh_set_completion",
]


def line_from_set_track(st) -> TracklistLine:
    """Rebuild the :class:`TracklistLine` of a stored community ``set_track``.

    Inverse of ``tasks.yt_tracklists.line_to_columns``: ``is_id`` → ``id``;
    ``raw_artist`` NULL → ``unsplit`` (the whole line is in ``raw_title``);
    otherwise ``clean`` with ``left=raw_artist`` / ``right=raw_title`` (the order
    WRITTEN — the matcher tries both orientations).
    """
    if st.is_id:
        kind = KIND_ID
        left, right = st.raw_artist, st.raw_title
        raw = " - ".join(p for p in (left, right) if p) or ""
    elif st.raw_artist is None:
        kind = KIND_UNSPLIT
        left, right = None, None
        raw = st.raw_title or ""
    else:
        kind = KIND_CLEAN
        left, right = st.raw_artist, st.raw_title
        raw = f"{left} - {right or ''}".strip()
    return TracklistLine(
        position=st.position or 0,
        timecode_ms=st.timecode_ms,
        left=left,
        right=right,
        raw=raw,
        kind=kind,
    )


def catalog_entry_from_deezer(session, track_hit):
    """Catalog row of a Deezer ``/track/{id}`` payload. Returns ``(entry, created)``.

    Reuses ``_crawl_track`` unchanged: lookup by ISRC then ``normalized_key``,
    creation as a ``shared`` row, Deezer enrichment, artist + album links.
    ``CrawlIsrcBlocked`` (net-new row with a blocked distributor ISRC) and
    ``CrawlKeyConflict`` (the key belongs to another recording) are NOT caught:
    the caller treats the line as attempted-but-unlinked.
    """
    from workers.tasks.artists import _crawl_track

    return _crawl_track(session, track_hit)


def catalog_entry_from_beatport(session, bp_track):
    """Catalog row of a normalized Beatport track. Returns ``(entry, created)``.

    ``bp_track`` is the dict shape of ``beatport.client._normalize_api_track``.
    Identity comes from ``bulk_get_or_create_catalog`` (ISRC, else
    ``normalized_key``) — never from the ``beatport_id`` alone. The payload is
    then applied by ``enrich_from_beatport``; when that folds the row into a
    pre-existing holder of the same ``beatport_id`` (same recording,
    ``CatalogEntryMerged``), the SURVIVING row is returned. A row without any
    ``catalog_artists`` link gets one per payload artist (role ``primary``,
    position in payload order).
    """
    from beatport.enrich import enrich_from_beatport
    from models import CatalogArtist, CatalogEntry
    from sqlalchemy import func, or_, select
    from utils import make_normalized_key
    from workers.beatport_curation import compose_track_artist, compose_track_title
    from workers.catalog_merge import CatalogEntryMerged
    from workers.db import bulk_get_or_create_catalog
    from workers.tasks.artists import _get_or_create_artist_sync

    title = compose_track_title(bp_track)
    artist = compose_track_artist(bp_track)
    if not title:
        return None, False
    isrc = (bp_track.get("isrc") or "").strip() or None
    length = bp_track.get("length_ms")
    try:
        duration_ms = int(length) if length else None
    except (TypeError, ValueError):
        duration_ms = None

    norm_key = make_normalized_key(title, artist)
    identity = [CatalogEntry.normalized_key == norm_key]
    if isrc:
        identity.append(CatalogEntry.isrc == isrc)
    existed = (
        session.execute(select(CatalogEntry.id).where(or_(*identity))).first()
        is not None
    )

    catalog_map = bulk_get_or_create_catalog(
        session,
        [
            {
                "title": title,
                "artist": artist,
                "isrc": isrc,
                "duration_ms": duration_ms,
            }
        ],
    )
    entry = catalog_map.get(norm_key)
    if entry is None:
        return None, False
    created = not existed

    try:
        enrich_from_beatport(entry, bp_track, session=session)
    except CatalogEntryMerged as merged:
        # The row duplicated a pre-existing holder of the same beatport_id (same
        # recording, X1/L2): it was folded into it — adopt the survivor.
        entry = session.get(CatalogEntry, merged.surviving_id)
        created = False
        if entry is None:
            return None, False

    has_links = session.execute(
        select(func.count())
        .select_from(CatalogArtist)
        .where(CatalogArtist.catalog_id == entry.id)
    ).scalar_one()
    if not has_links:
        seen = set()
        position = 0
        for a in bp_track.get("artists") or []:
            name = (a.get("name") or "").strip() if isinstance(a, dict) else ""
            if not name:
                continue
            artist_row = _get_or_create_artist_sync(session, name)
            if artist_row is None or artist_row.id in seen:
                continue
            seen.add(artist_row.id)
            session.add(
                CatalogArtist(
                    catalog_id=entry.id,
                    artist_id=artist_row.id,
                    role="primary",
                    position=position,
                )
            )
            position += 1
        if seen:
            session.flush()
    return entry, created


def apply_line_link(session, set_track, entry, now=None):
    """Link ``set_track`` to ``entry`` and flag the row as flux-priority.

    The priority is MAX-merged (``tasks.sets._merge_priority``) with
    ``FLUX_PRIORITY``: a freshly linked set track is enriched first, like the
    tracks of a live TrackID set.
    """
    from workers.tasks.sets import FLUX_PRIORITY, _merge_priority

    set_track.catalog_id = entry.id
    set_track.match_attempted_at = now or datetime.now(timezone.utc)
    entry.enrich_priority = _merge_priority(entry.enrich_priority, FLUX_PRIORITY)


def refresh_set_completion(session, set_id):
    """Recompute ``sets.completion_pct`` of a community set. Returns the value.

    Share of the set's lines that are linked (``catalog_id`` set, not an ID
    line) over ALL its lines; 0 line → 0.0.
    """
    from models import DJSet, SetTrack
    from sqlalchemy import and_, case, func, select

    session.flush()
    total, linked = session.execute(
        select(
            func.count(SetTrack.id),
            func.sum(
                case(
                    (
                        and_(
                            SetTrack.catalog_id.isnot(None),
                            SetTrack.is_id.isnot(True),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
        ).where(SetTrack.set_id == set_id)
    ).one()
    pct = (linked or 0) / total if total else 0.0
    dj_set = session.get(DJSet, set_id)
    if dj_set is not None:
        dj_set.completion_pct = pct
    return pct
