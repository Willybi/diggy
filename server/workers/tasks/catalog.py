"""
Celery tasks for catalog enrichment (Deezer and Beatport).
"""

import asyncio
import logging
import os
import sys
import time

from workers.celery_app import celery_app
from workers.sentry_cron import cron_monitored

logger = logging.getLogger(__name__)

# Lock TTL must cover the task's time_limit (3300s) so the lock cannot
# expire while a legitimate run is still in progress (invariant: TTL ≥ time_limit).
# 3900s = 65 min, just above the hourly-drain 3300s time_limit.
BEATPORT_LOCK_TTL = 3900

# Same invariant for the Deezer sweep (TTL ≥ time_limit): the Deezer task runs a
# single nightly pass with a much longer time_limit (9000s), so its lock TTL must
# stay above it. 9300s = just above the 9000s time_limit.
DEEZER_LOCK_TTL = 9300

# Soft time limits, extracted as module constants so the task decorator AND the
# internal deadline guard share ONE source of truth (AV9). Never read
# task.soft_time_limit at runtime — fragile under the tests' MagicMock harness.
DEEZER_SOFT_TIME_LIMIT = 7200
BEATPORT_SOFT_TIME_LIMIT = 3000

# AV9 — margin (seconds) subtracted from the soft limit to build an internal
# monotonic deadline checked between batches. billiard's SoftTimeLimitExceeded
# can fire WHILE the asyncio internals are mid-write and be swallowed by the
# transport's error handler ("Fatal write error on socket transport", Sentry
# DIGGY-APP-J): it then never reaches the task's except clause and the run dies
# at the hard limit (SIGKILL — uncommitted work lost + orphaned lock ≤1h). The
# deadline exits the loop cleanly WITHOUT depending on signal delivery; the
# SoftTimeLimitExceeded catch stays in place as defense in depth.
DEADLINE_MARGIN = int(os.environ.get("ENRICH_DEADLINE_MARGIN", "120"))

# Beatport-specific margin (DIGGY-APP-21/20/J). The deadline is only checked
# BETWEEN batches, so the margin must cover the WORST single batch: a Beatport
# batch of 50 entries can take ~300s (up to ~4 requests/entry at 0.66 req/s).
# With the shared 120s margin the soft limit fired mid-batch. Distinct env var
# on purpose: ENRICH_DEADLINE_MARGIN is also read by other tasks (tasks/artists.py)
# that must keep their own margin.
BEATPORT_DEADLINE_MARGIN = int(
    os.environ.get("ENRICH_BEATPORT_DEADLINE_MARGIN", "360")
)

# Max catalog entries per sweep, PER SOURCE. Deezer (official API, 10 req/s)
# clears the full daily inflow in minutes, so its budget is high. Beatport
# (scraped, 0.66 req/s anti-ban) is throughput-bound and now drained by an
# HOURLY beat (6h-23h) capped at batch_size=550/run — ~18 créneaux → up to
# ~9900/day, itself bounded by the rate (~940/h). The per-source budget stays
# 6000: each run is already bounded by min(batch_size, budget), so batch_size
# (550) is the effective per-run cap and the budget is the daily safety ceiling.
DEFAULT_NIGHTLY_BUDGET_DEEZER = 15000

# E3 L3 — `aborted` reason reported by enrich_beatport_batch when the API daily
# call budget is spent (workers.async_http.BeatportDailyCapReached.reason).
# Expected in normal operation: neither a "degraded" run nor an empty-run alert.
DAILY_CAP_ABORT_REASON = "daily_cap"
DEFAULT_NIGHTLY_BUDGET_BEATPORT = 6000


def _nightly_budget(source: str) -> int:
    """Per-source nightly enrichment budget.

    A per-source override (ENRICH_NIGHTLY_BUDGET_DEEZER / _BEATPORT) wins; the
    legacy shared ENRICH_NIGHTLY_BUDGET is the fallback default for both.
    """
    shared = os.environ.get("ENRICH_NIGHTLY_BUDGET")
    if source == "deezer":
        return int(
            os.environ.get(
                "ENRICH_NIGHTLY_BUDGET_DEEZER",
                shared or str(DEFAULT_NIGHTLY_BUDGET_DEEZER),
            )
        )
    return int(
        os.environ.get(
            "ENRICH_NIGHTLY_BUDGET_BEATPORT",
            shared or str(DEFAULT_NIGHTLY_BUDGET_BEATPORT),
        )
    )


