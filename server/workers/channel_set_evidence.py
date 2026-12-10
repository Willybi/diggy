"""Set-derived evidence for artist / organizer ↔ YouTube channel linking (C14.d, L5).

The channels hosting the YouTube videos of an artist's DJ sets are a linking
source: :func:`workers.channel_link_rules.classify_set_evidence` decides on them.
This module only COLLECTS that evidence:

  * :func:`fill_set_channel_ids` back-fills ``sets.channel_external_id`` (the
    « UC… » id of the hosting channel) for existing sets whose ``source_url`` is
    a YouTube video — notably TrackID sets — via ``videos.list`` (1 unit / 50
    videos). New sets get it at creation (L1).
  * :func:`load_artist_set_channels` groups, per artist, the channels hosting
    the videos the artist DJs on.
  * :func:`load_organizer_candidates` lists the channels hosting the videos of
    many distinct cohort artists (organizer / venue / radio channels).

Counting unit = the VIDEO, never the set row: a virtual dedup parent copies its
children's DJ links AND a child's YouTube ``source_url`` (``sync_parent_metadata``)
without owning a video, and one video can back two sets (a TrackID set and its
YouTube twin). So virtual sets are never filled nor counted, and the sets of one
video collapse onto its video id. The DJ links of a video set's virtual parent are
credited to the video (the parent aggregates the links of its children, i.e. of
the same performance) — a YouTube child attached under a TrackID-linked parent
keeps its credit.

Reads run SEQUENTIALLY on one session (never ``asyncio.gather`` on one
``AsyncSession`` — Known Pitfalls > Database). No decision, no proposal, no
Celery task here (L6 wires it).
"""

import logging
import time
from collections import Counter, defaultdict
from urllib.parse import parse_qs, urlsplit

from workers.artist_names import punct_fold_key
from workers.channel_link_rules import ORG_MIN_ARTISTS

logger = logging.getLogger(__name__)

# Ids per IN (...) query on the artist-filtered loader.
_ID_CHUNK = 1000
# videos.list accepts at most 50 ids per call (= 1 quota unit).
_VIDEOS_PER_CALL = 50

_YOUTUBE_HOSTS = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
)
_YOUTUBE_SHORT_HOSTS = frozenset({"youtu.be", "www.youtu.be"})
_YOUTUBE_PATH_PREFIXES = frozenset({"live", "embed"})


def _is_video_id(candidate: str | None) -> bool:
    return bool(candidate) and all(c.isalnum() or c in "_-" for c in candidate)


def video_id_from_url(url: str | None) -> str | None:
    """Video id of a YouTube URL (watch?v=, youtu.be/, /live/, /embed/), else None.

    PURE. The host is checked: an unrelated site with a ``?v=`` parameter never
    reads as a video. Same contract as ``services.set_twin_rules.video_id_from_url``
    (kept local so this worker module does not pull the twin-rules service).
    """
    if not url:
        return None
    url = url.strip()
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    segments = [s for s in parts.path.split("/") if s]

    candidate = None
    if host in _YOUTUBE_SHORT_HOSTS:
        candidate = segments[0] if segments else None
    elif host in _YOUTUBE_HOSTS:
        if segments[:1] == ["watch"]:
            candidate = parse_qs(parts.query).get("v", [None])[0]
        elif len(segments) >= 2 and segments[0] in _YOUTUBE_PATH_PREFIXES:
            candidate = segments[1]
    return candidate if _is_video_id(candidate) else None


def _video_key(set_id, source, external_id, source_url) -> str:
    """Stable identity of the video behind a set row.

    The parsed video id when the URL is a YouTube video; a YouTube set's own
    ``external_id`` (its video id) otherwise; else the set itself (never merged).
    """
    vid = video_id_from_url(source_url)
    if vid:
        return vid
    if source == "youtube" and external_id:
        return external_id
    return f"set:{set_id}"


def _space_free_fold(name: str | None) -> str:
    return punct_fold_key(name or "").replace(" ", "")


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


