"""Celery task: nightly read of YouTube set tracklists (C14.c, lot L4).

YouTube sets are imported metadata-only (``sets.source='youtube'``, ``external_id``
= video id, no tracklist). Many carry one in plain text, in the video DESCRIPTION
or in a viewer COMMENT. This task reads both through the Data API
(``workers.youtube.fetch_video_snippets`` / ``fetch_comment_threads``), picks the
best list with the pure parser ``workers.yt_tracklist`` and stores its lines as
TEXT ONLY (``catalog_id`` NULL): linking them to the catalog is the next lot's job.

Reading schedule: a comment tracklist often shows up days after the upload, so a
set is read at its anchor (upload date ``played_date``, else the import date) +0,
+2, +7 and +90 days, then never again (:func:`is_tracklist_due`). An old video
never read is read once.

Skeleton mirrors ``tasks/youtube.py``: a Redis single-instance lock in the wrapper
(SET NX EX + conditional release), a ``CrawlLogger`` on a sync ``Session``, an
async driver (``asyncio.run`` + ``create_async_engine``), per-batch commits, an
AV9 internal monotonic deadline (module ``time`` so tests can fake it) and
deliberately NO ``autoretry_for=(Exception,)``.

Invariants honoured:

- The quota (10 000 units/day) is SHARED with ``crawl_youtube_channels``,
  ``backfill_youtube_channel`` and ``autolink_official_channels``: a run is
  capped (``YT_TRACKLIST_MAX_VIDEOS_PER_RUN``) and a ``YouTubeQuotaError`` stops
  it at once, stamping nothing on the videos not yet processed.
- An HTTP outage is not a check: a failed ``videos.list`` batch or a network
  error on a video leaves ``tracklist_checked_at`` untouched (retried next run).
- TrackID wins: a YouTube set attached under a virtual parent that has a TrackID
  child is not eligible (no quota spent), and a set already holding non-community
  ``set_tracks`` is never rewritten.
- A stored community list is only replaced by a strictly better one
  (``yt_tracklist.is_better``) — no churn on re-reads.
- The key is in every request URL: no URL, no query parameter and no traceback
  of a client call is ever logged (warnings carry the exception type only).
"""

import asyncio
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

from workers.celery_app import celery_app
from workers.sentry_cron import cron_monitored

logger = logging.getLogger(__name__)

# Soft/hard limits + lock TTL, shared by the decorator AND the internal deadline
# guard (AV9 — never read task.soft_time_limit at runtime). ~2 000 videos at the
# 'youtube' bucket's ~1 req/s take ~35 min; the TTL is STRICTLY above the hard
# time_limit so a live run's lock never expires under it.
YT_TRACKLIST_SOFT_TIME_LIMIT = 3000
YT_TRACKLIST_TIME_LIMIT = 3300
YT_TRACKLIST_LOCK_TTL = 3600

# AV9 margin (seconds) subtracted from the soft limit; checked before each batch.
# A batch of 50 videos takes ~50 s at 1 req/s, so 120 s covers the worst batch.
YT_TRACKLIST_DEADLINE_MARGIN = int(
    os.environ.get("YT_TRACKLIST_DEADLINE_MARGIN", "120")
)

# Default per-run video cap (≈ 1 quota unit per video + 1 per 50 for the
# snippets). Read from the env at RUNTIME (see _max_videos_per_run).
DEFAULT_MAX_VIDEOS_PER_RUN = 2000

# Videos per Data-API ``videos.list`` call and per DB transaction.
YT_TRACKLIST_BATCH = 50

# Days after the anchor at which a set is (re-)read. Nothing after the last one.
READ_OFFSETS_DAYS = (0, 2, 7, 90)

# Same 6 h tolerance as tasks/radar.py + tasks/sets.py: the beat fires every 24 h
# sharp but the stamp is written DURING the previous run (CLAUDE.md pitfall).
CADENCE_SLACK_DAYS = 0.25

# SQL prefilter: an already-read set whose anchor is older than this cannot be
# due any more, except a +90 read starved for over 90 days (dropped, accepted).
# The fine decision is :func:`is_tracklist_due`.
PREFILTER_HORIZON_DAYS = READ_OFFSETS_DAYS[-1] + 90

# String lengths of set_tracks.raw_title / raw_artist.
_RAW_MAX_LEN = 500

COMMUNITY = "community"


def _max_videos_per_run() -> int:
    try:
        return int(
            os.environ.get(
                "YT_TRACKLIST_MAX_VIDEOS_PER_RUN", DEFAULT_MAX_VIDEOS_PER_RUN
            )
        )
    except ValueError:
        return DEFAULT_MAX_VIDEOS_PER_RUN


# ── Pure helpers ─────────────────────────────────────────────────────────────


