"""Monitoring service — reads the backlog time-series (metric_snapshots) and the
throughput/error/duration history (crawl_logs) for the admin monitoring page.

Everything is aggregated in Python: the JSON ``stats`` column is decoded to a
dict by SQLAlchemy on read, so we never reach for a PG-only JSON SQL operator —
the test suite runs on SQLite, prod on PostgreSQL, and both must agree.

Async (AsyncSession) side. DB loaders are awaited SEQUENTIALLY on the one
session (never asyncio.gather on a shared AsyncSession — it wedges asyncpg).
"""

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

# A backlog snapshot older than this ⇒ the hourly sampler (snapshot_backlogs on
# diggy_worker) has stopped and the time-series charts are frozen at that date
# (the chart interpolates across the hole, masking it). 2 h = at least two
# missed hourly ticks — surfaced as an alert on the admin monitoring page.
SNAPSHOT_STALE_AFTER = timedelta(hours=2)

# Series cache (Observabilité L3): the two time-series aggregate up to a year of
# crawl_logs/metric_snapshots per display — cached in Redis so the admin tab
# doesn't recompute on every visit. Keyed by the days window only (the data is
# viewer-independent); 10 min TTL keeps the charts near-live while the hourly
# sampler ticks. Fail-open like every other Redis cache: an unavailable Redis
# just recomputes (availability > a warm cache).
_SERIES_CACHE_PREFIX = "monitoring:series"
_SERIES_CACHE_TTL = 600

# Celery dead-letter queue: a Redis LIST fed by the task_failure handler of
# workers/celery_app.py (LPUSH a JSON entry, LTRIM to the last 1000) — so the
# list order is newest first.
DLQ_KEY = "dead_letter"

# Latest-run status is reported for these tasks in a fixed order; any other
# task_type present in crawl_logs is appended after them (alphabetically).
_KEY_TASK_TYPES = [
    "enrich_catalog",
    "enrich_beatport",
    "crawl_radar",
    "crawl_single_playlist",
    "recrawl_incomplete_sets",
    "crawl_trackid_latest",
    "backfill_trackid_sets",
    "compute_trends",
    "link_set_artists",
    "check_followed_artists",
    "recompute_artist_cohort",
]