# ── Fill ──────────────────────────────────────────────────────────────────────


async def _load_fill_worklist(session_factory) -> list[tuple[str, list[int]]]:
    """``[(video_id, [set_id, …])]`` of the sets lacking a channel id, newest first.

    Coarse SQL filter (``ILIKE '%youtu%'``) then Python parsing. Virtual parents
    are skipped: their ``source_url`` is a copy of a child's, not a video of
    their own.
    """
    from models import DJSet
    from sqlalchemy import select

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(DJSet.id, DJSet.source_url)
                .where(
                    DJSet.channel_external_id.is_(None),
                    DJSet.is_virtual.is_(False),
                    DJSet.source_url.ilike("%youtu%"),
                )
                .order_by(DJSet.created_at.desc().nulls_last(), DJSet.id.desc())
            )
        ).all()

    by_video: dict[str, list[int]] = {}
    for set_id, url in rows:
        vid = video_id_from_url(url)
        if vid:
            by_video.setdefault(vid, []).append(set_id)
    # dict preserves first-seen order = newest set first.
    return list(by_video.items())


async def fill_set_channel_ids(
    session_factory, client, api_key, *, max_units, deadline, limiter=None
) -> dict:
    """Back-fill ``sets.channel_external_id`` from ``videos.list`` snippets.

    Batches of 50 distinct video ids, newest sets first, 1 quota unit per batch,
    ONE commit per batch. Stops before a batch once ``max_units`` is spent or the
    monotonic ``deadline`` is passed. :class:`~workers.youtube.YouTubeQuotaError`
    → clean stop (``quota_stopped``). Any other failure skips the batch (stat
    ``errors``) and nothing is written for it. A video absent from the response
    (deleted / private) stays NULL (stat ``missing``) — retried on a later run, by
    choice (no marker). Only rows still NULL are written (a concurrent writer
    wins). ``limiter`` (optional) is a ``RateLimiter`` whose
    ``acquire('youtube')`` is an async CM.

    Returns ``{units, filled, missing, quota_stopped, errors, deadline_hit}``
    (``filled`` counts set rows written).
    """
    from models import DJSet
    from sqlalchemy import update
    from workers import youtube

    stats = {
        "units": 0,
        "filled": 0,
        "missing": 0,
        "quota_stopped": False,
        "errors": 0,
        "deadline_hit": False,
    }
    if not api_key:
        logger.warning("fill_set_channel_ids: no YouTube Data API key — skipping")
        return stats

    worklist = await _load_fill_worklist(session_factory)

    for batch in _chunks(worklist, _VIDEOS_PER_CALL):
        if stats["units"] >= max_units:
            break
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            break
        video_ids = [vid for vid, _ in batch]
        try:
            stats["units"] += 1
            if limiter is not None:
                async with limiter.acquire("youtube"):
                    snippets = await youtube.fetch_video_snippets(
                        client, video_ids, api_key
                    )
            else:
                snippets = await youtube.fetch_video_snippets(
                    client, video_ids, api_key
                )
        except youtube.YouTubeQuotaError as exc:
            stats["quota_stopped"] = True
            logger.warning(
                "fill_set_channel_ids: YouTube key refused on videos.list (%s %s), "
                "stopping",
                exc.status_code,
                exc.reason,
            )
            break
        except Exception as exc:
            # Type only: a traceback of a client call would expose the key.
            stats["errors"] += len(batch)
            logger.warning(
                "fill_set_channel_ids: videos.list failed (%s), skipping a batch "
                "of %d videos",
                type(exc).__name__,
                len(batch),
            )
            continue

        async with session_factory() as db:
            for vid, set_ids in batch:
                channel_id = (snippets.get(vid) or {}).get("channel_id")
                if not channel_id:
                    stats["missing"] += 1
                    continue
                res = await db.execute(
                    update(DJSet)
                    .where(
                        DJSet.id.in_(set_ids),
                        DJSet.channel_external_id.is_(None),
                    )
                    .values(channel_external_id=channel_id)
                    .execution_options(synchronize_session=False)
                )
                stats["filled"] += res.rowcount or 0
            await db.commit()

    return stats


