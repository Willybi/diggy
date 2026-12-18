"""Celery task: hourly time-series snapshot of enrichment/crawl backlog sizes.

The throughput / error / duration history already lives in ``crawl_logs`` (every
run writes its stats there). The one thing it cannot give is the *size* of each
backlog sampled over time — that is what this task adds, as a single
``metric_snapshots`` row per run.
"""

import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# Artist deezer_id sentinel for "confirmed absent from Deezer" — a non-NULL
# value, so it never falls into the id-missing (link) backlog on its own.
_ARTIST_NOT_FOUND = "NOT_FOUND"

# coalesce sentinel to sort a NULL catalog_artists.position last without the
# NULLS LAST token (SQLite historically rejects it in a subquery ORDER BY).
# The service-side twin was removed with get_integrity_counters (L3) — this
# hourly snapshot is now the only place the X4 integrity counters are computed.
_NULL_POSITION_LAST = 2_147_483_647

# Retention window (AV3) for the append-only time-series tables purged by this
# task: metric_snapshots + crawl_logs grow one row per run forever. ~13 months
# keeps a full year of history plus a month of slack for year-over-year reads.
RETENTION_DAYS = 396

# Stale "running" crawl_logs reaper (AV12 follow-up). A worker SIGKILLed mid-run
# (OOM, deploy) never reaches CrawlLogger.__exit__, so its row stays "running"
# forever — inflating the admin "running" counter and hiding the kill as a
# non-terminal state. Any "running" row older than the longest possible live run
# (max task time_limit = 9000s = 2.5h) is definitively dead, so it is reaped to
# a terminal "error". 4h leaves comfortable margin above that 2.5h ceiling.
CRAWL_LOG_REAP_AGE_HOURS = int(os.environ.get("CRAWL_LOG_REAP_AGE_HOURS", "4"))

# C12 (L8) — priority band that marks a catalog row as "live-flux" (a freshly
# crawled live set, stamped enrich_priority = FLUX_PRIORITY = 100 by
# tasks/sets.py). Redefined locally (same C12_FLUX_PRIORITY env default 100) on
# purpose: importing workers.tasks.sets just to read one int would drag in its
# whole celery/asyncio/importer surface. Kept in sync with tasks.sets.FLUX_PRIORITY
# by reading the same env var. A row with enrich_priority NULL coalesces to
# PRIORITY_BASELINE (75 < 100) → correctly NOT flux.
FLUX_BAND = int(os.environ.get("C12_FLUX_PRIORITY", "100"))

# AV14 (triage Sentry 2026-11-13, DIGGY-APP-1V/1T) — the integrity + coverage
# blocks scan the WHOLE catalog (>1M rows: a catalog ⋈ catalog_artists ⋈ artists
# join numbered by row_number() for the divergence pair — join-then-window; an
# 8-flag GROUP BY whose embedding/artist_link flags are uncorrelated IN
# sub-selects for coverage) and grow linearly with it. Rewritten 2026-12-04 from
# a per-row correlated subquery / 2 per-row EXISTS: 13.4 s -> 2.6 s and
# 4.8 s -> 2.7 s measured in prod. Both are read from the LATEST snapshot only (no
# time-series), and move slowly, so they are recomputed every N hours and
# carried forward verbatim in between. 0 or 1 = recompute on every run.
HEAVY_METRICS_INTERVAL_HOURS = int(
    os.environ.get("SNAPSHOT_HEAVY_INTERVAL_HOURS", "6")
)
# The hourly beat fires at :30 sharp but heavy_computed_at is stamped DURING the
# previous run, so a strict `elapsed >= N h` would skip one extra run each cycle
# (same pitfall as CADENCE_SLACK_DAYS in tasks/radar.py + tasks/sets.py).
_HEAVY_SLACK = timedelta(minutes=10)


def _carry_forward_heavy(session, snapshot_model, now):
    """Return (integrity, coverage, genres, heavy_computed_at) to reuse, or None.

    None (= recompute) when the interval is disabled, there is no previous
    snapshot, it predates AV14 (no heavy_computed_at / blocks missing or
    malformed), or its heavy metrics are older than the interval. ``genres``
    (C16 L7) is None when the previous snapshot predates it or carries a
    malformed one: the caller then computes that block alone and keeps the
    other carried values.
    """
    from sqlalchemy import select

    if HEAVY_METRICS_INTERVAL_HOURS <= 1:
        return None
    prev = session.execute(
        select(snapshot_model.payload)
        .order_by(snapshot_model.captured_at.desc(), snapshot_model.id.desc())
        .limit(1)
    ).scalar()
    if not isinstance(prev, dict):
        return None
    integrity = prev.get("integrity")
    coverage = prev.get("coverage")
    stamp = prev.get("heavy_computed_at")
    if not (isinstance(integrity, dict) and isinstance(coverage, dict) and stamp):
        return None
    try:
        computed_at = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if computed_at.tzinfo is None:
        computed_at = computed_at.replace(tzinfo=timezone.utc)
    if now - computed_at >= timedelta(hours=HEAVY_METRICS_INTERVAL_HOURS) - _HEAVY_SLACK:
        return None
    genres = prev.get("genres")
    if not isinstance(genres, dict):
        genres = None
    return integrity, coverage, genres, stamp

