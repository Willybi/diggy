"""Celery task: daily ingestion of the Beatport editorial charts (C15, lot 3).

Captures two Beatport trend signals into ``editorial_chart_entries`` (read only
by the trend computation, later lot):

  * ``top100`` — the Top 100 sales of each relevant genre
    (``/catalog/genres/{id}/top/100/``), one snapshot per UTC day
    (``chart_date`` = capture day, ``chart_external_id`` = genre id);
  * ``dj_chart`` — the charts published by DJs (``/catalog/charts/``, ALWAYS
    filtered by genre AND publication window — unfiltered the listing holds
    ~10 000 charts), then each chart's tracks
    (``/catalog/charts/{id}/tracks/``; ``chart_date`` = publication day).

The relevant genres come from ``beatport_curation.relevant_beatport_genres``
(lot 2, Redis-cached genre list, capped by ``BEATPORT_CHARTS_MAX_GENRES`` — set
it to 0 to make the task a no-op without any Beatport call).

DJ charts window: published between ``BEATPORT_CHARTS_MAX_AGE_DAYS`` days ago
and yesterday (UTC), newest first, at most ``BEATPORT_CHARTS_MAX_PER_RUN`` charts
per run. A chart already stored is skipped without reading its tracks, so the
overlapping window only re-reads the listings (it catches a chart missed by a
cut run, never pays twice for its tracks).

Every title is attached to the catalog (``bulk_get_or_create_catalog`` on
``beatport_curation.track_to_source_track``), then its payload is stamped onto
the catalog row (``stamp_beatport_payload``, ISRC-guarded — invariant #4). The
chart rows are an idempotent upsert (ON CONFLICT DO NOTHING on the unique key),
committed per chart BEFORE the stamps, so a failed stamp never costs the chart.

Skeleton mirrors ``tasks/playlists.py``: Redis single-instance lock in the
wrapper (SET NX EX + conditional release), ``CrawlLogger``, an AV9 internal
monotonic deadline checked before each genre and each chart (module ``time`` so
tests can fake it), the E3 silent-failure check at the end of the run, and
deliberately NO ``autoretry_for=(Exception,)``. Every call goes through
``HttpPool.beatport_api_get`` via ``beatport_curation.run_beatport`` with NO
reserve (the editorial reads keep the whole daily cap); a ``BeatportStopError``
(daily cap, 429, no token) stops the run cleanly like a deadline (stat
``beatport_stop``, committed work kept). A 404 on a genre's Top 100 skips that
genre (stat ``top100_not_found``).

Retention: rows whose ``chart_date`` is older than
``EDITORIAL_CHARTS_RETENTION_DAYS`` (120) are deleted at the end of the run.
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

# Soft/hard limits + lock TTL, shared by the decorator AND the deadline guard
# (AV9 — never read task.soft_time_limit at runtime). A run is ~200 calls at the
# shared ~0.66 req/s Beatport window (~5 min, ~10 min when the hourly drain
# competes for the window); the limits leave a wide margin. TTL strictly above
# the hard limit.
BEATPORT_CHARTS_SOFT_TIME_LIMIT = 1800
BEATPORT_CHARTS_TIME_LIMIT = 2100
BEATPORT_CHARTS_LOCK_TTL = 2700

# AV9 margin: the worst unit (one chart = 1 tracks call + DB + stamps) is a few
# seconds; 120 s covers it with room.
BEATPORT_CHARTS_DEADLINE_MARGIN = int(
    os.environ.get("BEATPORT_CHARTS_DEADLINE_MARGIN", "120")
)

TASK_TYPE = "ingest_beatport_charts"
SOURCE = "beatport"
KIND_TOP100 = "top100"
KIND_DJ_CHART = "dj_chart"

TOP100_PATH = "/catalog/genres/{genre_id}/top/100/"
CHARTS_PATH = "/catalog/charts/"
CHART_TRACKS_PATH = "/catalog/charts/{chart_id}/tracks/"
# Listing pages read per genre (100 charts/page): a few days of one genre's
# charts fit in one page; the cap only guards a runaway ``next``.
CHARTS_LISTING_MAX_PAGES = 5

DEFAULT_MAX_CHARTS_PER_RUN = 150
DEFAULT_CHARTS_MAX_AGE_DAYS = 3
DEFAULT_RETENTION_DAYS = 120


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(int(os.environ.get(name, str(default))), minimum)
    except ValueError:
        return default


def _max_charts_per_run() -> int:
    return _env_int("BEATPORT_CHARTS_MAX_PER_RUN", DEFAULT_MAX_CHARTS_PER_RUN)


def _charts_max_age_days() -> int:
    return _env_int("BEATPORT_CHARTS_MAX_AGE_DAYS", DEFAULT_CHARTS_MAX_AGE_DAYS, 1)


def _retention_days() -> int:
    return _env_int("EDITORIAL_CHARTS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS, 1)


@celery_app.task(
    name="workers.tasks.ingest_beatport_charts",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,): SoftTimeLimitExceeded IS an
    # Exception. The lock + per-chart commits + the deadline guard bound the run.
    soft_time_limit=BEATPORT_CHARTS_SOFT_TIME_LIMIT,
    time_limit=BEATPORT_CHARTS_TIME_LIMIT,
)
@cron_monitored(
    "workers.tasks.ingest_beatport_charts", time_limit=BEATPORT_CHARTS_TIME_LIMIT
)
def ingest_beatport_charts(self):
    """Daily: Beatport Top 100 per genre + recent DJ charts → editorial_chart_entries.

    Single-instance: a Redis lock skips the run if another one is still in flight.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:ingest_beatport_charts"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=BEATPORT_CHARTS_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "ingest_beatport_charts already running (task %s), skipping", holder
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_ingest_beatport_charts(self, r)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_ingest_beatport_charts(task, redis_client=None):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger, silent_failure_reason
    from workers.db import get_engine

    engine = get_engine()
    deadline = (
        time.monotonic()
        + BEATPORT_CHARTS_SOFT_TIME_LIMIT
        - BEATPORT_CHARTS_DEADLINE_MARGIN
    )

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session, task_type=TASK_TYPE, celery_task_id=task.request.id
        ) as clog:
            stats = _new_stats()
            with Session(engine) as session:
                try:
                    _ingest(
                        session, stats, deadline=deadline, redis_client=redis_client
                    )
                except (SoftTimeLimitExceeded, asyncio.CancelledError):
                    # The signal reached the task despite the deadline guard (or
                    # came out of asyncio.run as a CancelledError): every chart is
                    # already committed. Drop the in-flight one, return normally.
                    session.rollback()
                    logger.warning(
                        "ingest_beatport_charts: cut by soft time limit "
                        "(committed work kept)"
                    )
                    stats["status"] = "interrupted"
                _purge_old_rows(session, stats)
            clog.set_stats(stats)
            reason = silent_failure_reason(
                stats,
                total=stats["top100_genres"] + stats["charts"],
                errors=stats["errors"],
            )
            if reason:
                clog.mark_degraded(reason)

    return stats


