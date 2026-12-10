"""Celery task: nightly YouTube DJ-set watch (C14.b, YouTube-first slice).

Iterates the watched ``channels`` (``platform='youtube'``), pulls each channel's
RSS/Atom feed, keeps the "long" videos (= DJ sets, via the duration gate) and
creates metadata-only sets through the L2 client (``workers.youtube``). No model,
service or front change — pure orchestration of the L2 building blocks.

Skeleton mirrors ``tasks/sets.py``: a Redis single-instance lock in the wrapper
(SET NX EX + conditional release), a ``CrawlLogger`` on a sync ``Session``,
per-channel inline commits (so the work survives an interruption), an AV9
internal monotonic deadline (checked BEFORE each channel, module ``time`` so it is
fakeable in tests without touching the event loop's clock), and deliberately NO
``autoretry_for=(Exception,)`` (``SoftTimeLimitExceeded`` IS an ``Exception`` →
that decorator turns a soft timeout into a retry loop).

Invariants honoured: an HTTP outage (``YouTubeHTTPError``) is NOT a check — it
never fails the other channels and never stamps ``last_checked_at`` on the failed
channel (the next run retries it). A missing ``YOUTUBE_API_KEY`` (needed for the
duration gate) is a graceful no-op, never a crash.
"""

import asyncio
import logging
import os
import sys
import time

from workers.celery_app import celery_app
from workers.sentry_cron import cron_monitored

logger = logging.getLogger(__name__)

# Soft/hard limits + lock TTL. Extracted as module constants so the decorator AND
# the internal deadline guard share ONE source of truth (AV9 — never read
# task.soft_time_limit at runtime). The TTL is STRICTLY above the hard time_limit
# so a live run's lock can never expire under it; a worker killed mid-run leaves an
# orphan lock that self-heals within the TTL.
YOUTUBE_CRAWL_SOFT_TIME_LIMIT = 1800
YOUTUBE_CRAWL_TIME_LIMIT = 2100
YOUTUBE_CRAWL_LOCK_TTL = 2400

# AV9 — margin (seconds) subtracted from the soft limit to build an internal
# monotonic deadline checked before each channel. billiard's SoftTimeLimitExceeded
# can fire mid-write and be swallowed by the asyncio transport's error handler
# (DIGGY-APP-J), never reaching the task's except clause → the run dies at the hard
# limit (SIGKILL). The deadline exits the loop cleanly WITHOUT depending on signal
# delivery; the SoftTimeLimitExceeded catch stays in place as defense in depth.
YOUTUBE_CRAWL_DEADLINE_MARGIN = int(
    os.environ.get("YOUTUBE_CRAWL_DEADLINE_MARGIN", "120")
)

# ── Per-tier cadence (C14.d L3) ───────────────────────────────────────────────
# A channel's feed is only re-read when it is « due », from how recently it
# PUBLISHED a set (``channels.signals.last_set_at`` = the video publication date,
# never the Diggy creation time nor the run time): < ACTIVE days → daily,
# < WARM days → every WARM_EVERY days, else (or no set known) → every COLD_EVERY
# days. A never-checked channel is always due. Read at import like the other
# module knobs (a `docker compose up -d` applies a change).
YOUTUBE_CADENCE_ACTIVE_DAYS = float(os.environ.get("YOUTUBE_CADENCE_ACTIVE_DAYS", "60"))
YOUTUBE_CADENCE_WARM_DAYS = float(os.environ.get("YOUTUBE_CADENCE_WARM_DAYS", "180"))
YOUTUBE_CADENCE_WARM_EVERY = float(os.environ.get("YOUTUBE_CADENCE_WARM_EVERY", "3"))
YOUTUBE_CADENCE_COLD_EVERY = float(os.environ.get("YOUTUBE_CADENCE_COLD_EVERY", "7"))
# The beat fires every 24h sharp but last_checked_at is stamped DURING the previous
# run, so a strict threshold would skip every other run (CLAUDE.md pitfall, same
# value as tasks/radar.py + tasks/sets.py).
CADENCE_SLACK_DAYS = 0.25  # 6h: queue latency + crawl duration + clock skew