# ── Artist loader ─────────────────────────────────────────────────────────────


def _video_set_columns(DJSet):
    return (
        DJSet.id,
        DJSet.channel_external_id,
        DJSet.channel,
        DJSet.source,
        DJSet.external_id,
        DJSet.source_url,
    )


def _video_set_filter(DJSet, set_reliable_pred):
    return (
        DJSet.channel_external_id.isnot(None),
        DJSet.is_virtual.is_(False),
        set_reliable_pred,
    )


def _group_channels(entries) -> list[dict]:
    """``entries`` = iterable of ``(video_key, external_id, channel_name)`` (deduped
    upstream per video) → ``[{"external_id", "channel_name", "n_videos"}]``,
    most videos first."""
    videos: dict[str, set] = defaultdict(set)
    names: dict[str, Counter] = defaultdict(Counter)
    for key, ext, name in entries:
        if key in videos[ext]:
            continue
        videos[ext].add(key)
        if name:
            names[ext][name] += 1
    out = []
    for ext, keys in videos.items():
        top = names[ext].most_common(1)
        out.append(
            {
                "external_id": ext,
                "channel_name": top[0][0] if top else None,
                "n_videos": len(keys),
            }
        )
    out.sort(key=lambda g: (-g["n_videos"], g["external_id"]))
    return out


async def load_artist_set_channels(db, artist_ids) -> dict[int, list[dict]]:
    """``{artist_id: [{"external_id", "channel_name", "n_videos"}]}``.

    The channels hosting the videos an artist is credited DJ on (``set_artists``
    role 'dj'): the link sits on the video set itself, or on its virtual parent.
    Only reliable, non-virtual sets carrying a ``channel_external_id``. Counts
    DISTINCT videos (twins collapse, a parent never adds a video); ``channel_name``
    = the most frequent ``sets.channel`` among them. Artists without any video are
    absent. Queries per chunks of ≤1000 ids, sequential on ``db``.
    """
    from models import DJSet, SetArtist
    from sqlalchemy import select
    from sqlalchemy.orm import aliased
    from trackid.reliability import set_reliable

    ids = list(dict.fromkeys(a for a in (artist_ids or []) if a is not None))
    if not ids:
        return {}

    parent = aliased(DJSet)
    per_artist: dict[int, list] = defaultdict(list)
    for chunk in _chunks(ids, _ID_CHUNK):
        direct = await db.execute(
            select(SetArtist.artist_id, *_video_set_columns(DJSet))
            .join(DJSet, DJSet.id == SetArtist.set_id)
            .where(
                SetArtist.artist_id.in_(chunk),
                SetArtist.role == "dj",
                *_video_set_filter(DJSet, set_reliable()),
            )
        )
        via_parent = await db.execute(
            select(SetArtist.artist_id, *_video_set_columns(DJSet))
            .join(parent, parent.id == SetArtist.set_id)
            .join(DJSet, DJSet.parent_set_id == parent.id)
            .where(
                SetArtist.artist_id.in_(chunk),
                SetArtist.role == "dj",
                parent.is_virtual.is_(True),
                *_video_set_filter(DJSet, set_reliable()),
            )
        )
        for rows in (direct, via_parent):
            for artist_id, set_id, ext, name, source, external_id, url in rows:
                per_artist[artist_id].append(
                    (_video_key(set_id, source, external_id, url), ext, name)
                )

    return {aid: _group_channels(entries) for aid, entries in per_artist.items()}


# ── Organizer loader ──────────────────────────────────────────────────────────