def _new_stats() -> dict:
    return {
        "genres": 0,
        "top100_genres": 0,
        "top100_rows": 0,
        "top100_not_found": 0,
        "charts_listed": 0,
        "charts_known": 0,
        "charts": 0,
        "chart_rows": 0,
        "catalog_created": 0,
        "stamped": 0,
        "beatport_stop": False,
        "deadline_hit": False,
        "errors": 0,
        "purged": 0,
    }


class _DeadlineHit(Exception):
    """Internal control flow: the AV9 deadline was reached, stop the run."""


def _check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise _DeadlineHit()


def _soft_limit_types():
    """Signals that must never be swallowed by a per-unit ``except Exception``."""
    from celery.exceptions import SoftTimeLimitExceeded

    return (SoftTimeLimitExceeded, asyncio.CancelledError)


def _ingest(session, stats, *, deadline, redis_client=None, now=None):
    """Core of the run (no lock, no CrawlLogger): genres → Top 100 → DJ charts."""
    from workers import beatport_curation as bc
    from workers.async_http import BeatportStopError

    now = now or datetime.now(timezone.utc)
    try:
        genres = bc.relevant_beatport_genres(session, redis_client=redis_client)
        stats["genres"] = len(genres)
        if genres:
            bc.run_beatport(
                lambda pool: _ingest_async(pool, session, stats, genres, deadline, now)
            )
    except BeatportStopError as e:
        session.rollback()
        stats["beatport_stop"] = True
        logger.warning(
            "ingest_beatport_charts: Beatport unavailable (%s), run stopped "
            "(committed work kept)",
            getattr(e, "reason", e),
        )
    except _DeadlineHit:
        session.rollback()
        stats["deadline_hit"] = True
        logger.warning(
            "ingest_beatport_charts hit internal deadline (soft %ds - margin %ds); "
            "stopping (committed work kept)",
            BEATPORT_CHARTS_SOFT_TIME_LIMIT,
            BEATPORT_CHARTS_DEADLINE_MARGIN,
        )
    except _soft_limit_types():
        raise
    except Exception:
        # Genre list / unexpected failure outside a chart unit: committed work
        # is kept, the run is counted in error (never a task crash).
        session.rollback()
        stats["errors"] += 1
        logger.exception("ingest_beatport_charts: run aborted")
    logger.info("ingest_beatport_charts: %s", stats)
    return stats