def _as_utc(dt):
    """Normalize a naive datetime (SQLite test runs) to UTC; PG returns aware."""
    from datetime import timezone

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _to_utc_datetime(value):
    """A feed ``published`` datetime or a ``played_date`` Date → aware UTC
    datetime (a Date becomes midnight UTC; an ISO string from SQLite is parsed).
    None or unparsable → None."""
    from datetime import date, datetime, timezone

    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            try:
                value = date.fromisoformat(value)
            except ValueError:
                return None
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    return None


def _parse_last_set_at(signals):
    """``signals.last_set_at`` (ISO UTC) → aware datetime, or None if absent or
    malformed (a bad value must never crash the run — it re-initialises)."""
    from datetime import datetime

    raw = (signals or {}).get("last_set_at") if isinstance(signals, dict) else None
    if not raw:
        return None
    try:
        return _as_utc(datetime.fromisoformat(raw))
    except (TypeError, ValueError):
        return None


def _channel_cadence_days(now, last_set_at):
    """Re-read interval (days) for a channel whose last set dates ``last_set_at``."""
    if last_set_at is None:
        return YOUTUBE_CADENCE_COLD_EVERY
    age_days = (now - _as_utc(last_set_at)).total_seconds() / 86400
    if age_days < YOUTUBE_CADENCE_ACTIVE_DAYS:
        return 1.0
    if age_days < YOUTUBE_CADENCE_WARM_DAYS:
        return YOUTUBE_CADENCE_WARM_EVERY
    return YOUTUBE_CADENCE_COLD_EVERY


def _is_channel_due(now, last_checked_at, last_set_at) -> bool:
    """PURE: is the channel due for a feed read at ``now``?

    Never checked → due. Otherwise due once the elapsed time since the last check
    exceeds the tier interval minus ``CADENCE_SLACK_DAYS``.
    """
    if last_checked_at is None:
        return True
    min_days = _channel_cadence_days(now, last_set_at)
    elapsed = (now - _as_utc(last_checked_at)).total_seconds() / 86400
    return elapsed > min_days - CADENCE_SLACK_DAYS


# ── Backfill (L7): one-shot historical catch-up dispatched on channel add ─────
# Same shape and rules as the crawl limits — own lock TTL STRICTLY above the hard
# time_limit, soft/time_limit + deadline margin as module constants shared by the
# decorator AND the internal deadline guard (AV9, one source of truth).
YOUTUBE_BACKFILL_SOFT_TIME_LIMIT = 1800
YOUTUBE_BACKFILL_TIME_LIMIT = 2100
YOUTUBE_BACKFILL_LOCK_TTL = 2400
YOUTUBE_BACKFILL_DEADLINE_MARGIN = int(
    os.environ.get("YOUTUBE_BACKFILL_DEADLINE_MARGIN", "120")
)
# Videos per DB transaction (also the durations-API batch size); the internal
# deadline is checked between batches so a long history exits cleanly mid-run.
YOUTUBE_BACKFILL_BATCH = 50