def _as_int(value) -> int:
    """Coerce a stats value to int, treating anything non-numeric as 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    return 0


async def get_backlog_series(db: AsyncSession, since: datetime) -> list[dict]:
    """Backlog snapshots captured on/after ``since``, oldest first."""
    from models import MetricSnapshot

    rows = (
        (
            await db.execute(
                select(MetricSnapshot)
                .where(MetricSnapshot.captured_at >= since)
                .order_by(MetricSnapshot.captured_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {"captured_at": r.captured_at.isoformat(), "payload": r.payload or {}}
        for r in rows
    ]


async def get_throughput_series(db: AsyncSession, since: datetime) -> list[dict]:
    """Aggregate crawl_logs since ``since`` by (day, task_type, source).

    Per group: run count, error-run count (status='error'), degraded-run
    count (status='degraded', E3 L3 — counted APART from errors), summed
    enriched/not_found/merged (from the ``stats`` JSON), average + max
    duration_ms, and the derived hit-rate enriched/(enriched+not_found).
    Aggregated in Python — no JSON SQL operator (dialect-neutral). Only the
    columns the aggregation consumes are selected (a 30-day window is thousands
    of rows; full ORM entities carried stats + error_message dead weight).
    """
    from models import CrawlLog

    logs = (
        await db.execute(
            select(
                CrawlLog.started_at,
                CrawlLog.task_type,
                CrawlLog.source,
                CrawlLog.status,
                CrawlLog.stats,
                CrawlLog.duration_ms,
            )
            .where(CrawlLog.started_at >= since)
            .order_by(CrawlLog.started_at.asc())
        )
    ).all()

    groups: dict[tuple, dict] = {}
    for log in logs:
        if log.started_at is None:
            continue
        day = log.started_at.date().isoformat()
        key = (day, log.task_type, log.source)
        acc = groups.get(key)
        if acc is None:
            acc = groups[key] = {
                "day": day,
                "task_type": log.task_type,
                "source": log.source,
                "runs": 0,
                "errors": 0,
                "degraded": 0,
                "enriched": 0,
                "not_found": 0,
                "merged": 0,
                "_dur_sum": 0,
                "_dur_n": 0,
                "duration_ms_max": None,
            }
        acc["runs"] += 1
        if log.status == "error":
            acc["errors"] += 1
        elif log.status == "degraded":
            acc["degraded"] += 1
        stats = log.stats or {}
        acc["enriched"] += _as_int(stats.get("enriched"))
        acc["not_found"] += _as_int(stats.get("not_found"))
        acc["merged"] += _as_int(stats.get("merged"))
        if log.duration_ms is not None:
            acc["_dur_sum"] += log.duration_ms
            acc["_dur_n"] += 1
            acc["duration_ms_max"] = (
                log.duration_ms
                if acc["duration_ms_max"] is None
                else max(acc["duration_ms_max"], log.duration_ms)
            )

    series = []
    for acc in groups.values():
        denom = acc["enriched"] + acc["not_found"]
        series.append(
            {
                "day": acc["day"],
                "task_type": acc["task_type"],
                "source": acc["source"],
                "runs": acc["runs"],
                "errors": acc["errors"],
                "degraded": acc["degraded"],
                "enriched": acc["enriched"],
                "not_found": acc["not_found"],
                "merged": acc["merged"],
                "hit_rate": round(acc["enriched"] / denom, 4) if denom else None,
                "duration_ms_avg": (
                    round(acc["_dur_sum"] / acc["_dur_n"]) if acc["_dur_n"] else None
                ),
                "duration_ms_max": acc["duration_ms_max"],
            }
        )
    series.sort(key=lambda r: (r["day"], r["task_type"], r["source"] or ""))
    return series


async def get_latest_snapshot(db: AsyncSession) -> dict | None:
    """Most recent backlog snapshot as ``{captured_at (ISO), payload}``, or None.

    Lean twin of the snapshot read inside :func:`get_current_status` — the admin
    /backlog dashboard needs only this one row, not the full status assembly, so
    it does no crawl_logs work.
    """
    from models import MetricSnapshot

    latest = (
        await db.execute(
            select(MetricSnapshot)
            .order_by(MetricSnapshot.captured_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        return None
    return {
        "captured_at": latest.captured_at.isoformat(),
        "payload": latest.payload or {},
    }


async def get_current_status(db: AsyncSession) -> dict:
    """Latest run per task_type + the most recent backlog snapshot.

    Key task types (``_KEY_TASK_TYPES``) come first in that fixed order; any
    other task_type present in crawl_logs is appended alphabetically.

    The latest run per task is ONE window query (row_number over a per-task
    partition, newest ``started_at`` first with an ``id`` tie-break) instead of
    the old distinct + per-task LIMIT-1 loop (~12 sorted queries). Window
    functions run on both SQLite and PG; the display order stays a Python sort.
    """
    from models import CrawlLog, MetricSnapshot

    rn = (
        func.row_number()
        .over(
            partition_by=CrawlLog.task_type,
            order_by=(CrawlLog.started_at.desc(), CrawlLog.id.desc()),
        )
        .label("rn")
    )
    ranked = select(
        CrawlLog.task_type,
        CrawlLog.source,
        CrawlLog.status,
        CrawlLog.started_at,
        CrawlLog.finished_at,
        CrawlLog.duration_ms,
        rn,
    ).subquery()
    rows = (
        await db.execute(
            select(
                ranked.c.task_type,
                ranked.c.source,
                ranked.c.status,
                ranked.c.started_at,
                ranked.c.finished_at,
                ranked.c.duration_ms,
            ).where(ranked.c.rn == 1)
        )
    ).all()

    by_task = {row.task_type: row for row in rows}
    ordered = [t for t in _KEY_TASK_TYPES if t in by_task] + sorted(
        t for t in by_task if t not in _KEY_TASK_TYPES
    )
    last_runs = []
    for tt in ordered:
        row = by_task[tt]
        last_runs.append(
            {
                "task_type": row.task_type,
                "source": row.source,
                "status": row.status,
                "started_at": (
                    row.started_at.isoformat() if row.started_at else None
                ),
                "finished_at": (
                    row.finished_at.isoformat() if row.finished_at else None
                ),
                "duration_ms": row.duration_ms,
            }
        )

    latest = (
        await db.execute(
            select(MetricSnapshot)
            .order_by(MetricSnapshot.captured_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    latest_snapshot = (
        {"captured_at": latest.captured_at.isoformat(), "payload": latest.payload or {}}
        if latest is not None
        else None
    )

    # Freshness of the hourly sampler: no snapshot at all, or one older than
    # SNAPSHOT_STALE_AFTER, means diggy_worker stopped sampling (a silent worker
    # death — the chart gap alone doesn't alert). captured_at is TIMESTAMPTZ in
    # PG (tz-aware) but can be naive under SQLite → normalize to UTC.
    snapshot_stale = True
    snapshot_age_seconds = None
    if latest is not None and latest.captured_at is not None:
        captured = latest.captured_at
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - captured
        snapshot_age_seconds = max(0, int(age.total_seconds()))
        snapshot_stale = age > SNAPSHOT_STALE_AFTER

    return {
        "last_runs": last_runs,
        "latest_snapshot": latest_snapshot,
        "snapshot_stale": snapshot_stale,
        "snapshot_age_seconds": snapshot_age_seconds,
    }


def _read_beatport_auth_status() -> dict:
    """Sync ``beatport.auth`` status (epochs already converted to ISO). Module
    level so tests can swap it; it touches Redis synchronously."""
    from beatport.auth import get_auth

    return get_auth().status()


async def _beatport_auth_status() -> dict | None:
    """Auth health off the event loop; None when it cannot be read."""
    try:
        return await run_in_threadpool(_read_beatport_auth_status)
    except Exception:
        logger.warning("Beatport auth status unavailable", exc_info=True)
        return None


async def get_beatport_health(db: AsyncSession, redis) -> dict:
    """Beatport drain health for the admin (E3 L3).

    ``auth`` = token/login state; ``calls_today`` = API calls counted today
    (UTC) against ``daily_cap``; ``last_24h`` = the drain runs of the last 24 h
    (aborted = stopped by a run-wide condition, degraded = recorded so);
    ``match_rate_7d`` = enriched / total over the 7-day finished runs (None
    without data). Redis reads fail open (null). One crawl_logs query, awaited
    on its own (never gathered on the shared session).
    """
    from models import CrawlLog
    from workers.async_http import BEATPORT_DAILY_KEY, _beatport_daily_cap

    auth = await _beatport_auth_status()

    calls_today = None
    if redis is not None:
        try:
            day = datetime.now(timezone.utc).strftime("%Y%m%d")
            raw = await redis.get(BEATPORT_DAILY_KEY.format(day=day))
            calls_today = int(raw) if raw is not None else 0
        except Exception:
            logger.warning("Beatport daily call counter unavailable", exc_info=True)

    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)
    rows = (
        await db.execute(
            select(CrawlLog.started_at, CrawlLog.status, CrawlLog.stats).where(
                CrawlLog.task_type == "enrich_beatport",
                CrawlLog.started_at >= now - timedelta(days=7),
            )
        )
    ).all()

    last_24h = {
        "runs": 0,
        "total": 0,
        "enriched": 0,
        "not_found": 0,
        "errors": 0,
        "aborted_runs": 0,
        "degraded_runs": 0,
    }
    week_total = week_enriched = 0
    for started_at, status, stats in rows:
        stats = stats if isinstance(stats, dict) else {}
        if status in ("success", "degraded"):
            week_total += _as_int(stats.get("total"))
            week_enriched += _as_int(stats.get("enriched"))
        if started_at is None:
            continue
        if started_at.tzinfo is None:  # naive under SQLite
            started_at = started_at.replace(tzinfo=timezone.utc)
        if started_at < day_ago:
            continue
        last_24h["runs"] += 1
        for key in ("total", "enriched", "not_found", "errors"):
            last_24h[key] += _as_int(stats.get(key))
        if stats.get("aborted_reason"):
            last_24h["aborted_runs"] += 1
        if status == "degraded":
            last_24h["degraded_runs"] += 1

    return {
        "auth": auth,
        "calls_today": calls_today,
        "daily_cap": _beatport_daily_cap(),
        "last_24h": last_24h,
        "match_rate_7d": (
            round(week_enriched / week_total, 4) if week_total else None
        ),
    }


async def get_monitoring_series(db: AsyncSession, redis, days: int) -> dict:
    """Backlog + throughput time-series over the last ``days`` days, cached.

    The two series aggregate up to a year of metric_snapshots/crawl_logs per
    display — worth a Redis result cache (``monitoring:series:{days}``, TTL 10
    min). Everything in the body is JSON-native (ISO strings, ints, floats,
    None), so plain ``json`` round-trips it byte-faithfully. Fail-open: any
    Redis error (get OR setex) falls back to a direct compute, never an
    exception — availability > a warm cache (pattern: similarity_service).

    DB loaders are awaited SEQUENTIALLY on the one session (never gather).
    """
    cache_key = f"{_SERIES_CACHE_PREFIX}:{days}"
    if redis is not None:
        try:
            raw = await redis.get(cache_key)
        except Exception as exc:  # fail-open: Redis down → recompute
            logger.warning(
                "monitoring series cache read skipped (Redis unavailable): %s", exc
            )
            raw = None
        if raw:
            try:
                return json.loads(raw)
            except Exception:  # corrupt/legacy payload → recompute
                pass

    since = datetime.now(timezone.utc) - timedelta(days=days)
    body = {
        "backlog_series": await get_backlog_series(db, since),
        "throughput_series": await get_throughput_series(db, since),
    }

    if redis is not None:
        try:
            await redis.setex(cache_key, _SERIES_CACHE_TTL, json.dumps(body))
        except Exception as exc:  # fail-open
            logger.warning(
                "monitoring series cache write skipped (Redis unavailable): %s", exc
            )
    return body


async def get_backlog_counters(db: AsyncSession, redis) -> dict:
    """Aggregated backlog counters for the admin dashboard.

    Half is read from the latest hourly ``metric_snapshots`` payload (already
    computed by snapshot_backlogs); the rest are live COUNTs. The snapshot read
    is delegated to :func:`get_latest_snapshot`. Admin aggregate: no
    catalog_visible.

    Read-only aggregation; DB loaders awaited SEQUENTIALLY on the one session
    (never asyncio.gather on a shared AsyncSession).
    """
    from models import (
        Artist,
        ArtistFlag,
        CatalogArtist,
        CatalogEntry,
        ChannelLinkProposal,
        GenreMapping,
        PlaylistCandidate,
        SetArtist,
        SetFlag,
        SetFlagStatus,
        WatchedEntity,
        bpm_analysis_candidate_filter,
    )

    # ── From the latest snapshot payload (defensive .get, tolerates a partial or
    # absent payload — every missing key collapses to 0 / None). ──
    snap = await get_latest_snapshot(db)
    captured_at = snap["captured_at"] if snap else None
    payload = (snap or {}).get("payload", {}) or {}
    enrich = payload.get("enrich", {}) or {}
    artists_p = payload.get("artists", {}) or {}
    sets_p = payload.get("sets", {}) or {}

    def _enrich(source: str) -> dict:
        d = enrich.get(source, {}) or {}
        return {
            "pending": (d.get("never_tried") or 0) + (d.get("due_retry") or 0),
            "total_missing": d.get("total_missing") or 0,
            "abandoned": d.get("abandoned") or 0,
        }

    # ── Live COUNTs — awaited SEQUENTIALLY on the one session (never gather). ──
    flags_pending = (
        await db.execute(
            select(func.count(SetFlag.id)).where(
                SetFlag.status == SetFlagStatus.pending  # ENUM column → enum member
            )
        )
    ).scalar_one()

    artist_flags_pending = (
        await db.execute(
            select(func.count(ArtistFlag.id)).where(
                ArtistFlag.status == "pending"  # String column → string
            )
        )
    ).scalar_one()

    mappings_unmapped = (
        await db.execute(
            select(func.count(GenreMapping.id)).where(GenreMapping.node_id.is_(None))
        )
    ).scalar_one()

    # Same predicate as genres_unclassified_count (no genre assigned).
    unclassified = (
        await db.execute(
            select(func.count(CatalogEntry.id)).where(
                func.coalesce(func.array_length(CatalogEntry.genres, 1), 0) == 0
            )
        )
    ).scalar_one()

    # Candidats à l'analyse BPM (E2.c) — même prédicat partagé que la tâche
    # nocturne (source unique bpm_analysis_candidate_filter) : preview mais pas de
    # BPM, deezer_id réel, jamais analysé. Renvoi neutre vers le monitoring.
    bpm_missing = (
        await db.execute(
            select(func.count(CatalogEntry.id)).where(
                *bpm_analysis_candidate_filter()
            )
        )
    ).scalar_one()

    # Coarse v1 heuristic: a playlist never crawled or last crawled > 1 day ago.
    # Deliberately ignores the weekly/monthly cadence tiers of _crawl_decision
    # (tasks/radar.py) — those depend on per-row stability age and cannot be
    # expressed as one cheap SQL count; this over-counts the slower tiers.
    day_ago = datetime.now(timezone.utc) - timedelta(days=1)
    playlists_due = (
        await db.execute(
            select(func.count(WatchedEntity.id)).where(
                or_(
                    WatchedEntity.last_crawled_at.is_(None),
                    WatchedEntity.last_crawled_at < day_ago,
                )
            )
        )
    ).scalar_one()

    # to_link = même filtre que le panneau list_artists no_deezer (délié ET
    # rattaché) — exclut les orphelins morts, sinon la carte sur-compte vs le panneau.
    attached = or_(
        select(CatalogArtist.artist_id)
        .where(CatalogArtist.artist_id == Artist.id)
        .exists(),
        select(SetArtist.artist_id)
        .where(SetArtist.artist_id == Artist.id)
        .exists(),
    )
    to_link = (
        await db.execute(
            select(func.count(Artist.id)).where(Artist.deezer_id.is_(None), attached)
        )
    ).scalar_one()

    # Discovered editorial playlists awaiting an admin decision (C15.0).
    playlist_candidates_pending = (
        await db.execute(
            select(func.count(PlaylistCandidate.id)).where(
                PlaylistCandidate.state == "candidate"  # String column → string
            )
        )
    ).scalar_one()

    # Channel link proposals awaiting an admin decision (C14.d).
    channel_proposals_pending = (
        await db.execute(
            select(func.count(ChannelLinkProposal.id)).where(
                ChannelLinkProposal.state == "pending"
            )
        )
    ).scalar_one()

    # DLQ is a Redis LIST → LLEN. Fail-open like every other Redis read.
    try:
        dlq = await redis.llen(DLQ_KEY)
    except Exception:
        dlq = None

    return {
        "captured_at": captured_at,
        "beatport": _enrich("beatport"),
        "deezer": _enrich("deezer"),
        "artists": {
            "to_link": to_link,
            "no_artwork": artists_p.get("backlog_artwork") or 0,
        },
        "sets": {
            "recrawl": sets_p.get("recrawl_backlog") or 0,
            "flags_pending": flags_pending,
        },
        "artist_flags": {"pending": artist_flags_pending},
        "genres": {
            "unclassified": unclassified,
            "mappings_unmapped": mappings_unmapped,
        },
        "catalog": {"bpm_missing": bpm_missing},
        "crawl": {"playlists_due": playlists_due, "dlq": dlq},
        "playlists": {"candidates_pending": playlist_candidates_pending},
        "channels": {"proposals_pending": channel_proposals_pending},
    }


def _parse_dlq_entry(raw) -> dict:
    """One DLQ list element → an entry dict. An element that is not a JSON object
    (corrupt, legacy, foreign writer) is returned as ``{"raw": <string>}`` so a
    single bad entry never fails the whole page."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = None
    if not isinstance(data, dict):
        return {"raw": raw if isinstance(raw, str) else str(raw)}
    return {
        "task_id": data.get("task_id"),
        "task_name": data.get("task_name"),
        "args": data.get("args"),
        "kwargs": data.get("kwargs"),
        "exception": data.get("exception"),
        "failed_at": data.get("failed_at"),
    }