async def _ingest_async(pool, session, stats, genres, deadline, now):
    """Network reads (one pool, one run-wide stop state) interleaved with the
    sync per-chart writes. Top 100 pass first (the main signal), DJ charts next."""
    today = now.date()
    for genre_id, genre_name in genres:
        _check_deadline(deadline)
        await _top100_genre(pool, session, stats, genre_id, genre_name, today, now)
    await _dj_charts_pass(pool, session, stats, genres, deadline, today, now)


def _is_stop(exc) -> bool:
    from workers.async_http import BeatportStopError

    return isinstance(exc, BeatportStopError)


async def _top100_genre(pool, session, stats, genre_id, genre_name, today, now):
    from workers import beatport_curation as bc
    from workers.async_http import BeatportHTTPError

    stats["top100_genres"] += 1
    try:
        items = await bc.paginate(
            pool,
            TOP100_PATH.format(genre_id=genre_id),
            max_pages=1,
            strict=False,
        )
    except Exception as e:
        if _is_stop(e) or isinstance(e, _soft_limit_types()):
            raise
        if isinstance(e, BeatportHTTPError) and e.status_code == 404:
            stats["top100_not_found"] += 1
            logger.info(
                "ingest_beatport_charts: no Top 100 for genre %s (404), skipped",
                genre_id,
            )
            return
        stats["errors"] += 1
        logger.warning(
            "ingest_beatport_charts: Top 100 of genre %s failed (%s)", genre_id, e
        )
        return
    tracks = parse_chart_tracks(items)
    stats["top100_rows"] += _persist_chart(
        session,
        stats,
        kind=KIND_TOP100,
        chart_external_id=str(genre_id),
        chart_title=None,
        genre_name=genre_name,
        chart_date=today,
        tracks=tracks,
        track_count=len(tracks),
        now=now,
    )


async def _dj_charts_pass(pool, session, stats, genres, deadline, today, now):
    from workers import beatport_curation as bc

    end = today - timedelta(days=1)
    start = end - timedelta(days=_charts_max_age_days() - 1)
    window = f"{start.isoformat()}:{end.isoformat()}"

    listed: dict[str, dict] = {}
    for genre_id, genre_name in genres:
        _check_deadline(deadline)
        try:
            items = await bc.paginate(
                pool,
                CHARTS_PATH,
                {"publish_date": window, "genre_id": genre_id},
                max_pages=CHARTS_LISTING_MAX_PAGES,
                strict=False,
            )
        except Exception as e:
            if _is_stop(e) or isinstance(e, _soft_limit_types()):
                raise
            stats["errors"] += 1
            logger.warning(
                "ingest_beatport_charts: chart listing of genre %s failed (%s)",
                genre_id,
                e,
            )
            continue
        for chart in parse_chart_listing(items):
            # A chart can carry several genres: kept once (first genre listing).
            listed.setdefault(chart["id"], {**chart, "genre_name": genre_name})
    stats["charts_listed"] = len(listed)

    known = _known_chart_ids(session, list(listed))
    stats["charts_known"] = len(known)
    todo = sorted(
        (c for cid, c in listed.items() if cid not in known),
        key=lambda c: c["published_at"],
        reverse=True,
    )[: _max_charts_per_run()]

    for chart in todo:
        _check_deadline(deadline)
        stats["charts"] += 1
        try:
            items = await bc.paginate(
                pool, CHART_TRACKS_PATH.format(chart_id=chart["id"]), strict=False
            )
        except Exception as e:
            if _is_stop(e) or isinstance(e, _soft_limit_types()):
                raise
            stats["errors"] += 1
            logger.warning(
                "ingest_beatport_charts: tracks of chart %s failed (%s)",
                chart["id"],
                e,
            )
            continue
        tracks = parse_chart_tracks(items)
        stats["chart_rows"] += _persist_chart(
            session,
            stats,
            kind=KIND_DJ_CHART,
            chart_external_id=chart["id"],
            chart_title=chart["name"],
            genre_name=chart["genre_name"],
            chart_date=chart["published_at"].date(),
            tracks=tracks,
            track_count=chart["track_count"] or len(tracks),
            now=now,
        )