# Sentry Cron monitor for this hourly heartbeat. If the check-in stops arriving
# — i.e. the celery-queue worker (diggy_worker) died and stopped sampling, as
# happened 2026-08-10→14 when a wedged worker left a ~90 h hole in
# metric_snapshots with NO alert — Sentry raises a "missed check-in" issue.
# Self-upserting via monitor_config; a no-op when SENTRY_DSN is unset (guarded)
# and in tests (which call _run_snapshot_backlogs directly).
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
_SENTRY_MONITOR_SLUG = "snapshot-backlogs"
_SENTRY_MONITOR_CONFIG = {
    "schedule": {"type": "crontab", "value": "30 * * * *"},
    "checkin_margin": 10,  # minutes late tolerated before "missed"
    "max_runtime": 10,  # minutes before "timed out"
    "timezone": "Etc/UTC",
    "failure_issue_threshold": 1,
    "recovery_threshold": 1,
}


# ── E3 L3 — "dead in silence" drain alerts ──────────────────────────────────
# The Beatport drain ran 26 days at 0 enriched, every run "success", and nothing
# fired. Three detections run at the end of each snapshot, each in its own
# try/except AFTER the snapshot commit (an alert failure never costs the
# snapshot, the purge or the reaper). They are signals only — nothing is
# throttled or rescheduled.

# "Useful result" counters per drain: a run whose useful counters are all 0 did
# no real work even if it never raised. not_found / low_conf / no_preview ARE
# useful: they are verdicts the drain reached. Errors and skipped are not.
# Deezer's not_found is derived by the runner since E3 L3 (absent from older
# rows, where .get() → 0).
DRAIN_USEFUL_KEYS = {
    "enrich_beatport": ("enriched", "not_found", "merged"),
    "enrich_catalog": ("enriched", "merged", "not_found"),
    "analyze_bpm": ("estimated", "low_conf", "no_preview"),
}
# Every counter that can make up a run's total, for rows that predate a `total`
# key (Deezer before E3 L3): the total is then their sum.
_TOTAL_FALLBACK_KEYS = (
    "enriched", "not_found", "merged", "errors", "skipped",
    "estimated", "low_conf", "no_preview",
)
EMPTY_RUNS_THRESHOLD = 3
# Runs paused by the Beatport daily call cap are a deliberate guard, not a
# failure: a run capped from its first call has total > 0 and 0 useful result,
# so they are skipped (neither counted nor breaking a streak). The query reads
# this many recent runs to still find EMPTY_RUNS_THRESHOLD uncapped ones after a
# capped stretch (≤24 hourly runs/day). Same value as
# tasks.catalog.DAILY_CAP_ABORT_REASON, redefined to avoid importing that module.
_DAILY_CAP_ABORT_REASON = "daily_cap"
_EMPTY_RUNS_SCAN_LIMIT = 60
# Runs that reached their end and wrote stats ("error" rows carry partial or no
# stats, they are Sentry-reported on their own).
_FINISHED_STATUSES = ("success", "degraded")

# Match-rate drift: last 24 h enriched/total vs the 7 days before.
DRIFT_MIN_TOTAL_24H = 500
DRIFT_RATIO = 0.5

# Rising backlog: never_tried sampled ~J-3, J-2, J-1 and now (±1 h).
BACKLOG_RISING_TOLERANCE = timedelta(hours=1)

# Anti-spam: a given alert fires at most once per 6 h.
ALERT_DEDUP_SECONDS = 6 * 3600
_ALERT_KEY_PREFIX = "alert:sent:"


def _as_count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _run_total(stats: dict) -> int:
    """The run's ``total`` stat, else the sum of its counters (older rows)."""
    if "total" in stats:
        return _as_count(stats.get("total"))
    return sum(_as_count(stats.get(k)) for k in _TOTAL_FALLBACK_KEYS)


def _run_useful(task_type: str, stats: dict) -> int:
    return sum(_as_count(stats.get(k)) for k in DRAIN_USEFUL_KEYS[task_type])