@celery_app.task(
    name="workers.tasks.crawl_youtube_channels",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,): SoftTimeLimitExceeded IS an
    # Exception, so that decorator would turn a soft timeout into a retry loop
    # (same footgun as the sets/artist backlog tasks). The Redis lock + per-channel
    # inline commits + the internal deadline guard are what bound the run.
    soft_time_limit=YOUTUBE_CRAWL_SOFT_TIME_LIMIT,
    time_limit=YOUTUBE_CRAWL_TIME_LIMIT,
)
@cron_monitored(
    "workers.tasks.crawl_youtube_channels", time_limit=YOUTUBE_CRAWL_TIME_LIMIT
)
def crawl_youtube_channels(self):
    """Nightly: poll every watched YouTube channel for new DJ sets (C14.b).

    Single-instance: a Redis lock skips the run if another one is still in flight.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:crawl_youtube_channels"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=YOUTUBE_CRAWL_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "crawl_youtube_channels already running (task %s), skipping", holder
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_crawl_youtube_channels(self)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_crawl_youtube_channels(task):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger
    from workers.db import get_engine

    engine = get_engine()

    # AV9 internal deadline (see YOUTUBE_CRAWL_DEADLINE_MARGIN): checked at the top
    # of each channel iteration so a shortened run exits cleanly without depending
    # on the SoftTimeLimitExceeded signal being delivered.
    deadline = (
        time.monotonic()
        + YOUTUBE_CRAWL_SOFT_TIME_LIMIT
        - YOUTUBE_CRAWL_DEADLINE_MARGIN
    )
    # Read the Data-API key at RUNTIME (a `docker compose up -d` applies a change
    # without a code redeploy). It gates the duration lookup; absent → no-op.
    api_key = os.environ.get("YOUTUBE_API_KEY", "")

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="crawl_youtube_channels",
            celery_task_id=task.request.id,
        ) as clog:
            try:
                stats = asyncio.run(
                    _crawl_driver(api_key=api_key, deadline=deadline)
                )
            except SoftTimeLimitExceeded:
                # The signal reached the task despite the deadline guard: every
                # channel is committed inline, so progress is persisted. Flush a
                # partial log and return normally instead of routing to the DLQ (no
                # autoretry is present to absorb it); the next run resumes from the
                # least-recently-checked channels (last_checked_at ordering).
                logger.warning(
                    "crawl_youtube_channels: cut by soft time limit "
                    "(per-channel progress persisted, next run resumes)"
                )
                stats = {"status": "interrupted"}
            clog.set_stats(stats)

    return stats


async def _crawl_driver(*, api_key, deadline):
    """Build the async engine + HTTP client + rate limiter, then run the core.

    Kept thin so the real work (:func:`_crawl_channels`) stays fully injectable
    for unit tests (an in-memory engine + a fake limiter/client). Disposes the
    engine and closes the client in ``finally``.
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
            return await _crawl_channels(
                session_factory,
                client,
                limiter,
                api_key=api_key,
                deadline=deadline,
            )
    finally:
        await async_engine.dispose()