# ──────────────────────────────────────────────────────────────
# Parsing (pure, defensive)
# ──────────────────────────────────────────────────────────────


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_chart_tracks(items) -> list[tuple[dict, int]]:
    """``(raw_track, position)`` of a chart's items, in chart order.

    Items may be enveloped (``{"position", "track": {...}}``) or bare tracks.
    The envelope's ``position`` wins, else the 1-based rank among the usable
    items. Items without a usable track id are dropped; a track listed twice
    is kept once (first occurrence — one row per title and chart).
    """
    from workers import beatport_curation as bc

    out: list[tuple[dict, int]] = []
    seen: set[str] = set()
    for item in items or []:
        raw = bc.unwrap_track_item(item)
        if raw is None:
            continue
        tid = str(raw["id"])
        if tid in seen:
            continue
        seen.add(tid)
        position = None
        if isinstance(item, dict) and isinstance(item.get("track"), dict):
            position = _as_int(item.get("position"))
        out.append((raw, position if position is not None else len(out) + 1))
    return out


def _parse_publish_datetime(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.combine(date.fromisoformat(text[:10]), datetime.min.time())
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_chart_listing(items) -> list[dict]:
    """Usable charts of a ``/catalog/charts/`` page:
    ``{"id": str, "name", "published_at": aware datetime, "track_count"}``.

    Charts without an id or a parseable ``publish_date`` are dropped. The
    publication DAY (``published_at.date()``) is the publisher-local date
    carried by the ISO string, the one Beatport filters ``publish_date`` on.
    """
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        if cid in (None, ""):
            continue
        published_at = _parse_publish_datetime(item.get("publish_date"))
        if published_at is None:
            continue
        name = (item.get("name") or "").strip() or None
        out.append(
            {
                "id": str(cid),
                "name": name[:255] if name else None,
                "published_at": published_at,
                "track_count": _as_int(item.get("track_count")),
            }
        )
    return out


# ──────────────────────────────────────────────────────────────
# Writes
# ──────────────────────────────────────────────────────────────


def _known_chart_ids(session, chart_ids: list[str]) -> set[str]:
    """DJ charts already stored (their tracks are never re-read)."""
    from models import EditorialChartEntry
    from sqlalchemy import select

    if not chart_ids:
        return set()
    rows = session.execute(
        select(EditorialChartEntry.chart_external_id)
        .where(
            EditorialChartEntry.source == SOURCE,
            EditorialChartEntry.kind == KIND_DJ_CHART,
            EditorialChartEntry.chart_external_id.in_(chart_ids),
        )
        .distinct()
    ).scalars()
    return set(rows)


def _insert_ignore(session, rows: list[dict]) -> int:
    """INSERT … ON CONFLICT DO NOTHING on the unique key; returns rows inserted."""
    from models import EditorialChartEntry

    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:  # SQLite (test harness)
        from sqlalchemy.dialects.sqlite import insert

    stmt = (
        insert(EditorialChartEntry)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=[
                "source",
                "kind",
                "chart_external_id",
                "chart_date",
                "external_track_id",
            ]
        )
    )
    result = session.execute(stmt)
    return max(result.rowcount or 0, 0)