def _as_utc(dt):
    """Naive datetime (SQLite test runs) → UTC; PG returns aware datetimes."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def anchor_date(played_date, created_at) -> date | None:
    """Reading anchor: the upload date (``played_date``), else the import day."""
    if played_date is not None:
        return played_date
    if created_at is not None:
        return _as_utc(created_at).astimezone(timezone.utc).date()
    return None


def is_tracklist_due(anchor, checked_at, now) -> bool:
    """Is a YouTube set due for a (re-)read of its description + comments? (PURE)

    Never read → due (an old video is therefore read exactly once). Otherwise due
    when a reading deadline ``e`` (anchor + 0/2/7/90 days, at 00:00 UTC) falls
    after the last read and is reached: ``checked_at + slack < e <= now + slack``.
    Shifting both bounds by ``CADENCE_SLACK_DAYS`` keeps a run started a little
    early (or a read stamped a little before a deadline) from skipping or doubling
    a read. Once read past the +90 deadline, a set is never due again.
    """
    if checked_at is None:
        return True
    if anchor is None:
        return False
    checked_at = _as_utc(checked_at)
    now = _as_utc(now)
    slack = timedelta(days=CADENCE_SLACK_DAYS)
    base = datetime(anchor.year, anchor.month, anchor.day, tzinfo=timezone.utc)
    for offset in READ_OFFSETS_DAYS:
        deadline = base + timedelta(days=offset)
        if checked_at + slack < deadline <= now + slack:
            return True
    return False


def due_order_key(row):
    """Sort key: never read first, then most recent upload first, then newest id."""
    played = row["played_date"]
    return (
        row["checked_at"] is not None,
        played is None,
        -(played.toordinal() if played is not None else 0),
        -row["id"],
    )


def line_to_columns(line) -> dict:
    """Stable storage convention of a community line (re-read by the next lot).

    ``clean`` → ``raw_artist=left``, ``raw_title=right``; ``id`` → ``is_id=True``,
    same sides (``raw_title=raw`` when the line has no sides); ``unsplit`` →
    ``raw_artist=None``, ``raw_title=raw``. The sides are in the order WRITTEN —
    which one is the artist is decided downstream.
    """
    from workers.yt_tracklist import KIND_CLEAN, KIND_ID

    def _cut(text):
        return text[:_RAW_MAX_LEN] if text is not None else None

    if line.kind == KIND_CLEAN:
        artist, title, is_id = line.left, line.right, False
    elif line.kind == KIND_ID:
        is_id = True
        if line.left is None and line.right is None:
            artist, title = None, line.raw
        else:
            artist, title = line.left, line.right
    else:
        artist, title, is_id = None, line.raw, False
    return {
        "raw_artist": _cut(artist),
        "raw_title": _cut(title),
        "is_id": is_id,
        "timecode_ms": line.timecode_ms,
    }


# ── Task ─────────────────────────────────────────────────────────────────────


@celery_app.task(
    name="workers.tasks.fetch_youtube_tracklists",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,): SoftTimeLimitExceeded IS an
    # Exception, so that decorator would turn a soft timeout into a retry loop.
    # The Redis lock + per-batch commits + the internal deadline bound the run.
    soft_time_limit=YT_TRACKLIST_SOFT_TIME_LIMIT,
    time_limit=YT_TRACKLIST_TIME_LIMIT,
)
@cron_monitored(
    "workers.tasks.fetch_youtube_tracklists", time_limit=YT_TRACKLIST_TIME_LIMIT
)
def fetch_youtube_tracklists(self):
    """Nightly: read the description + comments of the due YouTube sets (C14.c).

    Single-instance: a Redis lock skips the run if another one is still in flight.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:fetch_youtube_tracklists"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=YT_TRACKLIST_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "fetch_youtube_tracklists already running (task %s), skipping", holder
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_fetch_youtube_tracklists(self)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_fetch_youtube_tracklists(task):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger, silent_failure_reason
    from workers.db import get_engine

    engine = get_engine()

    # AV9 internal deadline, checked before each batch.
    deadline = (
        time.monotonic()
        + YT_TRACKLIST_SOFT_TIME_LIMIT
        - YT_TRACKLIST_DEADLINE_MARGIN
    )
    # Read at RUNTIME (a `docker compose up -d` applies a change without a code
    # redeploy). Absent key → no-op.
    api_key = os.environ.get("YOUTUBE_API_KEY", "")
    max_videos = _max_videos_per_run()

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="fetch_youtube_tracklists",
            celery_task_id=task.request.id,
        ) as clog:
            try:
                stats = asyncio.run(
                    _fetch_driver(
                        api_key=api_key, deadline=deadline, max_videos=max_videos
                    )
                )
            except (SoftTimeLimitExceeded, asyncio.CancelledError):
                # The signal reached the task despite the deadline guard (or came
                # out of asyncio.run as a CancelledError): every batch is committed
                # inline, so progress is persisted. Return normally rather than
                # routing to the DLQ; the next run resumes from the due sets.
                logger.warning(
                    "fetch_youtube_tracklists: cut by soft time limit "
                    "(per-batch progress persisted, next run resumes)"
                )
                stats = {"status": "interrupted"}
            clog.set_stats(stats)
            # E3 — a run that mostly failed is "degraded", not "success". Videos
            # whose comments are disabled are a normal outcome, not an error.
            if "errors" in stats:
                reason = silent_failure_reason(
                    stats,
                    total=stats["checked"] + stats["errors"],
                    errors=stats["errors"],
                )
                if reason:
                    clog.mark_degraded(reason)

    return stats