async def _crawl_channels(session_factory, client, limiter, *, api_key, deadline):
    """Iterate the watched YouTube channels and create metadata-only sets.

    ``session_factory`` is an async ``sessionmaker``; ``client`` an injected
    ``httpx.AsyncClient`` (passed through to the L2 cores); ``limiter`` a
    ``RateLimiter`` (or stand-in) whose ``acquire('youtube')`` is an async CM.
    Returns the stats dict ``{channels, channels_total, feed_errors,
    duration_errors, videos_seen, sets_created, deadline_hit}``, plus
    ``feed_error_codes`` ("404:150, 500:1") when a feed failed. ``channels`` counts
    the feeds actually read, ``channels_total`` the worklist: a run that misses most
    channels still ends in ``success``, so the gap must stay visible in crawl_logs.

    Since C14.d L3 only the DUE channels are read (:func:`_is_channel_due`):
    ``channels_total`` stays the watched total, ``due_total`` the worklist kept and
    ``skipped_not_due`` the rest (neither read nor stamped).
    """
    from collections import Counter
    from datetime import datetime, timezone

    import httpx
    from models import Channel, DJSet
    from sqlalchemy import select, update
    from workers import youtube

    stats = {
        "channels": 0,
        "channels_total": 0,
        "feed_errors": 0,
        "duration_errors": 0,
        "videos_seen": 0,
        "sets_created": 0,
        "deadline_hit": False,
    }
    feed_error_codes: Counter = Counter()

    # No Data-API key → we cannot gate durations, so the run can't decide which
    # videos are sets. Warn and no-op WITHOUT stamping last_checked_at, so every
    # channel stays due once a key is configured (graceful, never a crash).
    if not api_key:
        logger.warning(
            "crawl_youtube_channels: no YOUTUBE_API_KEY set — skipping run "
            "(channels left un-checked for a later run)"
        )
        return stats

    # Worklist: watched, non-excluded, resolved youtube channels, least recently
    # checked first (NULLS FIRST → a never-checked channel wins). Read into plain
    # tuples (detached) so no per-channel commit expires ORM state.
    async with session_factory() as db:
        result = await db.execute(
            select(
                Channel.id,
                Channel.external_id,
                Channel.name,
                Channel.last_checked_at,
                Channel.signals,
            )
            .where(
                Channel.platform == "youtube",
                Channel.watched.is_(True),
                Channel.excluded.isnot(True),
                Channel.external_id.isnot(None),
            )
            .order_by(Channel.last_checked_at.asc().nulls_first())
        )
        candidates = result.all()
        # last_set_at fallback for channels that never had it stamped: ONE grouped
        # read of the youtube sets, by channel id, else by channel name for the
        # sets created before channel_external_id existed.
        init_last_set = {}
        if any(_parse_last_set_at(row.signals) is None for row in candidates):
            init_last_set = await _load_last_set_fallback(db, candidates)
    stats["channels_total"] = len(candidates)

    # Per-tier cadence (C14.d L3): keep only the DUE channels, order preserved.
    now_run = datetime.now(timezone.utc)
    worklist = []
    for row in candidates:
        last_set_at = _parse_last_set_at(row.signals)
        stored = last_set_at is not None
        if last_set_at is None:
            last_set_at = init_last_set.get(row.id)
        if _is_channel_due(now_run, row.last_checked_at, last_set_at):
            # Only an INITIALISED value (not already in signals) is written back.
            worklist.append(
                (row.id, row.external_id, row.name, None if stored else last_set_at)
            )
    stats["due_total"] = len(worklist)
    stats["skipped_not_due"] = len(candidates) - len(worklist)

    for chan_id, external_id, chan_name, init_set_at in worklist:
        # AV9 deadline: exit cleanly BEFORE the next channel (never mid-write).
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            logger.warning(
                "crawl_youtube_channels hit internal deadline (soft %ds - margin "
                "%ds); stopping (checked channels committed, next run resumes)",
                YOUTUBE_CRAWL_SOFT_TIME_LIMIT,
                YOUTUBE_CRAWL_DEADLINE_MARGIN,
            )
            break

        # 1. Feed. An outage is NOT a check: skip this channel, do not stamp
        #    last_checked_at, do not fail the others (the next run retries it).
        try:
            async with limiter.acquire("youtube"):
                videos = await youtube.fetch_channel_feed(client, external_id)
        except youtube.YouTubeHTTPError as exc:
            stats["feed_errors"] += 1
            feed_error_codes[str(exc.status_code)] += 1
            logger.warning(
                "crawl_youtube_channels: feed fetch failed for %s (%s), "
                "skipping channel (not stamped)",
                chan_name,
                external_id,
                exc_info=True,
            )
            continue
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            # Transient network failure: same treatment as a non-200 (skip, not
            # stamped, the next run retries it) — a WARNING, not a Sentry error
            # (DIGGY-APP-27: a ReadTimeout on one feed was reported as an error).
            stats["feed_errors"] += 1
            feed_error_codes[type(exc).__name__] += 1
            logger.warning(
                "crawl_youtube_channels: transient network error for %s (%s): "
                "%s, skipping channel (not stamped)",
                chan_name,
                external_id,
                type(exc).__name__,
            )
            continue
        except Exception as exc:
            stats["feed_errors"] += 1
            feed_error_codes[type(exc).__name__] += 1
            logger.exception(
                "crawl_youtube_channels: unexpected feed error for %s (%s)",
                chan_name,
                external_id,
            )
            continue

        stats["channels"] += 1
        stats["videos_seen"] += len(videos)

        # 2. Drop videos already stored as a youtube set (idempotence / quota).
        video_ids = [v["video_id"] for v in videos if v.get("video_id")]
        known: set = set()
        if video_ids:
            async with session_factory() as db:
                res = await db.execute(
                    select(DJSet.external_id).where(
                        DJSet.source == "youtube",
                        DJSet.external_id.in_(video_ids),
                    )
                )
                known = {row[0] for row in res}
        fresh = [
            v for v in videos if v.get("video_id") and v["video_id"] not in known
        ]

        # 3. Durations for the fresh videos (the set-duration gate). An outage
        #    skips the channel WITHOUT stamping (retry next run).
        durations: dict = {}
        if fresh:
            try:
                async with limiter.acquire("youtube"):
                    durations = await youtube.fetch_video_durations(
                        client, [v["video_id"] for v in fresh], api_key
                    )
            except youtube.YouTubeHTTPError:
                stats["duration_errors"] += 1
                logger.warning(
                    "crawl_youtube_channels: durations fetch failed for %s, "
                    "skipping channel (not stamped)",
                    chan_name,
                    exc_info=True,
                )
                continue
            except Exception:
                stats["duration_errors"] += 1
                logger.exception(
                    "crawl_youtube_channels: unexpected durations error for %s",
                    chan_name,
                )
                continue

        # 4. Create metadata-only sets for videos clearing the gate, then stamp
        #    last_checked_at — all in ONE transaction committed PER CHANNEL, so
        #    the work survives an interruption.
        async with session_factory() as db:
            created_here = 0
            # Most recent PUBLICATION date among the sets created here (C14.d L3).
            newest_published = None
            for v in fresh:
                secs = durations.get(v["video_id"])
                if not youtube.is_set_duration(secs):
                    continue
                # Feed a duration_ms so upsert_youtube_set records it.
                enriched = {**v, "duration_ms": secs * 1000}
                try:
                    _dj, created = await youtube.upsert_youtube_set(
                        db,
                        video=enriched,
                        channel_name=chan_name,
                        channel_external_id=external_id,
                    )
                    if created:
                        created_here += 1
                        published = _to_utc_datetime(v.get("published"))
                        if published is not None and (
                            newest_published is None or published > newest_published
                        ):
                            newest_published = published
                except Exception:
                    logger.exception(
                        "crawl_youtube_channels: upsert failed for video %s "
                        "(channel %s)",
                        v.get("video_id"),
                        chan_name,
                    )

            now = datetime.now(timezone.utc)
            values = {"last_checked_at": now}
            # last_set_at (C14.d L3) = the PUBLICATION date of the newest set
            # created here (falls back to « now » only when no created video
            # carries one), else the value initialised from the sets table. An old
            # video seen for the first time must not make a channel « active ».
            # Same transaction as last_checked_at, merged into the CURRENT signals
            # (other keys kept) and NEVER moved backwards.
            if created_here:
                new_last_set = newest_published or now
            else:
                new_last_set = init_set_at
            if new_last_set is not None:
                current = await db.scalar(
                    select(Channel.signals).where(Channel.id == chan_id)
                )
                merged = dict(current) if isinstance(current, dict) else {}
                existing = _parse_last_set_at(merged)
                if existing is not None and existing > new_last_set:
                    new_last_set = existing
                merged["last_set_at"] = _as_utc(new_last_set).isoformat()
                values["signals"] = merged
            await db.execute(
                update(Channel).where(Channel.id == chan_id).values(**values)
            )
            await db.commit()
            stats["sets_created"] += created_here

    if feed_error_codes:
        stats["feed_error_codes"] = ", ".join(
            f"{code}:{n}" for code, n in feed_error_codes.most_common()
        )
        logger.warning(
            "crawl_youtube_channels: %d/%d feeds failed (%s)",
            stats["feed_errors"],
            stats["channels_total"],
            stats["feed_error_codes"],
        )

    return stats