def _persist_chart(
    session,
    stats,
    *,
    kind,
    chart_external_id,
    chart_title,
    genre_name,
    chart_date,
    tracks,
    track_count,
    now,
) -> int:
    """Attach a chart's titles to the catalog, upsert its rows, stamp the payloads.

    Returns the number of chart rows inserted. A failure costs this chart only
    (rolled back, ``errors += 1``); Beatport stops / deadline / soft limit are
    never raised from here (no network).
    """
    from sqlalchemy import func, select

    sys.path.insert(0, "/app")
    from models import CatalogEntry
    from utils import make_normalized_key
    from workers import beatport_curation as bc
    from workers.db import bulk_get_or_create_catalog
    from workers.tasks.catalog import _commit_batch_or_discard

    if not tracks:
        return 0
    label = f"ingest_beatport_charts[{kind}:{chart_external_id}]"
    try:
        sources = [(bc.track_to_source_track(raw), raw, pos) for raw, pos in tracks]
        max_id_before = session.scalar(select(func.max(CatalogEntry.id))) or 0
        catalog_map = bulk_get_or_create_catalog(
            session,
            [
                {
                    "title": st.title,
                    "artist": st.artist,
                    "isrc": st.isrc,
                    "duration_ms": st.duration_ms,
                }
                for st, _raw, _pos in sources
            ],
        )
        rows = []
        payloads: dict[int, dict] = {}
        for st, raw, pos in sources:
            entry = catalog_map.get(make_normalized_key(st.title, st.artist))
            catalog_id = entry.id if entry is not None else None
            if catalog_id is not None:
                payloads.setdefault(catalog_id, raw)
            rows.append(
                {
                    "source": SOURCE,
                    "kind": kind,
                    "chart_external_id": str(chart_external_id)[:64],
                    "chart_title": chart_title,
                    "genre_name": (genre_name or None) and genre_name[:100],
                    "chart_date": chart_date,
                    "position": pos,
                    "external_track_id": st.external_id[:64],
                    "isrc": (st.isrc or None) and st.isrc[:20],
                    "catalog_id": catalog_id,
                    "track_count": track_count,
                    "captured_at": now,
                }
            )
        created = sum(1 for cid in payloads if cid > max_id_before)
        inserted = _insert_ignore(session, rows)
    except _soft_limit_types():
        raise
    except Exception:
        session.rollback()
        stats["errors"] += 1
        logger.warning("%s: catalog attach / upsert failed", label, exc_info=True)
        return 0
    if not _commit_batch_or_discard(session, label=label, batch_len=len(rows)):
        stats["errors"] += 1
        return 0
    stats["catalog_created"] += created
    stats["stamped"] += _stamp_payloads(session, payloads, label)
    return inserted


def _stamp_payloads(session, payloads: dict[int, dict], label: str) -> int:
    """Stamp the Beatport payloads on their (committed) catalog rows.

    Runs after the chart rows are committed, so a failed stamp never costs the
    chart: the row stays un-stamped and the hourly drain picks it up.
    """
    from models import CatalogEntry
    from sqlalchemy import select
    from sqlalchemy.orm.exc import ObjectDeletedError
    from workers import beatport_curation as bc
    from workers.tasks.catalog import _commit_batch_or_discard

    if not payloads:
        return 0
    stamped = 0
    entries = (
        session.execute(select(CatalogEntry).where(CatalogEntry.id.in_(list(payloads))))
        .scalars()
        .all()
    )
    for entry in entries:
        # A merge earlier in this loop may have deleted this row.
        try:
            entry_id = entry.id
        except ObjectDeletedError:
            continue
        try:
            if bc.stamp_beatport_payload(session, entry, payloads[entry_id]):
                stamped += 1
        except _soft_limit_types():
            raise
        except Exception:
            logger.warning(
                "%s: Beatport payload stamp failed for catalog %s",
                label,
                entry_id,
                exc_info=True,
            )
    if not _commit_batch_or_discard(
        session, label=f"{label} beatport stamp", batch_len=len(entries)
    ):
        return 0
    return stamped


def _purge_old_rows(session, stats, *, today=None) -> None:
    """Retention: delete rows older than ``EDITORIAL_CHARTS_RETENTION_DAYS``.

    Its own commit; a failure is logged, never a task failure.
    """
    from models import EditorialChartEntry
    from sqlalchemy import delete

    today = today or datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=_retention_days())
    try:
        result = session.execute(
            delete(EditorialChartEntry).where(EditorialChartEntry.chart_date < cutoff)
        )
        session.commit()
        stats["purged"] = max(result.rowcount or 0, 0)
    except Exception:
        session.rollback()
        logger.warning("ingest_beatport_charts: retention purge failed", exc_info=True)