async def _fetch_driver(*, api_key, deadline, max_videos):
    """Build the async engine + HTTP client + rate limiter, then run the core.

    Kept thin so :func:`_fetch_tracklists` stays fully injectable for unit tests.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker as async_sessionmaker
    from workers import youtube
    from workers.rate_limiter import RateLimiter

    limiter = RateLimiter()
    async_engine = create_async_engine(os.environ["DATABASE_URL"])
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession)
    client = youtube.default_client()
    try:
        async with client:
            return await _fetch_tracklists(
                session_factory,
                client,
                limiter,
                api_key=api_key,
                deadline=deadline,
                max_videos=max_videos,
            )
    finally:
        await async_engine.dispose()


def _new_stats() -> dict:
    return {
        "due": 0,
        "checked": 0,
        "with_tracklist": 0,
        "written": 0,
        "replaced": 0,
        "unchanged": 0,
        "protected": 0,
        "comments_unavailable": 0,
        "videos_unavailable": 0,
        "errors": 0,
        "quota_units": 0,
        "quota_stop": False,
        "deadline_hit": False,
    }


async def _load_due_sets(session_factory, now):
    """Eligible YouTube sets due for a read, in reading order.

    Eligible: ``source='youtube'``, a video id, not virtual, and either a root or
    the child of a VIRTUAL parent that has no TrackID child (TrackID wins — such a
    set must not spend quota). SQL prefilter (never read, or anchor within
    :data:`PREFILTER_HORIZON_DAYS`); the fine decision is :func:`is_tracklist_due`.
    """
    from models import DJSet
    from sqlalchemy import and_, exists, or_, select
    from sqlalchemy.orm import aliased

    parent = aliased(DJSet)
    sibling = aliased(DJSet)
    horizon_dt = now - timedelta(days=PREFILTER_HORIZON_DAYS)
    horizon_date = horizon_dt.date()

    has_trackid_child = exists().where(
        sibling.parent_set_id == DJSet.parent_set_id,
        sibling.source == "trackid",
    )
    stmt = (
        select(
            DJSet.id,
            DJSet.external_id,
            DJSet.played_date,
            DJSet.created_at,
            DJSet.tracklist_checked_at,
        )
        .outerjoin(parent, parent.id == DJSet.parent_set_id)
        .where(
            DJSet.source == "youtube",
            DJSet.external_id.isnot(None),
            DJSet.is_virtual.isnot(True),
            or_(
                DJSet.parent_set_id.is_(None),
                and_(parent.is_virtual.is_(True), ~has_trackid_child),
            ),
            or_(
                DJSet.tracklist_checked_at.is_(None),
                DJSet.played_date >= horizon_date,
                and_(
                    DJSet.played_date.is_(None),
                    DJSet.created_at >= horizon_dt,
                ),
            ),
        )
    )
    async with session_factory() as db:
        rows = (await db.execute(stmt)).all()

    due = []
    for set_id, external_id, played, created, checked in rows:
        if is_tracklist_due(anchor_date(played, created), checked, now):
            due.append(
                {
                    "id": set_id,
                    "external_id": external_id,
                    "played_date": played,
                    "checked_at": checked,
                }
            )
    due.sort(key=due_order_key)
    return due


async def _fetch_tracklists(
    session_factory, client, limiter, *, api_key, deadline, max_videos, now=None
):
    """Read the due YouTube sets' description + comments, store their tracklists.

    ``session_factory`` is an async ``sessionmaker``; ``client`` an injected
    ``httpx.AsyncClient`` (passed through to ``workers.youtube``); ``limiter`` a
    ``RateLimiter`` (or stand-in) whose ``acquire('youtube')`` is an async CM.
    Returns the stats dict (see :func:`_new_stats`).
    """
    from workers import youtube

    stats = _new_stats()

    # No Data-API key → nothing can be read. Warn and no-op WITHOUT stamping, so
    # every set stays due once a key is configured.
    if not api_key:
        logger.warning(
            "fetch_youtube_tracklists: no YOUTUBE_API_KEY set — skipping run "
            "(sets left un-checked for a later run)"
        )
        return stats

    now = now or datetime.now(timezone.utc)
    due = await _load_due_sets(session_factory, now)
    stats["due"] = len(due)
    worklist = due[: max(0, max_videos)]

    for start in range(0, len(worklist), YT_TRACKLIST_BATCH):
        # AV9 deadline: exit cleanly BEFORE the next batch (never mid-write).
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            logger.warning(
                "fetch_youtube_tracklists hit internal deadline (soft %ds - margin "
                "%ds); stopping (committed batches kept, next run resumes)",
                YT_TRACKLIST_SOFT_TIME_LIMIT,
                YT_TRACKLIST_DEADLINE_MARGIN,
            )
            break
        batch = worklist[start : start + YT_TRACKLIST_BATCH]
        video_ids = [row["external_id"] for row in batch]

        # 1. Snippets (description). An outage skips the batch WITHOUT stamping.
        try:
            stats["quota_units"] += 1
            async with limiter.acquire("youtube"):
                snippets = await youtube.fetch_video_snippets(
                    client, video_ids, api_key
                )
        except youtube.YouTubeQuotaError as exc:
            stats["quota_stop"] = True
            logger.warning(
                "fetch_youtube_tracklists: YouTube key refused on videos.list "
                "(%s %s), stopping (nothing stamped on the remaining videos)",
                exc.status_code,
                exc.reason,
            )
            break
        except youtube.YouTubeHTTPError as exc:
            stats["errors"] += len(batch)
            logger.warning(
                "fetch_youtube_tracklists: videos.list returned %s, skipping a "
                "batch of %d (not stamped)",
                exc.status_code,
                len(batch),
            )
            continue
        except Exception as exc:
            # Type only: a traceback of a client call would expose the key.
            stats["errors"] += len(batch)
            logger.warning(
                "fetch_youtube_tracklists: videos.list failed (%s), skipping a "
                "batch of %d (not stamped)",
                type(exc).__name__,
                len(batch),
            )
            continue

        # 2. Comments + parse, per video. Results are written in ONE transaction
        #    per batch; a quota stop keeps the videos already processed.
        results = []
        quota_stop = False
        for row in batch:
            vid = row["external_id"]
            snippet = snippets.get(vid)
            if snippet is None:
                stats["videos_unavailable"] += 1
                results.append((row, None))
                continue
            try:
                stats["quota_units"] += 1
                async with limiter.acquire("youtube"):
                    comments, refusal = await youtube.fetch_comment_threads(
                        client, vid, api_key
                    )
            except youtube.YouTubeQuotaError as exc:
                quota_stop = True
                logger.warning(
                    "fetch_youtube_tracklists: YouTube key refused on "
                    "commentThreads.list (%s %s), stopping (nothing stamped on "
                    "the remaining videos)",
                    exc.status_code,
                    exc.reason,
                )
                break
            except Exception as exc:
                # An outage (timeout, network, non-JSON body…) is not a check: the
                # video stays due. Type only — a traceback would expose the key.
                stats["errors"] += 1
                logger.warning(
                    "fetch_youtube_tracklists: comments of %s failed (%s), "
                    "not stamped",
                    vid,
                    type(exc).__name__,
                )
                continue
            if comments is None:
                stats["comments_unavailable"] += 1
                # A server-side 5xx is an outage, not "comments disabled": the
                # description was read so the video is stamped, but it counts
                # towards the degraded-run detection.
                if refusal and refusal.startswith("5"):
                    stats["errors"] += 1
            tracklist = youtube_tracklist_of(snippet["description"], comments or [])
            # C14.d: carry the hosting channel id (already in the snippet, no
            # extra call) so _write_batch records it in the same transaction.
            results.append(
                ({**row, "channel_id": snippet.get("channel_id")}, tracklist)
            )

        await _write_batch(session_factory, results, now, stats)
        if quota_stop:
            stats["quota_stop"] = True
            break

    return stats


def youtube_tracklist_of(description, comments):
    """Best tracklist of a video (thin seam over the pure L1 parser)."""
    from workers.yt_tracklist import find_best_tracklist

    return find_best_tracklist(description, comments)


async def _write_batch(session_factory, results, now, stats):
    """Store the batch's tracklists, stamp ``tracklist_checked_at``, commit once.

    ``results`` is a list of ``(row, tracklist | None)`` for the videos actually
    processed (unavailable video, comments refused and no tracklist included).
    """
    from models import DJSet, SetTrack
    from services.set_dedup_service import materialize_parent
    from sqlalchemy import and_, case, delete, func, select
    from workers.yt_tracklist import is_better

    if not results:
        return
    ids = [row["id"] for row, _tl in results]

    async with session_factory() as db:
        sets = {
            s.id: s
            for s in (
                await db.execute(select(DJSet).where(DJSet.id.in_(ids)))
            ).scalars()
        }
        # Current stored lines per set: total and "clean" (both sides, not ID —
        # the storage convention of line_to_columns).
        counts = {
            set_id: (total, clean or 0)
            for set_id, total, clean in (
                await db.execute(
                    select(
                        SetTrack.set_id,
                        func.count(SetTrack.id),
                        func.sum(
                            case(
                                (
                                    and_(
                                        SetTrack.is_id.isnot(True),
                                        SetTrack.raw_artist.isnot(None),
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                    )
                    .where(SetTrack.set_id.in_(ids))
                    .group_by(SetTrack.set_id)
                )
            ).all()
        }

        parents_to_rebuild = set()
        for row, tracklist in results:
            dj_set = sets.get(row["id"])
            if dj_set is None:
                continue  # deleted mid-run (concurrent merge) — nothing to stamp
            stats["checked"] += 1
            dj_set.tracklist_checked_at = now
            channel_id = row.get("channel_id")
            if channel_id and not dj_set.channel_external_id:
                dj_set.channel_external_id = channel_id
            if tracklist is None:
                continue
            stats["with_tracklist"] += 1

            total, clean = counts.get(dj_set.id, (0, 0))
            # Never touch a tracklist that is not ours (TrackID/historical lines).
            if total and dj_set.tracklist_source != COMMUNITY:
                stats["protected"] += 1
                continue
            current_clean = clean if total else 0
            if not is_better(tracklist, current_clean):
                stats["unchanged"] += 1
                continue

            await db.execute(delete(SetTrack).where(SetTrack.set_id == dj_set.id))
            for position, line in enumerate(tracklist.lines, start=1):
                db.add(
                    SetTrack(
                        set_id=dj_set.id,
                        position=position,
                        catalog_id=None,
                        match_attempted_at=None,
                        **line_to_columns(line),
                    )
                )
            dj_set.tracklist_source = COMMUNITY
            dj_set.completion_pct = 0.0
            stats["written"] += 1
            if total:
                stats["replaced"] += 1
            if dj_set.parent_set_id is not None:
                parents_to_rebuild.add(dj_set.parent_set_id)

        if parents_to_rebuild:
            await db.flush()
            for parent_id in sorted(parents_to_rebuild):
                await materialize_parent(db, parent_id)
        await db.commit()


# ═════════════════════════════════════════════════════════════════════════════
# C14.c lot L5a — nightly linking of the community lines to the catalog
# ═════════════════════════════════════════════════════════════════════════════
#
# The lines stored above are TEXT ONLY. ``match_community_tracklists`` links them:
# the L2 matcher (``workers.yt_tracklist_match.match_line``: Deezer both orders,
# then Beatport, behind the version guard) decides, the shared write module
# ``workers.yt_tracklist_link`` creates / fetches the catalog row and sets
# ``catalog_id``. Skeleton of the Beatport drain (``tasks/catalog.py``): queue
# ``enrich``, Redis lock, AV9 deadline + worker-shutdown flag checked before each
# batch, per-batch commit that discards only the failing batch, degraded check,
# NO autoretry. Searches run with NO database access; every write is sequential,
# after the searches of its batch (one session, never written during a gather).
#
# E1 — an outage is not an attempt: a Deezer/Beatport HTTP error leaves the line
# untouched (``match_attempted_at`` NULL or old, so it is retried next run). A
# Beatport stop (429 / no token / daily cap) turns Beatport off for the rest of
# the run; Deezer goes on, and a line Deezer could not link is then LEFT
# UNTOUCHED too (Beatport was not asked: stamping it would park it for a year
# without its second resort).

# Soft/hard limits + lock TTL, shared by the decorator AND the deadline guard.
YT_LINK_SOFT_TIME_LIMIT = 3000
YT_LINK_TIME_LIMIT = 3300
YT_LINK_LOCK_TTL = 3900

# AV9 margin. The deadline is checked between batches, so it must cover the
# WORST batch: a line falling through to Beatport costs up to ~8 searches at
# 0.66 req/s (~12 s), times YT_LINK_BATCH lines.
YT_LINK_DEADLINE_MARGIN = int(
    os.environ.get("YT_TRACKLIST_LINK_DEADLINE_MARGIN", "360")
)

# Lines searched then written per transaction.
YT_LINK_BATCH = 25

DEFAULT_LINK_MAX_LINES_PER_RUN = 500
# An unlinked line is searched again after this many days (an unreleased track
# may have come out in the meantime).
DEFAULT_RELINK_DAYS = 365

# Outcome kinds of one searched line.
_OUT_DEEZER = "deezer"
_OUT_BEATPORT = "beatport"
_OUT_NONE = "none"
_OUT_SKIPPED = "skipped"
_OUT_ERROR = "error"
_OUT_DEFERRED = "deferred"

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _link_max_lines() -> int:
    return _env_int(
        "YT_TRACKLIST_LINK_MAX_LINES_PER_RUN", DEFAULT_LINK_MAX_LINES_PER_RUN
    )


def _relink_days() -> int:
    return _env_int("YT_TRACKLIST_RELINK_DAYS", DEFAULT_RELINK_DAYS)


def _link_use_beatport() -> bool:
    raw = os.environ.get("YT_TRACKLIST_LINK_BEATPORT", "1").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def _new_link_stats() -> dict:
    return {
        "eligible": 0,
        "lines": 0,
        "linked_deezer": 0,
        "linked_beatport": 0,
        "none": 0,
        "skipped": 0,
        "isrc_blocked": 0,
        "key_conflicts": 0,
        "version_rejected": 0,
        "errors": 0,
        "deferred_beatport": 0,
        "created_entries": 0,
        "sets_touched": 0,
        "beatport_stop_reason": None,
        "deadline_hit": False,
        "shutdown_hit": False,
    }


@celery_app.task(
    name="workers.tasks.match_community_tracklists",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,) (SoftTimeLimitExceeded IS an
    # Exception). The lock + per-batch commits + internal deadline bound the run.
    soft_time_limit=YT_LINK_SOFT_TIME_LIMIT,
    time_limit=YT_LINK_TIME_LIMIT,
)
@cron_monitored(
    "workers.tasks.match_community_tracklists", time_limit=YT_LINK_TIME_LIMIT
)
def match_community_tracklists(self):
    """Nightly: link the community tracklist lines to the catalog (C14.c L5a).

    Single-instance: a Redis lock skips the run if another one is in flight.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:match_community_tracklists"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=YT_LINK_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "match_community_tracklists already running (task %s), skipping",
            holder,
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_match_community_tracklists(self)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_match_community_tracklists(task):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger, silent_failure_reason
    from workers.db import get_engine
    from workers.shutdown import make_shutdown_check

    engine = get_engine()
    deadline = time.monotonic() + YT_LINK_SOFT_TIME_LIMIT - YT_LINK_DEADLINE_MARGIN
    stop_requested = make_shutdown_check(getattr(task.request, "hostname", None))
    # Hoisted: a soft-limit cut still reports the batches already committed.
    stats = _new_link_stats()

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="match_community_tracklists",
            celery_task_id=task.request.id,
        ) as clog:
            try:
                asyncio.run(
                    _match_driver(
                        stats=stats,
                        deadline=deadline,
                        stop_requested=stop_requested,
                    )
                )
            except (SoftTimeLimitExceeded, asyncio.CancelledError):
                # Every batch is committed inline: progress is persisted and the
                # lines never reached stay eligible. Clean exit, no DLQ.
                logger.warning(
                    "match_community_tracklists: cut by soft time limit "
                    "(per-batch progress persisted), partial stats: %s",
                    stats,
                )
                stats["soft_limit_hit"] = True
            clog.set_stats(stats)
            # E3 — a run that mostly failed is "degraded", not "success".
            reason = silent_failure_reason(
                stats, total=stats["lines"], errors=stats["errors"]
            )
            if reason:
                clog.mark_degraded(reason)

    return stats