def _priority_floor() -> int | None:
    """C12 — optional priority floor for the Beatport drain (Tier-1 fresh only).

    ``ENRICH_PRIORITY_FLOOR`` unset (default) → None → no exclusion, safe at
    rollout. When set, fresh rows whose coalesced ``enrich_priority`` is below it
    are held back; the 30/90-day retries are never floored (see
    ``select_enrich_candidates``).
    """
    raw = os.environ.get("ENRICH_PRIORITY_FLOOR")
    return int(raw) if raw else None


# DIGGY-APP-H — the per-batch commit of the Beatport drain can hit a Postgres
# deadlock (SQLSTATE 40P01, DeadlockDetected) when the LOCAL Beatport backfill
# tool writes the same `catalog` rows in a crossed lock order in parallel with
# the VPS drain. A deadlock is transient: Postgres has already rolled back OUR
# transaction, so we roll back the Session, back off briefly and re-issue the
# same commit. The business loop has already applied `_mark_searched` on the
# in-session objects, so the retried commit re-emits the identical UPDATE —
# nothing incorrect is re-stamped. We detect the deadlock via the driver-agnostic
# SQLSTATE exposed on `err.orig.pgcode` rather than importing psycopg2's
# DeadlockDetected (keeps the worker driver-agnostic and avoids a hard psycopg2
# import). Any NON-deadlock OperationalError is re-raised immediately; after the
# bounded retries the last error propagates (unchanged behaviour for a
# non-transient failure).
COMMIT_DEADLOCK_MAX_RETRIES = 3
COMMIT_DEADLOCK_BACKOFF = float(
    os.environ.get("ENRICH_COMMIT_DEADLOCK_BACKOFF", "0.5")
)


def _commit_with_deadlock_retry(session):
    """Commit ``session``, retrying only on a transient Postgres deadlock (40P01).

    Non-deadlock ``OperationalError`` is re-raised at once; a persistent deadlock
    propagates once the retry budget is spent (see DIGGY-APP-H above).
    """
    from sqlalchemy.exc import OperationalError

    for attempt in range(1, COMMIT_DEADLOCK_MAX_RETRIES + 1):
        try:
            session.commit()
            return
        except OperationalError as err:
            # SQLSTATE 40P01 = deadlock_detected; anything else is not retryable.
            if getattr(err.orig, "pgcode", None) != "40P01":
                raise
            session.rollback()
            if attempt == COMMIT_DEADLOCK_MAX_RETRIES:
                raise
            logger.warning(
                "Beatport enrich commit deadlock (40P01), retry %d/%d",
                attempt,
                COMMIT_DEADLOCK_MAX_RETRIES,
            )
            # Short, mildly increasing backoff to let the other txn clear.
            time.sleep(COMMIT_DEADLOCK_BACKOFF * attempt)