async def _load_last_set_fallback(db, candidates):
    """``{channel_id: publication date of its newest youtube set}`` for the
    channels whose ``signals`` lack ``last_set_at``, from ONE grouped query on
    ``sets``.

    Uses ``played_date`` (the video's publication date, a ``Date`` → midnight
    UTC), never ``created_at``: a back-catalogue backfill creates OLD sets today,
    which must not make the channel « active ». Sets with a NULL ``played_date``
    are ignored. A set is attributed by ``channel_external_id`` when it carries
    one, else by its ``channel`` name (sets created before C14.d L1). Channels
    with no dated set are absent from the result.
    """
    from models import DJSet
    from sqlalchemy import func, select

    res = await db.execute(
        select(
            DJSet.channel_external_id,
            DJSet.channel,
            func.max(DJSet.played_date),
        )
        .where(DJSet.source == "youtube", DJSet.played_date.isnot(None))
        .group_by(DJSet.channel_external_id, DJSet.channel)
    )
    by_ext: dict = {}
    by_name: dict = {}
    for ext, name, last in res:
        last = _to_utc_datetime(last)
        if last is None:
            continue
        if ext:
            if ext not in by_ext or last > by_ext[ext]:
                by_ext[ext] = last
        elif name:
            if name not in by_name or last > by_name[name]:
                by_name[name] = last

    out = {}
    for row in candidates:
        if _parse_last_set_at(row.signals) is not None:
            continue
        found = [v for v in (by_ext.get(row.external_id), by_name.get(row.name)) if v]
        if found:
            out[row.id] = max(found)
    return out


# ── Backfill (L7): one-shot historical catch-up on channel add ────────────────