async def _match_driver(*, stats, deadline, stop_requested):
    """Build the async engine + HTTP pool, then run :func:`_match_lines`."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker as async_sessionmaker
    from workers.async_http import HttpPool, beatport_trends_reserve
    from workers.rate_limiter import RateLimiter

    async_engine = create_async_engine(os.environ["DATABASE_URL"])
    session_factory = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )
    try:
        # Drain side of the C15 quota split: stop at cap - reserve, so the
        # editorial trend reads keep their Beatport budget.
        async with HttpPool(
            RateLimiter(), beatport_reserve=beatport_trends_reserve()
        ) as pool:
            return await _match_lines(
                session_factory,
                pool,
                stats=stats,
                deadline=deadline,
                stop_requested=stop_requested,
                max_lines=_link_max_lines(),
                relink_days=_relink_days(),
                use_beatport=_link_use_beatport(),
            )
    finally:
        await async_engine.dispose()


def _eligible_lines_stmt(now, relink_days, max_lines):
    """Community ``clean`` lines not linked yet, never tried or tried long ago.

    Never-tried lines first, then the most recent sets (event date, else upload
    date), then the set order.
    """
    from models import DJSet, SetTrack
    from sqlalchemy import func, or_, select

    cutoff = now - timedelta(days=relink_days)
    set_date = func.coalesce(DJSet.event_date, DJSet.played_date)
    return (
        select(SetTrack.id)
        .join(DJSet, DJSet.id == SetTrack.set_id)
        .where(
            DJSet.tracklist_source == COMMUNITY,
            SetTrack.catalog_id.is_(None),
            SetTrack.is_id.isnot(True),
            SetTrack.raw_artist.isnot(None),
            or_(
                SetTrack.match_attempted_at.is_(None),
                SetTrack.match_attempted_at < cutoff,
            ),
        )
        .order_by(
            SetTrack.match_attempted_at.isnot(None),
            set_date.is_(None),
            set_date.desc(),
            DJSet.id.desc(),
            SetTrack.position,
            SetTrack.id,
        )
        .limit(max(0, max_lines))
    )


async def _fetch_deezer_track(pool, track_id):
    """Full ``/track/{id}`` payload (it carries the ISRC), or None if unusable."""
    hit = await pool.deezer_get(f"/track/{track_id}")
    if not isinstance(hit, dict) or hit.get("error") or not hit.get("id"):
        return None
    return hit


class _SearchState:
    """Per-run search state: the Beatport switch and its stop reason."""

    def __init__(self, use_beatport):
        self.wanted = use_beatport
        self.enabled = use_beatport
        self.stop_reason = None

    def stop_beatport(self, exc):
        if self.stop_reason is None:
            self.stop_reason = getattr(exc, "reason", None) or type(exc).__name__
            logger.warning(
                "match_community_tracklists: Beatport stopped (%s), Deezer only "
                "for the rest of the run",
                self.stop_reason,
            )
        self.enabled = False


async def _search_line(pool, line, state, stats):
    """Search ONE line (no DB access). Returns ``(kind, payload)``.

    ``kind``: deezer / beatport (payload = the platform track), none / skipped
    (stamp the attempt), error (outage: untouched), deferred (Beatport stopped
    before it could be asked: untouched).
    """
    from workers.async_http import (
        BeatportHTTPError,
        BeatportStopError,
        DeezerHTTPError,
    )
    from workers.yt_tracklist_match import (
        STATUS_BEATPORT,
        STATUS_DEEZER,
        STATUS_SKIPPED,
        match_line,
    )

    try:
        match = await match_line(pool, line, use_beatport=state.enabled)
    except BeatportStopError as exc:
        # Deezer already answered "no" for this line; Beatport is now off.
        state.stop_beatport(exc)
        return _OUT_DEFERRED, None
    except (DeezerHTTPError, BeatportHTTPError) as exc:
        logger.warning(
            "match_community_tracklists: search outage (%s), line left untouched",
            type(exc).__name__,
        )
        return _OUT_ERROR, None
    except Exception as exc:
        # Network errors (timeouts once retries are spent…) are outages too.
        logger.warning(
            "match_community_tracklists: search failed (%s), line left untouched",
            type(exc).__name__,
        )
        return _OUT_ERROR, None

    stats["version_rejected"] += match.version_rejected

    if match.status == STATUS_SKIPPED:
        return _OUT_SKIPPED, None
    if match.status == STATUS_BEATPORT:
        # The matcher hands over the validated payload: no re-read, no quota.
        # Missing (defensive) = treated as an outage, line left untouched.
        if not match.beatport_track:
            return _OUT_ERROR, None
        return _OUT_BEATPORT, match.beatport_track
    try:
        if match.status == STATUS_DEEZER:
            # /track/{id} stays needed: the search hit carries no ISRC.
            hit = await _fetch_deezer_track(pool, match.deezer_track_id)
            return (_OUT_DEEZER, hit) if hit else (_OUT_ERROR, None)
    except Exception as exc:
        logger.warning(
            "match_community_tracklists: track fetch failed (%s), line left "
            "untouched",
            type(exc).__name__,
        )
        return _OUT_ERROR, None

    # STATUS_NONE. A stop met INSIDE the searcher may have been recorded on the
    # pool without reaching us: honour it too.
    if state.enabled and getattr(pool, "beatport_stop", None) is not None:
        state.stop_beatport(pool.beatport_stop)
        return _OUT_DEFERRED, None
    if state.wanted and not state.enabled:
        return _OUT_DEFERRED, None
    return _OUT_NONE, None


async def _match_lines(
    session_factory,
    pool,
    *,
    stats,
    deadline,
    stop_requested,
    max_lines,
    relink_days,
    use_beatport,
    now=None,
):
    """Search then link the eligible community lines, batch by batch.

    ``session_factory`` is an async ``sessionmaker``; ``pool`` an ``HttpPool``
    (or a stand-in exposing ``deezer_get`` / ``beatport_api_get``). Mutates and
    returns ``stats`` (see :func:`_new_link_stats`).
    """
    from models import SetTrack
    from sqlalchemy import select
    from workers.yt_tracklist_link import line_from_set_track

    now = now or datetime.now(timezone.utc)
    state = _SearchState(use_beatport)

    async with session_factory() as db:
        ids = list(
            (await db.execute(_eligible_lines_stmt(now, relink_days, max_lines)))
            .scalars()
            .all()
        )
    stats["eligible"] = len(ids)

    for start in range(0, len(ids), YT_LINK_BATCH):
        if stop_requested():
            stats["shutdown_hit"] = True
            logger.warning(
                "match_community_tracklists: worker shutting down; stopping "
                "before next batch, partial stats: %s",
                stats,
            )
            break
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            logger.warning(
                "match_community_tracklists hit internal deadline (soft %ds - "
                "margin %ds); stopping before next batch",
                YT_LINK_SOFT_TIME_LIMIT,
                YT_LINK_DEADLINE_MARGIN,
            )
            break
        batch_ids = ids[start : start + YT_LINK_BATCH]

        # 1. Read the lines (short session, closed before any network call).
        async with session_factory() as db:
            rows = (
                (await db.execute(select(SetTrack).where(SetTrack.id.in_(batch_ids))))
                .scalars()
                .all()
            )
            lines = {
                st.id: (st.set_id, line_from_set_track(st))
                for st in rows
                if st.catalog_id is None
            }

        # 2. Search (no DB).
        outcomes = []
        for st_id in batch_ids:
            if st_id not in lines:
                continue  # deleted / linked concurrently
            set_id, line = lines[st_id]
            kind, payload = await _search_line(pool, line, state, stats)
            stats["lines"] += 1
            outcomes.append((st_id, set_id, kind, payload))
        stats["beatport_stop_reason"] = state.stop_reason

        # 3. Write, sequentially, one transaction for the batch.
        await _write_link_batch(session_factory, outcomes, now, stats)

    return stats


def _create_entry(session, kind, payload):
    from workers.yt_tracklist_link import (
        catalog_entry_from_beatport,
        catalog_entry_from_deezer,
    )

    if kind == _OUT_DEEZER:
        return catalog_entry_from_deezer(session, payload)
    return catalog_entry_from_beatport(session, payload)


async def _write_link_batch(session_factory, outcomes, now, stats):
    """Apply a batch of search outcomes, refresh the touched sets, commit once.

    Each catalog creation runs in a SAVEPOINT: a failure (unique race…) costs its
    line only (left untouched, retried next run). A failed COMMIT discards the
    whole batch (``tasks.catalog._commit_batch_or_discard``): nothing of it is
    stamped, every line stays eligible.
    """
    from models import DJSet, SetTrack
    from services.set_dedup_service import materialize_parent
    from workers.tasks.artists import CrawlIsrcBlocked, CrawlKeyConflict
    from workers.tasks.catalog import _commit_batch_or_discard
    from workers.yt_tracklist_link import apply_line_link, refresh_set_completion

    batch = {
        "linked_deezer": 0,
        "linked_beatport": 0,
        "none": 0,
        "skipped": 0,
        "isrc_blocked": 0,
        "key_conflicts": 0,
        "errors": 0,
        "deferred_beatport": 0,
        "created_entries": 0,
    }
    written = 0
    touched_sets = set()

    async with session_factory() as db:
        for st_id, set_id, kind, payload in outcomes:
            if kind == _OUT_ERROR:
                batch["errors"] += 1
                continue
            if kind == _OUT_DEFERRED:
                batch["deferred_beatport"] += 1
                continue
            st = await db.get(SetTrack, st_id)
            if st is None or st.catalog_id is not None:
                continue
            written += 1
            if kind in (_OUT_NONE, _OUT_SKIPPED):
                st.match_attempted_at = now
                batch[kind] += 1
                continue

            try:
                async with db.begin_nested():
                    entry, created = await db.run_sync(
                        lambda s, k=kind, p=payload: _create_entry(s, k, p)
                    )
            except CrawlIsrcBlocked:
                st.match_attempted_at = now
                batch["isrc_blocked"] += 1
                continue
            except CrawlKeyConflict:
                # The hit's key belongs to ANOTHER recording: attempted, unlinked.
                st.match_attempted_at = now
                batch["key_conflicts"] += 1
                continue
            except Exception:
                logger.warning(
                    "match_community_tracklists: catalog write failed for "
                    "set_track %s, line left untouched",
                    st_id,
                    exc_info=True,
                )
                batch["errors"] += 1
                continue
            if entry is None:
                st.match_attempted_at = now
                batch["none"] += 1
                continue
            await db.run_sync(lambda s, t=st, e=entry: apply_line_link(s, t, e, now))
            batch["linked_deezer" if kind == _OUT_DEEZER else "linked_beatport"] += 1
            if created:
                batch["created_entries"] += 1
            touched_sets.add(set_id)

        parents = set()
        for set_id in sorted(touched_sets):
            await db.run_sync(lambda s, sid=set_id: refresh_set_completion(s, sid))
            dj_set = await db.get(DJSet, set_id)
            if dj_set is not None and dj_set.parent_set_id is not None:
                parents.add(dj_set.parent_set_id)

        committed = await db.run_sync(
            lambda s: _commit_batch_or_discard(
                s, label="match_community_tracklists", batch_len=written
            )
        )
        if not committed:
            # Rolled back: nothing stamped, every written line stays eligible.
            stats["errors"] += written + batch["errors"]
            stats["deferred_beatport"] += batch["deferred_beatport"]
            return
        for key, value in batch.items():
            stats[key] += value
        stats["sets_touched"] += len(touched_sets)

        # The virtual parent mirrors its children's tracklists: rebuild it.
        for parent_id in sorted(parents):
            try:
                await materialize_parent(db, parent_id)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.warning(
                    "match_community_tracklists: materialize_parent failed for "
                    "set %s",
                    parent_id,
                    exc_info=True,
                )