async def get_dlq_entries(redis, page: int, page_size: int) -> dict:
    """Paginated read of the dead-letter queue, newest first (list order).

    ``total`` = LLEN, ``items`` = LRANGE of the page window. Fail-open: any Redis
    error (unreachable, timeout) returns ``{available: False, total: None,
    items: []}`` instead of raising — the admin page degrades, never 500s.
    """
    start = (page - 1) * page_size
    try:
        total = await redis.llen(DLQ_KEY)
        raw_items = await redis.lrange(DLQ_KEY, start, start + page_size - 1)
    except Exception as exc:  # fail-open
        logger.warning("DLQ read skipped (Redis unavailable): %s", exc)
        return {"available": False, "total": None, "items": []}
    return {
        "available": True,
        "total": total,
        "items": [_parse_dlq_entry(r) for r in raw_items],
    }


async def clear_dlq(redis) -> int:
    """Empty the dead-letter queue and return the number of entries removed.

    LLEN + DEL run in one MULTI/EXEC transaction so an entry pushed concurrently
    is either counted and deleted, or left for the next read — never deleted
    uncounted. Raises the builtin ``ConnectionError`` when Redis is unreachable
    (the router turns it into a 503); the router audits and commits.
    """
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.llen(DLQ_KEY)
            pipe.delete(DLQ_KEY)
            cleared, _ = await pipe.execute()
    except Exception as exc:
        logger.warning("DLQ clear failed (Redis unavailable): %s", exc)
        raise ConnectionError("Redis unavailable") from exc
    return int(cleared or 0)


async def get_audit_log(db: AsyncSession, page: int, per_page: int) -> dict:
    """Paginated admin audit-log entries, newest first.

    Reads ``admin_audit_log`` (written by the destructive admin actions) with the
    author's email resolved via a LEFT JOIN on ``users`` — ``user_email`` is None
    when the author row was deleted (the FK is ``ON DELETE SET NULL``). Ordered
    ``created_at DESC`` with an ``id DESC`` tie-break (created_at is not unique).

    Read-only aggregation; awaited SEQUENTIALLY on the one session.
    """
    from models import AdminAuditLog, User

    total = (
        await db.execute(select(func.count(AdminAuditLog.id)))
    ).scalar_one()

    rows = (
        await db.execute(
            select(AdminAuditLog, User.email)
            .outerjoin(User, AdminAuditLog.user_id == User.id)
            .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
    ).all()

    items = [
        {
            "id": log.id,
            "user_id": log.user_id,
            "user_email": email,
            "action": log.action,
            "target_type": log.target_type,
            "target_id": log.target_id,
            "details": log.details,
            "created_at": log.created_at,
        }
        for log, email in rows
    ]
    return {"total": total, "items": items}