@celery_app.task(
    name="workers.tasks.backfill_youtube_channel",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,): SoftTimeLimitExceeded IS an
    # Exception (same footgun as the crawl task). The per-channel Redis lock +
    # per-batch commits + the internal deadline bound the run; a re-add re-
    # dispatches if a run aborts on an outage.
    soft_time_limit=YOUTUBE_BACKFILL_SOFT_TIME_LIMIT,
    time_limit=YOUTUBE_BACKFILL_TIME_LIMIT,
)
def backfill_youtube_channel(self, channel_id):
    """One-shot: backfill a channel's HISTORICAL DJ sets on add (C14.b, L7).

    The nightly RSS/Atom watch (:func:`crawl_youtube_channels`) only sees the ~15
    latest uploads; this task pages the channel's « uploads » playlist via the
    Data API to catch the back-catalogue once, right after the channel is added.

    Single-instance PER CHANNEL via a Redis lock (``lock:backfill_youtube_channel:
    {channel_id}``) so two backfills of the same channel never overlap.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = f"lock:backfill_youtube_channel:{channel_id}"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=YOUTUBE_BACKFILL_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "backfill_youtube_channel already running for channel %s (task %s), "
            "skipping",
            channel_id,
            holder,
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_backfill_youtube_channel(self, channel_id)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_backfill_youtube_channel(task, channel_id):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger
    from workers.db import get_engine

    engine = get_engine()

    # AV9 internal deadline (module `time` so it is fakeable in tests without
    # touching the event loop's clock — see the crawl task).
    deadline = (
        time.monotonic()
        + YOUTUBE_BACKFILL_SOFT_TIME_LIMIT
        - YOUTUBE_BACKFILL_DEADLINE_MARGIN
    )
    # Read the Data-API key at RUNTIME; absent → graceful no-op.
    api_key = os.environ.get("YOUTUBE_API_KEY", "")

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="backfill_youtube_channel",
            celery_task_id=task.request.id,
        ) as clog:
            try:
                stats = asyncio.run(
                    _backfill_driver(
                        channel_id=channel_id, api_key=api_key, deadline=deadline
                    )
                )
            except SoftTimeLimitExceeded:
                # Every batch is committed inline, so progress is persisted. Flush a
                # partial log and return normally rather than routing to the DLQ (no
                # autoretry is present); the channel can be re-added to finish.
                logger.warning(
                    "backfill_youtube_channel: cut by soft time limit for channel "
                    "%s (per-batch progress persisted)",
                    channel_id,
                )
                stats = {"status": "interrupted"}
            clog.set_stats(stats)

    return stats


async def _backfill_driver(*, channel_id, api_key, deadline):
    """Build the async engine + HTTP client + rate limiter, then run the core.

    Kept thin so :func:`_backfill_channel` stays fully injectable for unit tests
    (an in-memory engine + a fake limiter/client). Disposes the engine in
    ``finally``.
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
            return await _backfill_channel(
                session_factory,
                client,
                limiter,
                channel_id=channel_id,
                api_key=api_key,
                deadline=deadline,
            )
    finally:
        await async_engine.dispose()