# DIGGY-APP-22/1Y/1N/23/H — a concurrent write must cost ONE batch, never the
# whole run. Three failure shapes reach the per-batch commit of the enrich
# drains (and of crawl_single_playlist's inline enrichment):
#   - StaleDataError at flush: a catalog row was deleted mid-batch by a
#     concurrent merge (sibling enrich worker / local backfill tool);
#   - PendingRollbackError: a deadlock (40P01) raised during an AUTOFLUSH inside
#     the batch was swallowed by the per-entry `except Exception` of
#     workers/enrichment.py, leaving the Session in a failed state — it is NOT an
#     OperationalError, so `_commit_with_deadlock_retry` never retries it;
#   - OperationalError 40P01 still present once the deadlock retries are spent.
# In all three, the transaction is lost anyway: we roll the Session back and
# abandon the batch. The rollback also discards the in-session `_mark_searched`
# stamps, so the batch's entries keep their `*_searched_at` untouched and stay
# E1-eligible for the next run (a failed write is not a search attempt). Any
# OTHER OperationalError (connection dropped, admin shutdown…) is re-raised
# unchanged — that is a real outage, not a per-batch race.
def _commit_batch_or_discard(
    session, *, label: str, batch_len: int, retry_deadlock: bool = True
) -> bool:
    """Commit one enrichment batch; on a concurrent-write failure, discard it.

    Returns True when the commit succeeded, False when the batch was rolled back
    and abandoned (StaleDataError, PendingRollbackError, or an exhausted 40P01
    deadlock). Any other ``OperationalError`` propagates (see the block comment
    above for DIGGY-APP-22/1Y/1N/23/H).
    """
    from sqlalchemy.exc import OperationalError, PendingRollbackError
    from sqlalchemy.orm.exc import StaleDataError

    error_type = None
    try:
        if retry_deadlock:
            _commit_with_deadlock_retry(session)
        else:
            session.commit()
        return True
    except (PendingRollbackError, StaleDataError) as err:
        # Capture inside the block: `err` is unbound once the except exits.
        error_type = type(err).__name__
    except OperationalError as err:
        if getattr(err.orig, "pgcode", None) != "40P01":
            raise
        error_type = f"{type(err).__name__} (40P01 deadlock)"

    session.rollback()
    logger.warning(
        "%s: batch of %d discarded after %s at commit; rolled back, its "
        "entries stay eligible for the next re-scan",
        label,
        batch_len,
        error_type,
    )
    return False