async def load_organizer_candidates(db, *, min_artists=ORG_MIN_ARTISTS) -> list[dict]:
    """Channels hosting videos of at least ``min_artists`` distinct cohort artists.

    Returns ``[{"external_id", "name", "n_artists", "n_videos", "dominant_share"}]``
    sorted by ``n_artists`` then ``n_videos`` (desc). ``n_artists`` counts the
    DISTINCT non-excluded ``artist_cohort`` members credited DJ on the channel's
    videos (link on the video set or on its virtual parent); ``name`` is the most
    frequent ``sets.channel`` of its videos and ``dominant_share`` the share of
    videos carrying it. Excluded: ids already in ``channels`` (any state, excluded
    included), ids already proposed in ``channel_link_proposals`` (any state), and
    ids one of whose names folds equal to a cohort artist's name — that is the
    artist's own channel, not an organizer's (« Wayne Stevens »). Only reliable,
    non-virtual sets. Sequential reads on ``db``.
    """
    from models import (
        Artist,
        ArtistCohort,
        Channel,
        ChannelLinkProposal,
        DJSet,
        SetArtist,
    )
    from sqlalchemy import select
    from trackid.reliability import set_reliable

    # 1. Video sets carrying a channel id.
    set_rows = (
        await db.execute(
            select(DJSet.parent_set_id, *_video_set_columns(DJSet)).where(
                *_video_set_filter(DJSet, set_reliable())
            )
        )
    ).all()
    if not set_rows:
        return []

    # 2. Cohort DJ links on video sets AND on virtual parents (a parent carries the
    #    links of its children); the per-set mapping is resolved in Python.
    link_rows = (
        await db.execute(
            select(SetArtist.set_id, SetArtist.artist_id)
            .join(
                ArtistCohort,
                ArtistCohort.artist_id == SetArtist.artist_id,
            )
            .join(DJSet, DJSet.id == SetArtist.set_id)
            .where(
                SetArtist.role == "dj",
                ArtistCohort.excluded.isnot(True),
                (
                    DJSet.channel_external_id.isnot(None)
                    & DJSet.is_virtual.is_(False)
                )
                | DJSet.is_virtual.is_(True),
            )
        )
    ).all()
    artists_by_set: dict[int, set] = defaultdict(set)
    for set_id, artist_id in link_rows:
        artists_by_set[set_id].add(artist_id)

    # 3. Known / proposed channel ids, and cohort artist names (folded).
    known = {
        ext
        for (ext,) in await db.execute(
            select(Channel.external_id).where(Channel.external_id.isnot(None))
        )
    }
    known |= {
        ext
        for (ext,) in await db.execute(
            select(ChannelLinkProposal.proposed_external_id)
        )
    }
    cohort_names = {
        key
        for (name,) in await db.execute(
            select(Artist.name)
            .join(ArtistCohort, ArtistCohort.artist_id == Artist.id)
            .where(ArtistCohort.excluded.isnot(True))
        )
        if (key := _space_free_fold(name))
    }

    # 4. Aggregate per channel id: distinct videos, the name of each video, the
    #    distinct cohort artists.
    videos: dict[str, dict[str, str | None]] = defaultdict(dict)
    artists: dict[str, set] = defaultdict(set)
    for parent_id, set_id, ext, name, source, external_id, url in set_rows:
        if ext in known:
            continue
        key = _video_key(set_id, source, external_id, url)
        if videos[ext].get(key) is None:
            videos[ext][key] = name
        artists[ext] |= artists_by_set.get(set_id, set())
        if parent_id is not None:
            artists[ext] |= artists_by_set.get(parent_id, set())

    out = []
    for ext, by_video in videos.items():
        n_artists = len(artists[ext])
        if n_artists < min_artists:
            continue
        names = Counter(n for n in by_video.values() if n)
        if any(_space_free_fold(n) in cohort_names for n in names):
            continue
        top = names.most_common(1)
        n_videos = len(by_video)
        out.append(
            {
                "external_id": ext,
                "name": top[0][0] if top else None,
                "n_artists": n_artists,
                "n_videos": n_videos,
                "dominant_share": (top[0][1] / n_videos) if top else 0.0,
            }
        )
    out.sort(key=lambda c: (-c["n_artists"], -c["n_videos"], c["external_id"]))
    return out