def _aware(dt):
    """TIMESTAMPTZ is tz-aware on PG but naive under SQLite → UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _alert_redis():
    """Redis client for the alert dedup keys (fail-fast timeouts)."""
    import redis as redis_lib

    return redis_lib.from_url(
        os.environ.get("REDIS_URL", "redis://redis:6379/0"),
        socket_connect_timeout=1,
        socket_timeout=1,
    )


def _send_alert(message: str, *, level: str, fingerprint: list[str]) -> bool:
    """Capture a Sentry message at most once per ALERT_DEDUP_SECONDS.

    Dedup = ``SET NX EX`` on ``alert:sent:<fingerprint>``. Fail-open: when Redis
    is unreachable the alert is sent anyway (a duplicate beats a silent miss).
    No-op without SENTRY_DSN (same guard as the flux alert). Returns True when
    the message was handed to Sentry.
    """
    if not SENTRY_DSN:
        return False
    key = _ALERT_KEY_PREFIX + ":".join(fingerprint)
    try:
        if not _alert_redis().set(key, "1", nx=True, ex=ALERT_DEDUP_SECONDS):
            return False
    except Exception:
        logger.warning("alert dedup unavailable (Redis), sending %s anyway", key)
    import sentry_sdk

    sentry_sdk.capture_message(message, level=level, fingerprint=fingerprint)
    return True


def _check_empty_runs(session) -> list[str]:
    """(a) Drains whose last EMPTY_RUNS_THRESHOLD finished runs all had work
    (total > 0) and produced 0 useful result. Returns the alerted task types."""
    from models import CrawlLog
    from sqlalchemy import select

    alerted = []
    for task_type in DRAIN_USEFUL_KEYS:
        rows = session.execute(
            select(CrawlLog.stats)
            .where(
                CrawlLog.task_type == task_type,
                CrawlLog.status.in_(_FINISHED_STATUSES),
            )
            .order_by(CrawlLog.started_at.desc(), CrawlLog.id.desc())
            .limit(_EMPTY_RUNS_SCAN_LIMIT)
        ).scalars().all()
        # JSON filtered in Python (dialect-neutral, as monitoring_service).
        stats_list = [
            st
            for st in (r if isinstance(r, dict) else {} for r in rows)
            if st.get("aborted_reason") != _DAILY_CAP_ABORT_REASON
        ][:EMPTY_RUNS_THRESHOLD]
        if len(stats_list) < EMPTY_RUNS_THRESHOLD:
            continue
        if all(
            _run_total(st) > 0 and _run_useful(task_type, st) == 0
            for st in stats_list
        ):
            totals = [_run_total(st) for st in stats_list]
            _send_alert(
                f"[{task_type}] {EMPTY_RUNS_THRESHOLD} consecutive runs with "
                f"work to do (totals {totals}) and 0 useful result — the drain "
                "is failing silently",
                level="error",
                fingerprint=["drain-empty-runs", task_type],
            )
            alerted.append(task_type)
    return alerted


def _check_beatport_match_drift(session, now) -> bool:
    """(b) Beatport enriched/total over the last 24 h fell below DRIFT_RATIO of
    the pooled rate of the 7 days before (only on >= DRIFT_MIN_TOTAL_24H)."""
    from models import CrawlLog
    from sqlalchemy import select

    day_ago = now - timedelta(hours=24)
    rows = session.execute(
        select(CrawlLog.started_at, CrawlLog.stats).where(
            CrawlLog.task_type == "enrich_beatport",
            CrawlLog.status.in_(_FINISHED_STATUSES),
            CrawlLog.started_at >= now - timedelta(days=8),
        )
    ).all()
    recent_total = recent_enriched = prior_total = prior_enriched = 0
    for started_at, stats in rows:
        stats = stats if isinstance(stats, dict) else {}
        total = _run_total(stats)
        enriched = _as_count(stats.get("enriched"))
        if _aware(started_at) >= day_ago:
            recent_total += total
            recent_enriched += enriched
        else:
            prior_total += total
            prior_enriched += enriched
    if recent_total < DRIFT_MIN_TOTAL_24H or prior_total <= 0:
        return False
    prior_rate = prior_enriched / prior_total
    recent_rate = recent_enriched / recent_total
    if prior_rate <= 0 or recent_rate >= DRIFT_RATIO * prior_rate:
        return False
    return _send_alert(
        f"[enrich_beatport] match rate drift: {recent_rate:.1%} over the last "
        f"24 h ({recent_enriched}/{recent_total}) vs {prior_rate:.1%} over the "
        "7 days before",
        level="warning",
        fingerprint=["beatport-match-drift"],
    )


def _check_beatport_backlog_rising(session, now, current_never_tried) -> bool:
    """(c) Beatport never_tried strictly rising over the snapshots at ~J-3,
    J-2, J-1 and now, WHILE a drain run with work ran in the last 24 h (so the
    drain is running but not keeping up — not merely switched off)."""
    from models import CrawlLog, MetricSnapshot
    from sqlalchemy import select

    tol = BACKLOG_RISING_TOLERANCE
    snaps = session.execute(
        select(MetricSnapshot.captured_at, MetricSnapshot.payload).where(
            MetricSnapshot.captured_at >= now - timedelta(days=3) - tol,
            MetricSnapshot.captured_at <= now - timedelta(days=1) + tol,
        )
    ).all()

    def _never_tried(payload):
        try:
            value = payload["enrich"]["beatport"]["never_tried"]
        except (KeyError, TypeError):
            return None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    series = []
    for days in (3, 2, 1):
        target = now - timedelta(days=days)
        best = None
        for captured_at, payload in snaps:
            gap = abs(_aware(captured_at) - target)
            value = _never_tried(payload)
            if gap <= tol and value is not None and (best is None or gap < best[0]):
                best = (gap, value)
        if best is None:
            return False
        series.append(best[1])
    series.append(current_never_tried)
    if not all(a < b for a, b in zip(series, series[1:])):
        return False

    recent_runs = session.execute(
        select(CrawlLog.stats).where(
            CrawlLog.task_type == "enrich_beatport",
            CrawlLog.started_at >= now - timedelta(hours=24),
        )
    ).scalars().all()
    if not any(
        _run_total(st if isinstance(st, dict) else {}) > 0 for st in recent_runs
    ):
        return False
    return _send_alert(
        "[enrich_beatport] never-tried backlog rising for 3 days "
        f"({' → '.join(str(v) for v in series)}) although the drain ran with "
        "work in the last 24 h",
        level="warning",
        fingerprint=["beatport-backlog-rising"],
    )


def _run_drain_alerts(engine, now, payload) -> None:
    """Run the three E3 L3 detections, each isolated (own session + try)."""
    from sqlalchemy.orm import Session

    checks = (
        ("empty runs", lambda s: _check_empty_runs(s)),
        ("beatport match drift", lambda s: _check_beatport_match_drift(s, now)),
        (
            "beatport backlog rising",
            lambda s: _check_beatport_backlog_rising(
                s, now, payload["enrich"]["beatport"]["never_tried"]
            ),
        ),
    )
    for label, check in checks:
        try:
            with Session(engine) as session:
                check(session)
        except Exception:
            logger.warning(
                "snapshot_backlogs %s check failed (snapshot kept)",
                label,
                exc_info=True,
            )


@celery_app.task(name="workers.tasks.snapshot_backlogs", bind=True)
def snapshot_backlogs(self):
    """Sample every enrichment/crawl backlog and persist one MetricSnapshot row.

    Read-only over the domain tables (no external API), so it is loop-safe and
    carries NO autoretry — a transient DB blip is simply retried next hour.

    Wrapped in a Sentry Cron check-in (when SENTRY_DSN is set) so a silent stop
    of this heartbeat is alerted proactively, instead of only surfacing as a gap
    on the admin monitoring chart once someone looks.
    """
    if SENTRY_DSN:
        from sentry_sdk.crons import monitor

        with monitor(
            monitor_slug=_SENTRY_MONITOR_SLUG, monitor_config=_SENTRY_MONITOR_CONFIG
        ):
            return _run_snapshot_backlogs()
    return _run_snapshot_backlogs()


def _community_tracklist_counts(session, now) -> dict:
    """C14.c counters, mirroring the two tasks' own selections.

    - ``youtube_sets`` / ``never_read``: the sets ``fetch_youtube_tracklists``
      may read (YouTube, a video id, not virtual, a root or the child of a
      virtual parent with no TrackID child — TrackID wins), and those of them
      never read yet. Later re-reads (+2/+7/+90 d) are not a backlog.
    - ``with_tracklist``: sets whose tracklist comes from the community.
    - ``lines`` / ``lines_linked``: community lines, and those tied to a catalog
      row.
    - ``lines_to_link``: lines ``match_community_tracklists`` would pick up now
      (unlinked, not an ID, split, never tried or tried before the re-link
      cutoff) — the burn-down of the linking backlog.
    """
    from models import DJSet, SetTrack
    from sqlalchemy import and_, exists, func, or_, select
    from sqlalchemy.orm import aliased
    from workers.tasks.yt_tracklists import COMMUNITY, _relink_days

    parent = aliased(DJSet)
    sibling = aliased(DJSet)
    has_trackid_child = exists().where(
        sibling.parent_set_id == DJSet.parent_set_id,
        sibling.source == "trackid",
    )
    readable = select(
        func.count(DJSet.id),
        func.count(DJSet.id).filter(DJSet.tracklist_checked_at.is_(None)),
    ).outerjoin(parent, parent.id == DJSet.parent_set_id).where(
        DJSet.source == "youtube",
        DJSet.external_id.isnot(None),
        DJSet.is_virtual.isnot(True),
        or_(
            DJSet.parent_set_id.is_(None),
            and_(parent.is_virtual.is_(True), ~has_trackid_child),
        ),
    )
    youtube_sets, never_read = session.execute(readable).one()

    with_tracklist = (
        session.execute(
            select(func.count(DJSet.id)).where(DJSet.tracklist_source == COMMUNITY)
        ).scalar()
        or 0
    )

    cutoff = now - timedelta(days=_relink_days())
    to_link = and_(
        SetTrack.catalog_id.is_(None),
        SetTrack.is_id.isnot(True),
        SetTrack.raw_artist.isnot(None),
        or_(
            SetTrack.match_attempted_at.is_(None),
            SetTrack.match_attempted_at < cutoff,
        ),
    )
    lines, lines_linked, lines_to_link = session.execute(
        select(
            func.count(SetTrack.id),
            func.count(SetTrack.catalog_id),
            func.count(SetTrack.id).filter(to_link),
        )
        .join(DJSet, DJSet.id == SetTrack.set_id)
        .where(DJSet.tracklist_source == COMMUNITY)
    ).one()

    return {
        "youtube_sets": youtube_sets or 0,
        "never_read": never_read or 0,
        "with_tracklist": with_tracklist,
        "lines": lines or 0,
        "lines_linked": lines_linked or 0,
        "lines_to_link": lines_to_link or 0,
    }


def _run_snapshot_backlogs():
    from sqlalchemy import and_, case, delete, func, not_, or_, select, update
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from models import (
        MODEL_NAME,
        MODEL_VERSION,
        Album,
        Artist,
        CatalogAlbum,
        CatalogArtist,
        CatalogEntry,
        CrawlLog,
        DJSet,
        MetricSnapshot,
        TrackEmbedding,
        bpm_analysis_candidate_filter,
    )
    from models.base import array_is_empty
    from workers.beatport_drain import beatport_daily_capacity
    from workers.beatport_scope import skip_non_electronic_enabled
    from workers.db import get_engine
    from workers.deezer_enrich import _fold
    from workers.enrichment import count_enrich_backlog
    from workers.tasks.catalog import _nightly_budget

    engine = get_engine()
    now = datetime.now(timezone.utc)

    with Session(engine) as session:

        def _count(count_col, *predicates) -> int:
            return (
                session.execute(
                    select(func.count(count_col)).where(*predicates)
                ).scalar()
                or 0
            )

        # C9.a embeddings coverage. Eligible = rows with a Deezer preview to embed
        # (real deezer_id, not the NOT_FOUND sentinel). Covered = already
        # vectorised for the frozen v1 model. `missing` mirrors the backfill's own
        # PULL (eligible LEFT JOIN track_embeddings … te.id IS NULL) so the
        # "à vectoriser" curve burns down in lockstep with the local salvos, rather
        # than the cheaper eligible-covered which would drift if an embedding
        # outlives an eligibility change.
        _emb_eligible = (
            CatalogEntry.has_preview.is_(True),
            CatalogEntry.deezer_id.isnot(None),
            CatalogEntry.deezer_id != "NOT_FOUND",
        )
        _emb_model = (
            TrackEmbedding.model_name == MODEL_NAME,
            TrackEmbedding.model_version == MODEL_VERSION,
        )
        emb_eligible = _count(CatalogEntry.id, *_emb_eligible)
        emb_covered = _count(TrackEmbedding.id, *_emb_model)
        emb_missing = (
            session.execute(
                select(func.count(CatalogEntry.id))
                .outerjoin(
                    TrackEmbedding,
                    and_(
                        TrackEmbedding.catalog_id == CatalogEntry.id, *_emb_model
                    ),
                )
                .where(*_emb_eligible, TrackEmbedding.id.is_(None))
            ).scalar()
            or 0
        )

        community = _community_tracklist_counts(session, now)

        # C12 (L8) — flux-vs-budget health signal on the Beatport source. The
        # daily live-set flux stamps fresh catalog rows at FLUX_BAND priority; if
        # those never-tried flux rows ALONE exceed the Beatport daily budget, the
        # backfill never gets a turn AND the backlog keeps growing. Reuse
        # count_enrich_backlog with priority_floor=FLUX_BAND so the count is
        # EXACTLY the never-tried predicate the priority-floored drain would pick
        # up (beatport_id NULL + never searched + coalesce(enrich_priority,
        # PRIORITY_BASELINE) >= FLUX_BAND). This is a SIGNAL only — no action.
        beatport_backlog = count_enrich_backlog(
            session,
            source="beatport",
            now=now,
            skip_out_of_scope=skip_non_electronic_enabled(),
        )
        flux_never_tried = count_enrich_backlog(
            session, source="beatport", now=now, priority_floor=FLUX_BAND
        )["never_tried"]
        beatport_budget = _nightly_budget("beatport")
        # The budget is a PER-RUN min() bound (no cross-run accounting): compare
        # to the drain's real daily capacity, runs/day × min(batch, budget)
        # (DIGGY-APP-26 — comparing to the bare budget fired on a healthy drain).
        beatport_capacity = beatport_daily_capacity(beatport_budget)
        flux_over_budget = flux_never_tried > beatport_capacity
        # Additive keys on the existing beatport dict (older snapshots don't carry
        # them; the front stays .get()/Number.isFinite defensive). Always written
        # — not only on alert — so the curve is historised for the admin page.
        beatport_backlog["flux_never_tried"] = flux_never_tried
        beatport_backlog["flux_budget"] = beatport_budget
        beatport_backlog["flux_capacity"] = beatport_capacity
        beatport_backlog["flux_over_budget"] = flux_over_budget

        # Hoisted (was inline in the payload) so the coverage block below can
        # reuse its `abandoned` tier without a second count_enrich_backlog pass.
        deezer_backlog = count_enrich_backlog(session, source="deezer", now=now)

        catalog_total = _count(CatalogEntry.id)

        def _compute_heavy_metrics():
            """Integrity + coverage: the full-catalog scans (AV14), see
            HEAVY_METRICS_INTERVAL_HOURS. Returns (integrity, coverage)."""
            # ── Integrity counters (X4) — sync twin of monitoring_service.
            # get_integrity_counters. The fold+containment pass was recomputed on
            # EVERY admin display; moving it into this hourly snapshot means the API
            # (L3) can read the latest payload instead. Same predicates as the async
            # version: enriched rows only (a platform id present), min-position
            # first M2M name (NULL position last), cheap SQL lower(trim()) pre-filter
            # — equal under lower ⟹ contained ⟹ never a frank divergence — then
            # Python fold + mutual non-containment on the small candidate set.
            enriched = or_(
                CatalogEntry.beatport_id.isnot(None),
                CatalogEntry.deezer_id.isnot(None),
            )
            has_flat_artist = and_(
                CatalogEntry.artist.isnot(None),
                func.trim(CatalogEntry.artist) != "",
            )
            # Join-then-window (2026-12-04): the former correlated scalar
            # subquery for the first M2M name was re-evaluated 3x per row by PG
            # once the `candidates` subquery got flattened (label referenced
            # several times) — 13.4 s in prod. One join catalog ⋈ catalog_artists
            # ⋈ artists numbered per title (min position first, NULL last,
            # artist_id tie-break) keeps the SAME first name; rn = 1 picks it.
            # The inner join drops a title with no M2M link, exactly like the
            # former `m2m IS NOT NULL`. Join BEFORE windowing: windowing
            # catalog_artists alone then joining catalog picks a bad plan (8.6 s).
            ranked = (
                select(
                    CatalogEntry.artist.label("flat"),
                    Artist.name.label("m2m"),
                    func.row_number()
                    .over(
                        partition_by=CatalogEntry.id,
                        order_by=(
                            func.coalesce(
                                CatalogArtist.position, _NULL_POSITION_LAST
                            ).asc(),
                            CatalogArtist.artist_id.asc(),
                        ),
                    )
                    .label("rn"),
                )
                .select_from(CatalogEntry)
                .join(CatalogArtist, CatalogArtist.catalog_id == CatalogEntry.id)
                .join(Artist, Artist.id == CatalogArtist.artist_id)
                .where(enriched, has_flat_artist)
                .subquery()
            )
            pairs = session.execute(
                select(ranked.c.flat, ranked.c.m2m).where(
                    ranked.c.rn == 1,
                    func.lower(func.trim(ranked.c.flat))
                    != func.lower(func.trim(ranked.c.m2m)),
                )
            ).all()
            artist_divergence = 0
            for flat, m2m in pairs:
                # .strip() mirrors the service _fold (its local copy strips, the
                # deezer_enrich original doesn't) so both counters stay identical.
                a = _fold(flat).strip()
                b = _fold(m2m).strip()
                if a and b and a not in b and b not in a:
                    artist_divergence += 1
            missing_m2m_link = (
                session.execute(
                    select(func.count(CatalogEntry.id)).where(
                        has_flat_artist,
                        ~select(CatalogArtist.catalog_id)
                        .where(CatalogArtist.catalog_id == CatalogEntry.id)
                        .exists(),
                    )
                ).scalar()
                or 0
            )

            # ── Coverage matrix — ONE grouped pass over the 8 CORE dimensions
            # (deezer, beatport, bpm, key, genres, artwork, embedding, artist_link;
            # preview and album deliberately EXCLUDED from completeness). Grouping
            # the catalog by the 8 boolean flags collapses it to <= 256 rows, from
            # which Python derives the completeness histogram, the top incomplete
            # combos AND the per-dimension counts (sum of groups where the flag is
            # true) — instead of 8 redundant full scans.
            core_dims = {
                "deezer": and_(
                    CatalogEntry.deezer_id.isnot(None),
                    CatalogEntry.deezer_id != "NOT_FOUND",
                ),
                "beatport": CatalogEntry.beatport_id.isnot(None),
                "bpm": CatalogEntry.bpm.isnot(None),
                "key": CatalogEntry.key.isnot(None),
                # Dialect-neutral non-empty array (SQLite backs the test harness).
                "genres": not_(array_is_empty(CatalogEntry.genres)),
                "artwork": CatalogEntry.has_artwork.is_(True),
                # Uncorrelated IN (2026-12-04), not a correlated EXISTS per row:
                # PG hashes the sub-select once (4.8 s -> 2.7 s in prod).
                # catalog_id is never NULL (FK NOT NULL / PK), so no IN/NULL trap.
                "embedding": CatalogEntry.id.in_(
                    select(TrackEmbedding.catalog_id).where(*_emb_model)
                ),
                "artist_link": CatalogEntry.id.in_(select(CatalogArtist.catalog_id)),
            }
            dim_names = list(core_dims)
            # Flags materialised in a subquery so the outer GROUP BY targets plain
            # columns (grouping by CASE/IN-subquery expressions is not portable).
            flags = (
                select(
                    *[
                        case((expr, 1), else_=0).label(name)
                        for name, expr in core_dims.items()
                    ]
                )
                .select_from(CatalogEntry)
                .subquery()
            )
            groups = session.execute(
                select(*flags.c, func.count().label("n")).group_by(*flags.c)
            ).all()

            dim_counts = dict.fromkeys(dim_names, 0)
            completeness = {str(i): 0 for i in range(len(dim_names) + 1)}
            combos = []
            for row in groups:
                n = int(row.n)
                present = sum(int(row[i]) for i in range(len(dim_names)))
                completeness[str(present)] += n
                for i, name in enumerate(dim_names):
                    if row[i]:
                        dim_counts[name] += n
                if present < len(dim_names):
                    combos.append(
                        {
                            "dims": {
                                name: bool(row[i]) for i, name in enumerate(dim_names)
                            },
                            "count": n,
                        }
                    )
            # count desc; flag-tuple tie-break keeps the ordering deterministic
            # (SQL group order is not).
            combos.sort(key=lambda c: (-c["count"], tuple(c["dims"].values())))
            top_combos = combos[:8]

            def _by_source(source_col, value_col) -> dict:
                # Raw provenance values as keys (JSON keys must be str); a NULL
                # source on a present value maps to "unknown".
                rows = session.execute(
                    select(source_col, func.count(CatalogEntry.id))
                    .where(value_col.isnot(None))
                    .group_by(source_col)
                ).all()
                return {
                    ("unknown" if src is None else src): int(cnt) for src, cnt in rows
                }

            preview_covered = _count(CatalogEntry.id, CatalogEntry.has_preview.is_(True))
            album_covered = _count(
                CatalogEntry.id,
                select(CatalogAlbum.catalog_id)
                .where(CatalogAlbum.catalog_id == CatalogEntry.id)
                .exists(),
            )

            integrity = {
                "artist_divergence": int(artist_divergence),
                "missing_m2m_link": int(missing_m2m_link),
            }
            # Per-dimension enrichment coverage over the whole catalog
            # (denominator: `total`), plus the 8-core-dimension completeness
            # histogram and the top incomplete flag combos. `abandoned` reuses
            # the enrich tiers above (same E1 semantics, zero extra query).
            coverage = {
                "total": catalog_total,
                "deezer": {
                    "linked": dim_counts["deezer"],
                    "abandoned": deezer_backlog["abandoned"],
                },
                "beatport": {
                    "linked": dim_counts["beatport"],
                    "abandoned": beatport_backlog["abandoned"],
                },
                "bpm": _by_source(CatalogEntry.bpm_source, CatalogEntry.bpm),
                "key": _by_source(CatalogEntry.key_source, CatalogEntry.key),
                "preview": {"covered": preview_covered},
                "artwork": {"covered": dim_counts["artwork"]},
                "genres": {"covered": dim_counts["genres"]},
                # Frozen-model embedding count already computed above (C9.a
                # block) — identical to the grouped EXISTS sum by the UNIQUE
                # (catalog_id, model, version) constraint.
                "embedding": {"covered": emb_covered},
                "artist_link": {"covered": dim_counts["artist_link"]},
                "album": {"covered": album_covered},
                "completeness": completeness,
                "top_combos": top_combos,
            }
            return integrity, coverage

        def _compute_genre_metrics():
            """C16 L7 — canonical genre coverage of the visible catalog
            (``hidden_reason IS NULL``), one grouped pass: rows per source
            (model split electronic / « Autre »), unclassified rows the model
            already evaluated, and rows the model may write but never evaluated
            (the classify_new_genres backlog). Full-catalog scan → heavy block."""
            is_other = case((CatalogEntry.genre_family == "other", 1), else_=0)
            never = case((CatalogEntry.genre_model_at.is_(None), 1), else_=0)
            rows = session.execute(
                select(
                    CatalogEntry.genre_source,
                    is_other,
                    never,
                    func.count(CatalogEntry.id),
                )
                .where(CatalogEntry.hidden_reason.is_(None))
                .group_by(CatalogEntry.genre_source, is_other, never)
            ).all()
            genres = {
                "beatport": 0,
                "admin": 0,
                "model_electronic": 0,
                "model_other": 0,
                "unclassified_evaluated": 0,
                "never_evaluated": 0,
            }
            for source, other, never_seen, n in rows:
                n = int(n)
                if source in ("beatport", "admin"):
                    genres[source] += n
                elif source == "model":
                    genres["model_other" if other else "model_electronic"] += n
                    if never_seen:
                        genres["never_evaluated"] += n
                elif source is None:
                    key = "never_evaluated" if never_seen else "unclassified_evaluated"
                    genres[key] += n
            genres.update(_compute_family_dominance())
            return genres

        def _compute_family_dominance():
            """C16 L8 — dominant family counts written by recompute_genre_families:
            reliable ROOT sets (what the set listings show) and visible artists,
            per ``genre_family`` (NULL under ``"none"``). Two grouped passes."""
            from models import Artist, DJSet
            from trackid.reliability import set_reliable

            def _by_family(rows):
                out = {}
                for family, n in rows:
                    key = family if family is not None else "none"
                    out[key] = out.get(key, 0) + int(n)
                out.setdefault("none", 0)
                return out

            set_rows = session.execute(
                select(DJSet.genre_family, func.count(DJSet.id))
                .where(DJSet.parent_set_id.is_(None), set_reliable())
                .group_by(DJSet.genre_family)
            ).all()
            artist_rows = session.execute(
                select(Artist.genre_family, func.count(Artist.id))
                .where(Artist.hidden_reason.is_(None))
                .group_by(Artist.genre_family)
            ).all()
            return {
                "set_families": _by_family(set_rows),
                "artist_families": _by_family(artist_rows),
            }

        # AV14 — the blocks above are the full-catalog scans Sentry flags as
        # Slow DB Query every hour (DIGGY-APP-1V/1T). Reuse the previous
        # snapshot's values while they are fresher than the interval.
        carried = _carry_forward_heavy(session, MetricSnapshot, now)
        if carried is not None:
            integrity, coverage, genres, heavy_computed_at = carried
            if genres is None or "set_families" not in genres:
                # First run after the C16 L7 (no block) or L8 (no family
                # dominance counters) deploy: compute the genre block alone (the
                # carried integrity/coverage keep their own stamp).
                genres = _compute_genre_metrics()
        else:
            integrity, coverage = _compute_heavy_metrics()
            genres = _compute_genre_metrics()
            heavy_computed_at = now.isoformat()

        payload = {
            "enrich": {
                "deezer": deezer_backlog,
                "beatport": beatport_backlog,
            },
            "artists": {
                # deezer_id IS NULL already excludes the NOT_FOUND sentinel
                # (a non-NULL value), so these are the artists still to link.
                "backlog_link": _count(Artist.id, Artist.deezer_id.is_(None)),
                # Linked (real id, not the sentinel) but still missing artwork.
                # has_artwork is nullable with no server_default → isnot(True)
                # counts both False and NULL (mirror of tasks/artists.py).
                "backlog_artwork": _count(
                    Artist.id,
                    Artist.deezer_id.isnot(None),
                    Artist.deezer_id != _ARTIST_NOT_FOUND,
                    Artist.has_artwork.isnot(True),
                ),
            },
            "sets": {
                # Sets the recrawl task actually works through — matches
                # recrawl_incomplete_sets' own WHERE: TrackID source, non-virtual,
                # still active. youtube sets (metadata-only, no tracklist) and
                # virtual parents (display aggregators) are NEVER re-crawled, so
                # they must not inflate this backlog count.
                "recrawl_backlog": _count(
                    DJSet.id,
                    DJSet.source == "trackid",
                    DJSet.is_virtual.is_(False),
                    DJSet.recrawl_status == "active",
                ),
                # C8: TrackID sets flagged low-trust (mostly ID, no source_url,
                # placeholder). Hidden/excluded everywhere; tracked here so its
                # evolution shows up on the monitoring page — every (re-)import
                # recomputes the flag, so the count drifts over time.
                "unreliable": _count(DJSet.id, DJSet.unreliable.is_(True)),
            },
            "catalog": {
                "total": catalog_total,
                # BPM analysis backlog (E2.c): time-series twin of the live
                # count exposed by /admin/backlog. Same shared predicate
                # (bpm_analysis_candidate_filter): preview but no BPM, real
                # deezer_id, never analyzed.
                "bpm_missing": _count(
                    CatalogEntry.id, *bpm_analysis_candidate_filter()
                ),
            },
            # C7 albums (L8): backfill cron rattrape covers + record_type/
            # release_date/label. Additive key — anciens snapshots ne la portent
            # pas, le front garde Number.isFinite/.get() défensif.
            "albums": {
                # has_artwork nullable, sans server_default → isnot(True) compte
                # False ET NULL (null-safe, comme le bloc artists).
                "missing_cover": _count(Album.id, Album.has_artwork.isnot(True)),
                "missing_meta": _count(Album.id, Album.record_type.is_(None)),
                "total": _count(Album.id),
            },
            # C9.a audio embeddings coverage. Additive block — older snapshots
            # don't carry it, the front keeps Number.isFinite/.get() defensive.
            # `missing` (LEFT JOIN) feeds the burn-down curve, covered/eligible the
            # coverage-% tile.
            "embeddings": {
                "covered": emb_covered,
                "eligible": emb_eligible,
                "missing": emb_missing,
            },
            # C14.c community tracklists of YouTube sets. Additive block — older
            # snapshots don't carry it, the front keeps .get()/Number.isFinite.
            "community_tracklists": community,
            # Observabilité L1 — X4 integrity counters + per-dimension coverage.
            # Read by the admin tab from the LATEST snapshot only (no curve), so
            # since AV14 they are recomputed every HEAVY_METRICS_INTERVAL_HOURS
            # and carried forward verbatim in between (see heavy_computed_at).
            # Additive keys — older snapshots don't carry them, readers stay
            # .get() defensive.
            "integrity": integrity,
            "coverage": coverage,
            # C16 L7 — canonical genre coverage (heavy block, recomputed with
            # integrity/coverage). Keys: beatport, admin, model_electronic,
            # model_other (visible rows per source), unclassified_evaluated,
            # never_evaluated (model-writable rows never evaluated; a model row
            # without a pass marker counts in both its family key and here).
            # Additive key — readers stay .get() defensive.
            "genres": genres,
            # AV14 — when integrity/coverage were last actually computed (ISO
            # UTC). Drives the carry-forward decision of the next run; a
            # carried-forward snapshot repeats the source run's timestamp.
            "heavy_computed_at": heavy_computed_at,
        }

        session.add(MetricSnapshot(captured_at=now, payload=payload))
        session.commit()

    logger.info("snapshot_backlogs wrote a metric_snapshots row at %s", now)

    # C12 (L8) — raise a Sentry warning when the live-set flux alone would starve
    # the Beatport backfill. Same guard/style as the rest of the worker (no-op
    # when SENTRY_DSN is unset, e.g. in tests calling _run_snapshot_backlogs
    # directly). Signal only: nothing is throttled or rescheduled here. Anti-spam
    # via _send_alert (at most once per ALERT_DEDUP_SECONDS — it used to fire on
    # every hourly snapshot).
    if flux_over_budget:
        _send_alert(
            "C12 flux backlog exceeds Beatport capacity: "
            f"{flux_never_tried} never-tried flux rows (priority >= {FLUX_BAND}) "
            f"> {beatport_capacity}/day capacity — backfill starved, "
            "backlog will grow",
            level="warning",
            fingerprint=["c12-flux-over-capacity"],
        )

    # E3 L3 — silent drain failure detections (empty runs, Beatport match
    # drift, Beatport backlog rising). After the commit, each check isolated.
    _run_drain_alerts(engine, now, payload)

    # Retention purge (AV3): metric_snapshots + crawl_logs are append-only and
    # would grow without bound. Drop everything older than RETENTION_DAYS. This
    # is a SEPARATE step run AFTER the snapshot is committed above, so a purge
    # failure never costs us the freshly-written snapshot (it stays committed).
    # Idempotent by construction: the next run finds nothing old enough left.
    # admin_audit_log is deliberately NOT purged (audit trail kept indefinitely).
    cutoff = now - timedelta(days=RETENTION_DAYS)
    try:
        with Session(engine) as session:
            purged_snapshots = session.execute(
                delete(MetricSnapshot).where(MetricSnapshot.captured_at < cutoff)
            ).rowcount
            purged_logs = session.execute(
                delete(CrawlLog).where(CrawlLog.started_at < cutoff)
            ).rowcount
            session.commit()
        logger.info(
            "snapshot_backlogs purged %d metric_snapshots + %d crawl_logs "
            "older than %s",
            purged_snapshots or 0,
            purged_logs or 0,
            cutoff,
        )
    except Exception:
        # A purge blip must never mask an already-written snapshot; retried next
        # hour. No autoretry on this task, so we swallow and log rather than fail.
        logger.warning(
            "snapshot_backlogs retention purge failed (snapshot kept)",
            exc_info=True,
        )

    # Reap orphaned "running" crawl_logs rows (AV12 follow-up). A worker killed
    # mid-run (OOM/SIGKILL, deploy) never reaches CrawlLogger.__exit__, so its
    # row stays "running" forever — the kill shows as a non-terminal row and the
    # admin "running" counter only grows. A row still "running" past
    # CRAWL_LOG_REAP_AGE_HOURS cannot be a live task (every time_limit <= 9000s),
    # so flip it to a terminal, visible "error". Separate session AFTER the
    # snapshot commit, same discipline as the retention purge: a reaper blip
    # never costs the already-written snapshot. Idempotent (next run finds none).
    reap_cutoff = now - timedelta(hours=CRAWL_LOG_REAP_AGE_HOURS)
    try:
        with Session(engine) as session:
            reaped = session.execute(
                update(CrawlLog)
                .where(
                    CrawlLog.status == "running",
                    CrawlLog.started_at < reap_cutoff,
                )
                .values(
                    status="error",
                    error_message=(
                        "reaped: worker exited before CrawlLogger.__exit__ "
                        "(stale running row, likely OOM/SIGKILL)"
                    ),
                    finished_at=now,
                )
            ).rowcount
            session.commit()
        if reaped:
            logger.warning(
                "snapshot_backlogs reaped %d stale 'running' crawl_logs row(s)",
                reaped,
            )
    except Exception:
        logger.warning(
            "snapshot_backlogs running-reap failed (snapshot kept)",
            exc_info=True,
        )

    return payload