async def _backfill_channel(
    session_factory, client, limiter, *, channel_id, api_key, deadline
):
    """Page one channel's uploads history and create metadata-only sets.

    Returns ``{videos_seen, sets_created, deadline_hit}``. Returns early (nothing
    created) when the channel is absent / not youtube / unresolved (external_id
    NULL) / excluded, or when no Data-API key is configured. A YouTube outage (or a
    malformed non-UC id) aborts CLEANLY, keeping what was committed; the internal
    deadline is checked between batches (AV9). Deliberately does NOT stamp
    ``last_checked_at`` — cadence is the nightly crawl's job, this is a one-shot.
    """
    from models import Channel, DJSet
    from sqlalchemy import select
    from workers import youtube

    stats = {"videos_seen": 0, "sets_created": 0, "deadline_hit": False}

    # Load the target channel row as a detached tuple.
    async with session_factory() as db:
        row = (
            await db.execute(
                select(
                    Channel.external_id,
                    Channel.name,
                    Channel.platform,
                    Channel.excluded,
                ).where(Channel.id == channel_id)
            )
        ).first()

    if row is None:
        logger.warning(
            "backfill_youtube_channel: channel %s not found — nothing to do",
            channel_id,
        )
        return stats
    external_id, chan_name, platform, excluded = row
    if platform != "youtube" or not external_id or excluded:
        logger.info(
            "backfill_youtube_channel: channel %s not eligible (platform=%s, "
            "external_id=%r, excluded=%s) — nothing to do",
            channel_id,
            platform,
            external_id,
            excluded,
        )
        return stats

    # No Data-API key → cannot page the playlist or gate durations. Graceful no-op.
    if not api_key:
        logger.warning(
            "backfill_youtube_channel: no YOUTUBE_API_KEY — skipping backfill of "
            "channel %s (nothing created)",
            channel_id,
        )
        return stats

    # 1. Page the uploads playlist (most-recent first, capped). An outage or a
    #    malformed (non-UC) id aborts cleanly — the add already succeeded, a re-add
    #    re-dispatches.
    try:
        async with limiter.acquire("youtube"):
            videos = await youtube.fetch_channel_uploads(
                client,
                external_id,
                api_key,
                max_videos=youtube.YOUTUBE_BACKFILL_MAX_VIDEOS,
            )
    except youtube.YouTubeHTTPError:
        logger.warning(
            "backfill_youtube_channel: uploads fetch failed for %s (%s), aborting "
            "backfill (re-add to retry)",
            chan_name,
            external_id,
            exc_info=True,
        )
        return stats
    except ValueError:
        logger.warning(
            "backfill_youtube_channel: channel %s has a non-UC external_id %r, "
            "cannot backfill",
            chan_name,
            external_id,
        )
        return stats

    stats["videos_seen"] = len(videos)

    # 2. Drop videos already stored as a youtube set (idempotence — a re-run, or an
    #    RSS crawl that already caught a recent upload, creates nothing).
    video_ids = [v["video_id"] for v in videos if v.get("video_id")]
    known: set = set()
    if video_ids:
        async with session_factory() as db:
            res = await db.execute(
                select(DJSet.external_id).where(
                    DJSet.source == "youtube",
                    DJSet.external_id.in_(video_ids),
                )
            )
            known = {row[0] for row in res}
    fresh = [
        v for v in videos if v.get("video_id") and v["video_id"] not in known
    ]

    # 3. Batch: deadline gate → durations → set-duration gate → upsert → commit
    #    PER BATCH so a long history survives an interruption.
    for start in range(0, len(fresh), YOUTUBE_BACKFILL_BATCH):
        # AV9 deadline: exit cleanly BEFORE the next batch (never mid-write).
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            logger.warning(
                "backfill_youtube_channel hit internal deadline for channel %s "
                "(soft %ds - margin %ds); stopping (committed batches kept)",
                channel_id,
                YOUTUBE_BACKFILL_SOFT_TIME_LIMIT,
                YOUTUBE_BACKFILL_DEADLINE_MARGIN,
            )
            break
        batch = fresh[start : start + YOUTUBE_BACKFILL_BATCH]

        # Durations for the batch (the set-duration gate). An outage stops the run
        # WITHOUT losing the committed batches (retry via a re-add).
        try:
            async with limiter.acquire("youtube"):
                durations = await youtube.fetch_video_durations(
                    client, [v["video_id"] for v in batch], api_key
                )
        except youtube.YouTubeHTTPError:
            logger.warning(
                "backfill_youtube_channel: durations fetch failed for %s, "
                "stopping (committed batches kept)",
                chan_name,
                exc_info=True,
            )
            break
        except Exception:
            logger.exception(
                "backfill_youtube_channel: unexpected durations error for %s",
                chan_name,
            )
            break

        async with session_factory() as db:
            created_here = 0
            for v in batch:
                secs = durations.get(v["video_id"])
                if not youtube.is_set_duration(secs):
                    continue
                # Feed a duration_ms so upsert_youtube_set records it.
                enriched = {**v, "duration_ms": secs * 1000}
                try:
                    _dj, created = await youtube.upsert_youtube_set(
                        db,
                        video=enriched,
                        channel_name=chan_name,
                        channel_external_id=external_id,
                    )
                    if created:
                        created_here += 1
                except Exception:
                    logger.exception(
                        "backfill_youtube_channel: upsert failed for video %s "
                        "(channel %s)",
                        v.get("video_id"),
                        chan_name,
                    )
            await db.commit()
            stats["sets_created"] += created_here

    return stats