@celery_app.task(
    name="workers.tasks.enrich_catalog",
    bind=True,
    soft_time_limit=DEEZER_SOFT_TIME_LIMIT,
    time_limit=9000,
)
@cron_monitored("workers.tasks.enrich_catalog", time_limit=9000)
def enrich_catalog(self):
    """
    Enrichit les entrées catalog sans deezer_id via Deezer.
    Concurrent async enrichment (5 parallel requests).
    Single-instance: a Redis lock skips the run if another one is in flight
    (beat run vs admin trigger, or broker re-delivery) — twin of the Beatport
    drain. No autoretry_for=(Exception,): SoftTimeLimitExceeded IS an Exception,
    so that decorator would loop the whole Deezer sweep; the soft-limit catch +
    the lock guard the run instead.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:enrich_deezer"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=DEEZER_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning("enrich_catalog already running (task %s), skipping", holder)
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_enrich_catalog(self)
    finally:
        # Release only if we still own it (TTL may have expired mid-run)
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_enrich_catalog(task):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from models import CatalogEntry
    from services.image_service import BUCKET_ALBUM, BUCKET_CATALOG, ImageService
    from workers.db import get_engine

    engine = get_engine()
    ImageService.ensure_bucket(BUCKET_CATALOG)
    ImageService.ensure_bucket(BUCKET_ALBUM)

    from workers.crawl_logger import CrawlLogger, silent_failure_reason

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="enrich_catalog",
            source="deezer",
            celery_task_id=task.request.id,
        ) as clog:

            budget = _nightly_budget("deezer")

            # AV9 — internal deadline (see DEADLINE_MARGIN): checked BEFORE
            # each batch, never mid-batch, so a shortened run stamps nothing
            # on the entries it never reached (not an E1 attempt).
            deadline = time.monotonic() + DEEZER_SOFT_TIME_LIMIT - DEADLINE_MARGIN
            deadline_hit = False
            # Graceful stop on worker shutdown (deploy): checked before each
            # batch like the deadline, see workers/shutdown.py.
            from workers.shutdown import make_shutdown_check

            stop_requested = make_shutdown_check(
                getattr(task.request, "hostname", None)
            )
            shutdown_hit = False

            # Hoisted so a SoftTimeLimitExceeded mid-run still yields the work
            # committed so far (each 100-batch is committed before the next).
            # `total` and `not_found` (E3 L3) feed the degraded check and the
            # empty-run alert. enrich_deezer_batch only counts
            # enriched/errors/merged, so `not_found` is derived per committed
            # batch as the rest: entries searched with nothing written — not
            # found, or (rare) found but already up to date. Both are verdicts,
            # i.e. useful work, unlike errors.
            progress = {
                "enriched": 0,
                "errors": 0,
                "merged": 0,
                "not_found": 0,
                "total": 0,
            }

            async def _async_enrich():
                nonlocal deadline_hit, shutdown_hit

                from datetime import datetime, timezone

                from workers.async_http import HttpPool
                from workers.enrichment import (
                    enrich_deezer_batch,
                    select_enrich_candidates,
                )
                from workers.rate_limiter import RateLimiter

                limiter = RateLimiter()
                async with HttpPool(limiter) as pool:
                    with Session(engine) as session:
                        existing_isrcs = {
                            r[0]
                            for r in session.execute(
                                select(CatalogEntry.isrc).where(
                                    CatalogEntry.isrc.isnot(None)
                                )
                            ).all()
                        }

                        entries = select_enrich_candidates(
                            session,
                            source="deezer",
                            budget=budget,
                            now=datetime.now(timezone.utc),
                        )

                        if not entries:
                            return
                        progress["total"] = len(entries)

                        for i in range(0, len(entries), 100):
                            if stop_requested():
                                shutdown_hit = True
                                logger.warning(
                                    "enrich_catalog: worker shutting down; "
                                    "stopping before next batch, partial "
                                    "stats: %s",
                                    progress,
                                )
                                break
                            if time.monotonic() >= deadline:
                                deadline_hit = True
                                logger.warning(
                                    "enrich_catalog hit internal deadline "
                                    "(soft limit %ds - margin %ds); stopping "
                                    "before next batch, partial stats: %s",
                                    DEEZER_SOFT_TIME_LIMIT,
                                    DEADLINE_MARGIN,
                                    progress,
                                )
                                break
                            batch = entries[i : i + 100]
                            stats = await enrich_deezer_batch(
                                session, batch, pool, None, existing_isrcs
                            )
                            # DIGGY-APP-22/1Y/1N/23: a concurrent write costs
                            # this batch only (rolled back, stays E1-eligible);
                            # its stats count only once the commit landed.
                            if _commit_batch_or_discard(
                                session,
                                label="enrich_catalog",
                                batch_len=len(batch),
                            ):
                                b_enriched = stats.get("enriched", 0)
                                b_errors = stats.get("errors", 0)
                                b_merged = stats.get("merged", 0)
                                progress["enriched"] += b_enriched
                                progress["errors"] += b_errors
                                progress["merged"] += b_merged
                                progress["not_found"] += max(
                                    0, len(batch) - b_enriched - b_errors - b_merged
                                )
                            else:
                                progress["errors"] += len(batch)
                            logger.info(
                                "Deezer enrich progress: %d/%d",
                                min(i + 100, len(entries)),
                                len(entries),
                            )

            # Catch the soft limit so the run ends cleanly (status success) with
            # the partial stats flushed, and the Redis lock is released by the
            # outer `finally` — instead of propagating to a hard-limit SIGKILL
            # that skips the lock release and orphans it (twin of enrich_beatport).
            from celery.exceptions import SoftTimeLimitExceeded

            try:
                asyncio.run(_async_enrich())
            # The billiard signal raised inside a loop.run_in_executor surfaces
            # from asyncio.run as CancelledError (a BaseException in 3.13), not
            # SoftTimeLimitExceeded — DIGGY-APP-21/20. Same clean partial exit.
            except (SoftTimeLimitExceeded, asyncio.CancelledError):
                logger.warning(
                    "enrich_catalog hit soft time limit; flushing partial stats: %s",
                    progress,
                )
            except Exception:
                logger.exception("enrich_catalog failed")
                raise

            # Observability (AV9): a deadline exit is a SUCCESS with partial
            # work, distinguishable from a full run in crawl_logs.
            progress["deadline_hit"] = deadline_hit
            progress["shutdown_hit"] = shutdown_hit
            clog.set_stats(progress)
            # E3 L3 — a run that mostly failed is "degraded", not "success".
            reason = silent_failure_reason(
                progress, total=progress["total"], errors=progress["errors"]
            )
            if reason:
                clog.mark_degraded(reason)

    return progress


@celery_app.task(
    name="workers.tasks.enrich_catalog_beatport",
    bind=True,
    soft_time_limit=BEATPORT_SOFT_TIME_LIMIT,
    time_limit=3300,
)
@cron_monitored("workers.tasks.enrich_catalog_beatport", time_limit=3300)
def enrich_catalog_beatport(self, batch_size: int = 0, *, genre_only: bool = False):
    """
    Enrichit les entrées catalog via Beatport (API v4, concurrent async).
    Uses 2 concurrent API calls with Redis caching.
    Single-instance: a Redis lock skips the run if another one is in flight
    (beat run vs admin-triggered run, or broker re-delivery).

    ``genre_only`` (keyword-only, default False, back-compat with the by-name
    ``send_task`` dispatch from both the beat and admin): when True the run
    targets catalog rows with NO genre instead of rows missing a beatport_id —
    backs the admin "auto-classifier" button (A3-01).
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:enrich_beatport"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=BEATPORT_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "enrich_catalog_beatport already running (task %s), skipping", holder
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_enrich_catalog_beatport(self, batch_size, genre_only=genre_only)
    finally:
        # Release only if we still own it (TTL may have expired mid-run)
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_enrich_catalog_beatport(task, batch_size: int, *, genre_only: bool = False):
    from services.image_service import BUCKET_ALBUM, BUCKET_CATALOG, ImageService
    from sqlalchemy.orm import Session
    from workers.db import get_engine

    engine = get_engine()
    ImageService.ensure_bucket(BUCKET_CATALOG)
    ImageService.ensure_bucket(BUCKET_ALBUM)

    from workers.crawl_logger import CrawlLogger, silent_failure_reason

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="enrich_beatport",
            source="beatport",
            celery_task_id=task.request.id,
        ) as clog:

            # batch_size stays as a manual bound on top of the nightly budget
            budget = _nightly_budget("beatport")
            effective_budget = min(batch_size, budget) if batch_size > 0 else budget

            # AV9 — internal deadline (see BEATPORT_DEADLINE_MARGIN): checked
            # BEFORE each batch, never mid-batch, so a shortened run stamps
            # nothing on the entries it never reached (not an E1 attempt).
            deadline = (
                time.monotonic() + BEATPORT_SOFT_TIME_LIMIT - BEATPORT_DEADLINE_MARGIN
            )
            deadline_hit = False
            # Graceful stop on worker shutdown (deploy): checked before each
            # batch like the deadline, see workers/shutdown.py. Without it a
            # deploy SIGKILLed the run (~50 min at 700/run) and its orphaned
            # lock skipped the next hourly run.
            from workers.shutdown import make_shutdown_check

            stop_requested = make_shutdown_check(
                getattr(task.request, "hostname", None)
            )
            shutdown_hit = False

            # Hoisted so a SoftTimeLimitExceeded mid-run still yields the work
            # committed so far (each 50-batch is committed before the next).
            progress = {
                "enriched": 0,
                "not_found": 0,
                "errors": 0,
                "merged": 0,
                "total": 0,
                "skipped": 0,
            }
            # E3 — run-wide stop reported by a batch (429 / no token / daily
            # cap): the drain ends like a deadline exit, nothing stamped beyond.
            aborted_reason = None

            async def _async_enrich():
                nonlocal deadline_hit, aborted_reason, shutdown_hit

                from datetime import datetime, timezone

                from workers.async_http import HttpPool, beatport_trends_reserve
                from workers.beatport_scope import skip_non_electronic_enabled
                from workers.enrichment import (
                    enrich_beatport_batch,
                    select_enrich_candidates,
                )
                from workers.rate_limiter import RateLimiter

                limiter = RateLimiter()

                # C15 — the drain stops at `cap - BEATPORT_TRENDS_RESERVE`, so
                # the editorial trend reads keep budget the same day. Reaching
                # it is the usual daily_cap stop (no _mark_searched).
                async with HttpPool(
                    limiter, beatport_reserve=beatport_trends_reserve()
                ) as pool:
                    with Session(engine) as session:
                        entries = select_enrich_candidates(
                            session,
                            source="beatport",
                            budget=effective_budget,
                            now=datetime.now(timezone.utc),
                            genre_only=genre_only,
                            # C12 — drain the highest-priority rows first; the
                            # floor (default None) can hold back low-priority
                            # work without touching the Deezer sweep.
                            order_by_priority=True,
                            priority_floor=_priority_floor(),
                            # Release-watch tracks whose Deezer album genres are
                            # all non-electronic are not searched (env switch).
                            skip_out_of_scope=(
                                not genre_only and skip_non_electronic_enabled()
                            ),
                        )
                        progress["total"] = len(entries)

                        for i in range(0, len(entries), 50):
                            if stop_requested():
                                shutdown_hit = True
                                logger.warning(
                                    "enrich_catalog_beatport: worker shutting "
                                    "down; stopping before next batch, "
                                    "partial stats: %s",
                                    progress,
                                )
                                break
                            if time.monotonic() >= deadline:
                                deadline_hit = True
                                logger.warning(
                                    "enrich_catalog_beatport hit internal "
                                    "deadline (soft limit %ds - margin %ds); "
                                    "stopping before next batch, "
                                    "partial stats: %s",
                                    BEATPORT_SOFT_TIME_LIMIT,
                                    BEATPORT_DEADLINE_MARGIN,
                                    progress,
                                )
                                break
                            batch = entries[i : i + 50]
                            stats = await enrich_beatport_batch(
                                session, batch, pool, None
                            )
                            # DIGGY-APP-H: the per-batch commit retries a
                            # transient Postgres deadlock (parallel LOCAL backfill
                            # writing the same catalog rows in crossed order);
                            # DIGGY-APP-22/1Y/1N/23: a stale row, a poisoned
                            # Session or an exhausted deadlock discards THIS
                            # batch only (rolled back, stays E1-eligible) and the
                            # drain moves on. Stats count only on success.
                            if _commit_batch_or_discard(
                                session,
                                label="enrich_catalog_beatport",
                                batch_len=len(batch),
                            ):
                                progress["enriched"] += stats.get("enriched", 0)
                                progress["not_found"] += stats.get("not_found", 0)
                                progress["errors"] += stats.get("errors", 0)
                                progress["merged"] += stats.get("merged", 0)
                                progress["skipped"] += stats.get("skipped", 0)
                            else:
                                progress["errors"] += len(batch)
                            logger.info(
                                "Beatport enrich progress: %d/%d",
                                min(i + 50, progress["total"]),
                                progress["total"],
                            )
                            # E3 — the batch met a run-wide stop: the next batch
                            # would only fail (or be skipped) the same way.
                            # Same exit as the AV9 deadline: the work committed
                            # so far stays, the entries never reached are left
                            # untouched (E1-eligible), the lock is released by
                            # the caller's finally.
                            if stats.get("aborted"):
                                aborted_reason = stats["aborted"]
                                logger.warning(
                                    "enrich_catalog_beatport stopped early "
                                    "(%s); partial stats: %s",
                                    aborted_reason,
                                    progress,
                                )
                                break

            # Catch the soft limit so the run ends cleanly (status success) with
            # the partial stats flushed, and the Redis lock is released by the
            # outer `finally` — instead of propagating to a hard-limit SIGKILL
            # that skips the lock release and orphans it (constaté 2026-07-23).
            from celery.exceptions import SoftTimeLimitExceeded

            soft_limit_hit = False
            try:
                asyncio.run(_async_enrich())
            # The billiard signal raised inside a loop.run_in_executor surfaces
            # from asyncio.run as CancelledError (a BaseException in 3.13), not
            # SoftTimeLimitExceeded — DIGGY-APP-21/20. Same clean partial exit.
            except (SoftTimeLimitExceeded, asyncio.CancelledError):
                soft_limit_hit = True
                logger.warning(
                    "enrich_catalog_beatport hit soft time limit; "
                    "flushing partial stats: %s",
                    progress,
                )
            except Exception:
                logger.exception("enrich_catalog_beatport failed")
                raise

            result = dict(progress)
            result["soft_limit_hit"] = soft_limit_hit
            # Observability (AV9): a deadline exit is a SUCCESS with partial
            # work, distinguishable from a full run in crawl_logs.
            result["deadline_hit"] = deadline_hit
            result["shutdown_hit"] = shutdown_hit
            result["aborted_reason"] = aborted_reason
            # Recorded in crawl_logs so a genre-classify run is distinguishable
            # from a normal drain in monitoring (A3-01 observability).
            result["genre_only"] = genre_only
            clog.set_stats(result)
            # E3 L3 — never "success" for a drain that did no real work: a
            # run-wide stop (429, no token) or a run mostly in error is
            # recorded "degraded" and raises a Sentry warning (the 26-day
            # silent outage of 2026-11 stayed "success" throughout).
            # The daily call cap is NOT a failure: it is the deliberate
            # account guard, expected to bind in normal operation (24 h drain
            # at 550 titles/h, 1-4 calls each). Flagging it would bury the
            # real outages in daily noise — the run stays "success" with
            # aborted_reason="daily_cap" in its stats.
            if aborted_reason == DAILY_CAP_ABORT_REASON:
                logger.info(
                    "enrich_catalog_beatport: daily call cap reached, drain "
                    "paused until the next UTC day"
                )
            if aborted_reason and aborted_reason != DAILY_CAP_ABORT_REASON:
                clog.mark_degraded(f"aborted: {aborted_reason}")
            else:
                reason = silent_failure_reason(
                    result, total=result["total"], errors=result["errors"]
                )
                if reason:
                    clog.mark_degraded(reason)

    return result


# E3 L3 — proactive Beatport token renewal. The drain renews on demand, but a
# token that silently stopped refreshing (bad password, circuit open) was only
# discovered when the next drain failed. Renewing every 6 h, then proving the
# token with GET /my/account, turns that into an "error" crawl_logs row + a
# Sentry event (L1's auth module reports its own failures) hours before the
# drain needs it. Scheduled at :40 to stay clear of the drain's :00 slot.
REFRESH_BEATPORT_TOKEN_TIME_LIMIT = 120


@celery_app.task(
    name="workers.tasks.refresh_beatport_token",
    bind=True,
    soft_time_limit=90,
    time_limit=REFRESH_BEATPORT_TOKEN_TIME_LIMIT,
)
@cron_monitored(
    "workers.tasks.refresh_beatport_token",
    time_limit=REFRESH_BEATPORT_TOKEN_TIME_LIMIT,
)
def refresh_beatport_token(self):
    """Renew the Beatport API token and check it against /my/account.

    No lock: the auth module serialises renewals itself (lock:beatport_auth).
    No autoretry: a failure IS the signal; the next slot is 6 h away and the
    drain still renews on demand in between.
    """
    return _run_refresh_beatport_token(self)


def _run_refresh_beatport_token(task):
    import requests
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from beatport.auth import (
        API_BASE,
        HTTP_TIMEOUT,
        USER_AGENT,
        BeatportAuthError,
        get_auth,
    )
    from workers.crawl_logger import CrawlLogger
    from workers.db import get_engine

    engine = get_engine()
    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="beatport_auth",
            source="beatport",
            celery_task_id=task.request.id,
        ) as clog:
            auth = get_auth()
            if not auth.has_credentials():
                # Not configured (local / pre-rollout): nothing to renew, and
                # not a failure — the drain reports the missing token itself.
                stats = {"skipped": "no_credentials"}
                clog.set_stats(stats)
                return stats

            # Raises BeatportAuthError on failure → "error" row + task failure.
            renewed = auth.refresh()
            expires_in_s = max(0, int(renewed["expires_at"] - time.time()))

            # Prove the fresh token works on a real authenticated endpoint.
            token = auth.get_access_token()
            resp = requests.get(
                f"{API_BASE}/my/account",
                headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
                timeout=HTTP_TIMEOUT,
            )
            if resp.status_code != 200:
                if resp.status_code == 401:
                    # A token Beatport refuses must not be served to the drain.
                    auth.invalidate(token)
                raise BeatportAuthError(
                    f"Beatport /my/account answered HTTP {resp.status_code} "
                    "right after a token renewal"
                )

            stats = {
                "action": renewed["action"],
                "expires_in_s": expires_in_s,
                "account_ok": True,
            }
            clog.set_stats(stats)
            return stats
