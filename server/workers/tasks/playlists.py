"""Celery task: weekly discovery of editorial playlists (C15.0 — lot L4).

Orchestrates the two pure building blocks of the chantier and WRITES the outcome:

  * :mod:`workers.playlist_discovery` (L3) — enumerates the Deezer/Tidal editorial
    playlists and turns one playlist into a ``PlaylistSample`` (network I/O);
  * :mod:`workers.playlist_scoring` (L2) — freshness / relevance / decision /
    score / retirement streak (pure) + the two read-only DB loaders.

Per discovered playlist the decision is:

  * ``candidate`` → upserted into ``playlist_candidates`` for the admin. A row
    already ``dismissed``/``accepted`` is SKIPPED by the discovery passes (not
    even re-evaluated: the admin's decision is final, its ``signals`` stay as
    they were);
  * ``auto`` → when the switch ``PLAYLIST_DISCOVERY_AUTO_FOLLOW`` is on and the
    per-run cap is not reached, a ``WatchedEntity(origin='auto')`` is created
    (no ``UserFollow``: no human follows it — the ``crawl_radar`` beat crawls
    every watched row anyway) and an existing candidate flips to ``accepted``;
    otherwise it is recorded as a candidate flagged ``signals.would_auto``;
  * ``ignore`` → nothing is written (the table is not polluted).

The ``origin='auto' AND watched`` playlists are re-evaluated every run (even when
they no longer appear in the editorial lists): ``signals.low_streak`` climbs on a
low week, and once ``should_retire`` the playlist is retired (``watched=false``,
never deleted — its radar history keeps feeding the trends) when the switch is
on. ``origin='manual'`` playlists are NEVER re-evaluated nor retired.

Pass order: the re-evaluation runs FIRST (bounded: a handful of ``auto`` rows),
then the Tidal pass (bounded: a few editorial pages), then the Deezer pass LAST —
the long one (every editor account enumerated, then up to ~17 calls per playlist),
so a run cut by the deadline never starves the retirement nor Tidal.

The Deezer pass resumes where the previous run stopped: a Redis cursor
(``discover_playlists:deezer_cursor``, long TTL) holds the position in the stable
``enumerate_deezer_candidates()`` list. The pass rotates the list to start there
(an out-of-range position → 0), writes the position reached on every stop
(deadline, Deezer quota, soft time limit — the playlist not yet processed is the
first of the next run) and resets it to 0 once the pass reaches the end, so every
playlist is evaluated in turn across the weekly runs. The Redis client is the
wrapper's (the lock's); a Redis failure is never a task failure (read → 0, write
skipped with a warning).

Skeleton mirrors ``tasks/channels.py`` / ``tasks/youtube.py``: Redis
single-instance lock in the wrapper (SET NX EX + conditional release), a
``CrawlLogger`` on a sync ``Session``, small commits (one per written playlist, so
a failing playlist never costs the others), an AV9 internal monotonic deadline
checked BEFORE each playlist (module ``time`` so tests can fake it without
touching an event loop's clock), the E3 "silent failure" check at the end of the
run, and deliberately NO ``autoretry_for=(Exception,)`` (``SoftTimeLimitExceeded``
IS an ``Exception`` → that decorator turns a soft timeout into a retry loop).

Invariants honoured: a ``DeezerQuotaError`` is transient (it stops the Deezer
work of the run, the Tidal pass still runs), a ``PlaylistGoneError`` only skips
the playlist, an unavailable Tidal session only skips the Tidal work.

Beatport curation playlists (C15 lot 2) — behind the runtime switch
``PLAYLIST_DISCOVERY_BEATPORT_ENABLED`` (OFF by default). Off: no Beatport call
at all, the ``auto`` Beatport rows are not re-evaluated, the stats only gain
``beatport_enabled: false``. On: a Beatport pass runs AFTER the Deezer pass (it
never starves the existing sources; a run cut by the deadline skips it): the
relevant Beatport genres (``beatport_curation.relevant_beatport_genres``) →
their curation playlists, newest first → evaluated (release-window freshness,
Beatport has no add date) and persisted like the others, at most
``PLAYLIST_DISCOVERY_BEATPORT_MAX_EVAL`` Beatport evaluations per run
(re-evaluations included). A run-wide Beatport stop (daily cap, 429, no token)
stops the Beatport work only (stat ``beatport_stop``). With the switch on, the
Deezer pass stops ``PLAYLIST_DISCOVERY_BEATPORT_TIME_SLICE_SECONDS`` (900) before
the run deadline, exactly like on the deadline (cursor saved, stat
``deezer_sliced``), so the Beatport pass always gets its slice. The candidates
are pre-filtered on the listing's ``updated_date`` (fallback ``created_date``):
older than ``PLAYLIST_DISCOVERY_BEATPORT_MAX_AGE_DAYS`` (45) = skipped without a
call (stat ``skipped_stale_beatport``).
"""

import logging
import os
import sys
import time
from datetime import datetime, timezone

from workers.celery_app import celery_app
from workers.sentry_cron import cron_monitored

logger = logging.getLogger(__name__)

# Soft/hard limits + lock TTL. Module constants so the decorator AND the internal
# deadline guard share ONE source of truth (AV9 — never read task.soft_time_limit
# at runtime). The TTL is STRICTLY above the hard time_limit so a live run's lock
# can never expire under it; a worker killed mid-run leaves an orphan lock that
# self-heals within the TTL.
PLAYLIST_DISCOVERY_SOFT_TIME_LIMIT = 3000
PLAYLIST_DISCOVERY_TIME_LIMIT = 3300
PLAYLIST_DISCOVERY_LOCK_TTL = 3900

# AV9 — margin (seconds) subtracted from the soft limit to build an internal
# monotonic deadline checked before each playlist. billiard's
# SoftTimeLimitExceeded can be swallowed before reaching the task's except clause
# (DIGGY-APP-J) → the deadline exits cleanly WITHOUT depending on signal delivery;
# the SoftTimeLimitExceeded catch stays in place as defense in depth.
PLAYLIST_DISCOVERY_DEADLINE_MARGIN = int(
    os.environ.get("PLAYLIST_DISCOVERY_DEADLINE_MARGIN", "120")
)

# Defaults of the two runtime switches (read at RUNTIME so a `docker compose up -d`
# applies a change without a code redeploy). Auto-follow + retirement are OFF on
# the first rollout: the run only records candidates (and flags would_auto).
PLAYLIST_DISCOVERY_DEFAULT_AUTO_FOLLOW = "0"
PLAYLIST_DISCOVERY_DEFAULT_MAX_AUTO_PER_RUN = 10
# Beatport curation pass (C15 lot 2): OFF by default, so a deploy changes nothing
# until the switch is set; per-run cap on Beatport evaluations.
PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_ENABLED = "0"
PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_MAX_EVAL = 200
# Seconds of the run reserved for the Beatport pass (switch on only): the Deezer
# pass stops at ``deadline - slice`` (cursor saved, resumed next week) so the
# Beatport pass always gets to run. <= 0 = no reserved slice.
PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_TIME_SLICE_SECONDS = 900

TASK_TYPE = "discover_playlists"

# Deezer pass resume cursor (see module docstring). Long TTL so a forgotten key
# eventually vanishes, far above the weekly cadence.
DEEZER_CURSOR_KEY = "discover_playlists:deezer_cursor"
DEEZER_CURSOR_TTL = 90 * 24 * 3600


def _auto_follow_enabled() -> bool:
    raw = os.environ.get(
        "PLAYLIST_DISCOVERY_AUTO_FOLLOW", PLAYLIST_DISCOVERY_DEFAULT_AUTO_FOLLOW
    )
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _beatport_enabled() -> bool:
    raw = os.environ.get(
        "PLAYLIST_DISCOVERY_BEATPORT_ENABLED",
        PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_ENABLED,
    )
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _beatport_time_slice() -> int:
    try:
        return int(
            os.environ.get(
                "PLAYLIST_DISCOVERY_BEATPORT_TIME_SLICE_SECONDS",
                str(PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_TIME_SLICE_SECONDS),
            )
        )
    except ValueError:
        return PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_TIME_SLICE_SECONDS


def _beatport_max_eval() -> int:
    try:
        return max(
            int(
                os.environ.get(
                    "PLAYLIST_DISCOVERY_BEATPORT_MAX_EVAL",
                    str(PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_MAX_EVAL),
                )
            ),
            0,
        )
    except ValueError:
        return PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_MAX_EVAL


def _max_auto_per_run() -> int:
    try:
        return int(
            os.environ.get(
                "PLAYLIST_DISCOVERY_MAX_AUTO_PER_RUN",
                str(PLAYLIST_DISCOVERY_DEFAULT_MAX_AUTO_PER_RUN),
            )
        )
    except ValueError:
        return PLAYLIST_DISCOVERY_DEFAULT_MAX_AUTO_PER_RUN


@celery_app.task(
    name="workers.tasks.discover_playlists",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,): SoftTimeLimitExceeded IS an
    # Exception, so that decorator would turn a soft timeout into a retry loop.
    # The Redis lock + per-playlist commits + the internal deadline guard are what
    # bound the run.
    soft_time_limit=PLAYLIST_DISCOVERY_SOFT_TIME_LIMIT,
    time_limit=PLAYLIST_DISCOVERY_TIME_LIMIT,
)
@cron_monitored(
    "workers.tasks.discover_playlists", time_limit=PLAYLIST_DISCOVERY_TIME_LIMIT
)
def discover_playlists(self):
    """Weekly: discover editorial playlists, record candidates, follow/retire
    the ``auto`` ones (C15.0).

    Single-instance: a Redis lock skips the run if another one is still in flight.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:discover_playlists"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=PLAYLIST_DISCOVERY_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "discover_playlists already running (task %s), skipping", holder
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_discover_playlists(self, r)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _run_discover_playlists(task, redis_client=None):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger, silent_failure_reason
    from workers.db import get_engine

    engine = get_engine()

    # AV9 internal deadline (see PLAYLIST_DISCOVERY_DEADLINE_MARGIN).
    deadline = (
        time.monotonic()
        + PLAYLIST_DISCOVERY_SOFT_TIME_LIMIT
        - PLAYLIST_DISCOVERY_DEADLINE_MARGIN
    )
    auto_follow = _auto_follow_enabled()
    max_auto = _max_auto_per_run()
    beatport_enabled = _beatport_enabled()

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session, task_type=TASK_TYPE, celery_task_id=task.request.id
        ) as clog:
            stats = _new_stats(auto_follow, beatport_enabled)
            with Session(engine) as session:
                try:
                    _discover(
                        session,
                        stats,
                        deadline=deadline,
                        auto_follow=auto_follow,
                        max_auto=max_auto,
                        redis_client=redis_client,
                        beatport_enabled=beatport_enabled,
                        beatport_max_eval=_beatport_max_eval(),
                        beatport_time_slice=_beatport_time_slice(),
                    )
                except SoftTimeLimitExceeded:
                    # The signal reached the task despite the deadline guard: every
                    # written playlist is already committed. Drop the in-flight one
                    # and return normally (no autoretry, no DLQ) — the next weekly
                    # run picks up where this one stopped.
                    session.rollback()
                    logger.warning(
                        "discover_playlists: cut by soft time limit "
                        "(committed work kept, next run resumes)"
                    )
                    stats["status"] = "interrupted"
            clog.set_stats(stats)
            reason = silent_failure_reason(
                stats, total=stats["evaluated"], errors=stats["errors"]
            )
            if reason:
                clog.mark_degraded(reason)

    return stats


def _new_stats(auto_follow: bool, beatport_enabled: bool = False) -> dict:
    stats = {
        "enumerated_deezer": 0,
        "enumerated_tidal": 0,
        "evaluated": 0,
        "candidates_new": 0,
        "candidates_updated": 0,
        "auto_created": 0,
        "would_auto": 0,
        "auto_reevaluated": 0,
        "retired": 0,
        "skipped_gone": 0,
        "deezer_quota_stop": False,
        "tidal_unavailable": False,
        "errors": 0,
        "deadline_hit": False,
        "deezer_cursor_start": None,
        "deezer_cursor_end": None,
        "auto_follow_enabled": auto_follow,
        "beatport_enabled": beatport_enabled,
    }
    if beatport_enabled:
        # Switch off: only the key above is added (the run is otherwise unchanged).
        stats.update(
            {
                "enumerated_beatport": 0,
                "evaluated_beatport": 0,
                "beatport_stop": False,
                "skipped_stale_beatport": 0,
                "deezer_sliced": False,
            }
        )
    return stats


class _DeadlineHit(Exception):
    """Internal control flow: the AV9 deadline was reached, stop the run."""


class _PassDeadlineHit(Exception):
    """Internal control flow: a pass-level (earlier) deadline was reached — stop
    that pass only, the run goes on (the Deezer pass leaving the Beatport slice)."""


def _discover(
    session,
    stats,
    *,
    deadline,
    auto_follow,
    max_auto,
    now=None,
    redis_client=None,
    beatport_enabled=False,
    beatport_max_eval=PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_MAX_EVAL,
    beatport_time_slice=PLAYLIST_DISCOVERY_DEFAULT_BEATPORT_TIME_SLICE_SECONDS,
):
    """Core of the run, on a sync ``Session`` (injectable in tests).

    ``redis_client`` holds the Deezer resume cursor (``None`` = no cursor: the
    Deezer pass starts at 0 and nothing is written) and the Beatport genre-list
    cache. ``beatport_enabled`` False = no Beatport work at all (``stats`` then
    comes from ``_new_stats(..., beatport_enabled=False)``) and the Deezer pass
    keeps the run deadline; True with ``beatport_time_slice`` > 0 = the Deezer
    pass stops ``beatport_time_slice`` seconds before the run deadline.

    Mutates ``stats`` in place (so a soft-limit interruption still reports the
    progress made) and returns it.
    """
    from workers import playlist_discovery as pd
    from workers import playlist_scoring as ps
    from workers import source_clients as sc

    if now is None:
        now = datetime.now(timezone.utc)

    ctx = {
        "now": now,
        "deadline": deadline,
        "auto_follow": auto_follow,
        "max_auto": max_auto,
        "profile": ps.load_genre_profile(session, now=now),
        "album_cache": {},
        "tidal_session": None,
        "tidal_tried": False,
        "beatport_enabled": beatport_enabled,
        "beatport_max_eval": beatport_max_eval,
        # Earlier deadline of the Deezer pass only (None = the run deadline).
        "deezer_deadline": (
            deadline - beatport_time_slice
            if beatport_enabled and beatport_time_slice > 0
            else None
        ),
    }

    def tidal_session():
        # Opened lazily, at most once per run; unavailable → the Tidal work is
        # skipped (stat), never a task failure.
        if not ctx["tidal_tried"]:
            ctx["tidal_tried"] = True
            try:
                ctx["tidal_session"] = sc._get_tidal_session()
            except Exception:
                logger.warning(
                    "discover_playlists: Tidal session unavailable, Tidal work "
                    "skipped",
                    exc_info=True,
                )
                stats["tidal_unavailable"] = True
        return ctx["tidal_session"]

    def fetch(source, external_id):
        if source == "deezer":
            return pd.evaluate_deezer_playlist(external_id, ctx["album_cache"])
        if source == "beatport":
            return pd.evaluate_beatport_playlist(external_id)
        tsession = tidal_session()
        if tsession is None:
            return None
        return pd.evaluate_tidal_playlist(tsession, external_id)

    try:
        # e. Re-evaluation of the auto playlists FIRST (bounded, never starved).
        _reevaluate_auto(session, stats, ctx, fetch, sc)

        # Known ids to skip in the discovery passes: candidates already decided by
        # the admin, and every watched_entities row (watched or retired, manual or
        # auto — the auto ones are re-evaluated above, a retired one must not be
        # resurrected as a candidate).
        skip = _load_skip_set(session)

        # b. Tidal pass FIRST (bounded: a few editorial pages), so a Deezer pass
        # cut by the deadline never starves it.
        tsession = tidal_session()
        if tsession is not None:
            try:
                tidal_ids = pd.enumerate_tidal_candidates(tsession)
            except _soft_limit_type():
                raise
            except Exception:
                logger.exception("discover_playlists: Tidal enumeration failed")
                stats["errors"] += 1
                tidal_ids = []
            stats["enumerated_tidal"] = len(tidal_ids)
            _discovery_pass(session, stats, ctx, fetch, sc, "tidal", tidal_ids, skip)

        # c. Deezer pass (long), resumed from the Redis cursor — last of the
        # pre-C15 sources, only the opt-in Beatport pass comes after it.
        if not stats["deezer_quota_stop"]:
            try:
                deezer_ids = pd.enumerate_deezer_candidates()
            except sc.DeezerQuotaError:
                logger.warning(
                    "discover_playlists: Deezer quota hit during enumeration, "
                    "Deezer pass stopped"
                )
                stats["deezer_quota_stop"] = True
                deezer_ids = None
            except _soft_limit_type():
                raise
            except Exception:
                logger.exception("discover_playlists: Deezer enumeration failed")
                stats["errors"] += 1
                deezer_ids = None
            if deezer_ids is not None:
                # A failed enumeration leaves the cursor untouched (nothing was
                # walked: the next run resumes at the same position).
                stats["enumerated_deezer"] = len(deezer_ids)
                _deezer_pass(
                    session, stats, ctx, fetch, sc, deezer_ids, skip, redis_client
                )

        # d. Beatport pass (switch on) AFTER Deezer: it never starves the existing
        # sources; a run cut by the deadline above never reaches it.
        if ctx["beatport_enabled"] and not stats["beatport_stop"]:
            _beatport_pass(session, stats, ctx, fetch, sc, skip, redis_client)
    except _DeadlineHit:
        stats["deadline_hit"] = True
        logger.warning(
            "discover_playlists hit internal deadline (soft %ds - margin %ds); "
            "stopping (committed work kept, next run resumes)",
            PLAYLIST_DISCOVERY_SOFT_TIME_LIMIT,
            PLAYLIST_DISCOVERY_DEADLINE_MARGIN,
        )

    logger.info("discover_playlists: %s", stats)
    return stats


def _soft_limit_type():
    """``SoftTimeLimitExceeded`` (an ``Exception``): must never be swallowed by a
    per-playlist ``except Exception``."""
    from celery.exceptions import SoftTimeLimitExceeded

    return SoftTimeLimitExceeded


def _beatport_stop_types():
    """Run-wide Beatport stops: the raw ``BeatportStopError`` (enumeration, genre
    list) and its playlist-level translation ``BeatportUnavailableError``."""
    from workers.async_http import BeatportStopError
    from workers.source_clients import BeatportUnavailableError

    return (BeatportStopError, BeatportUnavailableError)


def _beatport_budget_left(stats, ctx) -> bool:
    return stats["evaluated_beatport"] < ctx["beatport_max_eval"]


def _beatport_pass(session, stats, ctx, fetch, sc, skip, redis_client):
    """Beatport curation discovery: relevant genres → their curation playlists
    (newest first) → evaluated + persisted like Deezer/Tidal. A run-wide stop
    ends the Beatport work only."""
    from workers import beatport_curation as bc
    from workers import playlist_discovery as pd

    if not _beatport_budget_left(stats, ctx):
        return
    try:
        genres = bc.relevant_beatport_genres(session, redis_client=redis_client)
        ids, skipped_stale = pd.enumerate_beatport_candidates(
            [gid for gid, _name in genres], now=ctx["now"]
        )
    except _beatport_stop_types() as e:
        logger.warning(
            "discover_playlists: Beatport unavailable during enumeration (%s), "
            "Beatport pass stopped",
            getattr(e, "reason", e),
        )
        stats["beatport_stop"] = True
        return
    except _soft_limit_type():
        raise
    except Exception:
        logger.exception("discover_playlists: Beatport enumeration failed")
        stats["errors"] += 1
        return
    stats["enumerated_beatport"] = len(ids)
    stats["skipped_stale_beatport"] = skipped_stale
    _discovery_pass(session, stats, ctx, fetch, sc, "beatport", ids, skip)


def _check_deadline(ctx, pass_deadline=None):
    """Run deadline → ``_DeadlineHit`` (stops the run); an optional earlier
    ``pass_deadline`` → ``_PassDeadlineHit`` (stops the calling pass only)."""
    now = time.monotonic()
    if now >= ctx["deadline"]:
        raise _DeadlineHit()
    if pass_deadline is not None and now >= pass_deadline:
        raise _PassDeadlineHit()


def _load_skip_set(session) -> set:
    from models import PlaylistCandidate, WatchedEntity
    from sqlalchemy import select

    skip = {
        (src, str(ext))
        for src, ext in session.execute(
            select(PlaylistCandidate.source, PlaylistCandidate.external_id).where(
                PlaylistCandidate.state.in_(("dismissed", "accepted"))
            )
        ).all()
    }
    # watched_entities.external_id is globally unique: key it source-agnostically
    # too, so an id already watched under any source is never re-created.
    for src, ext in session.execute(
        select(WatchedEntity.source, WatchedEntity.external_id)
    ).all():
        skip.add((src, str(ext)))
        skip.add(("*", str(ext)))
    return skip


def _evaluate(session, sample, ctx) -> dict:
    """Score a sample (L2) → the ``signals`` snapshot persisted with the row."""
    from workers import playlist_scoring as ps

    now = ctx["now"]
    fresh = ps.compute_freshness(sample, now)
    isrcs = [t.isrc for t in sample.tracks if t.isrc]
    genres = ps.load_catalog_genres_by_isrc(session, isrcs)
    rel = ps.compute_relevance(isrcs, genres, ctx["profile"])
    decision = ps.decide(fresh, rel, sample.fans)
    return {
        "freshness": fresh["freshness"],
        "adds_window": fresh["adds_window"],
        "dated_in_window": fresh["dated_in_window"],
        "relevance": rel["relevance"],
        "matched": rel["matched"],
        "with_genres": rel["with_genres"],
        "fans": sample.fans,
        "decision": decision,
        "score": ps.score(fresh, rel, sample.fans),
        "evaluated_at": now.isoformat(),
        "_freshness_info": fresh,
    }


def _trunc(value):
    """String(255) column value: None for an empty value, else truncated."""
    return value[:255] if value else None


def _public(signals: dict) -> dict:
    return {k: v for k, v in signals.items() if not k.startswith("_")}


def _read_deezer_cursor(redis_client) -> int:
    """Stored Deezer resume position; 0 when absent, unreadable or Redis down."""
    if redis_client is None:
        return 0
    try:
        raw = redis_client.get(DEEZER_CURSOR_KEY)
        return int(raw) if raw is not None else 0
    except Exception:
        logger.warning(
            "discover_playlists: Deezer cursor unreadable, starting at 0",
            exc_info=True,
        )
        return 0


def _write_deezer_cursor(redis_client, position: int) -> None:
    """Persist the Deezer resume position; a Redis failure is only a warning."""
    if redis_client is None:
        return
    try:
        redis_client.set(DEEZER_CURSOR_KEY, position, ex=DEEZER_CURSOR_TTL)
    except Exception:
        logger.warning(
            "discover_playlists: Deezer cursor not saved (position %d)",
            position,
            exc_info=True,
        )


def _deezer_pass(session, stats, ctx, fetch, sc, ids, skip, redis_client):
    """Deezer discovery pass rotated to start at the stored cursor; writes the
    position reached on every stop (deadline / soft limit / quota), 0 once the
    end of the list is reached."""
    n = len(ids)
    start = _read_deezer_cursor(redis_client)
    if not 0 <= start < n:
        start = 0
    stats["deezer_cursor_start"] = start
    rotated = list(ids[start:]) + list(ids[:start])
    # Index (in ``rotated``) of the playlist being handled: on a stop it is the
    # one NOT processed yet, i.e. where the next run must resume.
    progress = {"index": 0}

    def _reached() -> int:
        return (start + progress["index"]) % n if n else 0

    try:
        _discovery_pass(
            session,
            stats,
            ctx,
            fetch,
            sc,
            "deezer",
            rotated,
            skip,
            progress,
            pass_deadline=ctx.get("deezer_deadline"),
        )
    except (_DeadlineHit, _soft_limit_type()):
        stats["deezer_cursor_end"] = _reached()
        _write_deezer_cursor(redis_client, stats["deezer_cursor_end"])
        raise
    except _PassDeadlineHit:
        # The Beatport slice starts: stop exactly like on the run deadline
        # (cursor at the playlist not processed yet), but let the run go on.
        logger.warning(
            "discover_playlists: Deezer pass stopped to leave the Beatport time "
            "slice (cursor saved, next run resumes)"
        )
        stats["deezer_sliced"] = True
        stats["deezer_cursor_end"] = _reached()
        _write_deezer_cursor(redis_client, stats["deezer_cursor_end"])
        return
    stats["deezer_cursor_end"] = _reached() if stats["deezer_quota_stop"] else 0
    _write_deezer_cursor(redis_client, stats["deezer_cursor_end"])


def _discovery_pass(
    session, stats, ctx, fetch, sc, source, ids, skip, progress=None,
    pass_deadline=None,
):
    """Evaluate + persist each discovered playlist of one source.

    ``progress`` (optional dict) receives the index of the playlist being
    handled, so a caller can tell where the pass stopped. ``pass_deadline``
    (optional, monotonic) stops this pass only (``_PassDeadlineHit``).
    """
    for index, external_id in enumerate(ids):
        if progress is not None:
            progress["index"] = index
        external_id = str(external_id)
        if (source, external_id) in skip or ("*", external_id) in skip:
            continue
        if source == "deezer" and stats["deezer_quota_stop"]:
            break
        if source == "beatport" and (
            stats["beatport_stop"] or not _beatport_budget_left(stats, ctx)
        ):
            break
        _check_deadline(ctx, pass_deadline)
        try:
            if source == "beatport":
                # Counted per attempt: the cap bounds the API calls, not the
                # successes.
                stats["evaluated_beatport"] += 1
            sample = fetch(source, external_id)
            if sample is None:  # Tidal session unavailable
                break
            signals = _evaluate(session, sample, ctx)
            stats["evaluated"] += 1
            _persist_decision(session, stats, ctx, sample, signals)
            session.commit()
            skip.add((source, external_id))
        except sc.PlaylistGoneError:
            session.rollback()
            stats["skipped_gone"] += 1
        except sc.DeezerQuotaError:
            session.rollback()
            logger.warning(
                "discover_playlists: Deezer quota hit on %s, Deezer pass stopped",
                external_id,
            )
            stats["deezer_quota_stop"] = True
            break
        except _beatport_stop_types() as e:
            session.rollback()
            logger.warning(
                "discover_playlists: Beatport unavailable (%s) on %s, Beatport "
                "pass stopped",
                getattr(e, "reason", e),
                external_id,
            )
            stats["beatport_stop"] = True
            break
        except _soft_limit_type():
            raise
        except Exception:
            session.rollback()
            logger.exception(
                "discover_playlists: %s playlist %s failed (skipped)",
                source,
                external_id,
            )
            stats["errors"] += 1


def _persist_decision(session, stats, ctx, sample, signals):
    decision = signals["decision"]
    if decision == "ignore":
        return
    if decision == "auto":
        if ctx["auto_follow"] and stats["auto_created"] < ctx["max_auto"]:
            _create_auto_entity(session, ctx, sample, signals)
            stats["auto_created"] += 1
            return
        signals = {**signals, "would_auto": True}
        stats["would_auto"] += 1
    _upsert_candidate(session, stats, ctx, sample, signals)


def _upsert_candidate(session, stats, ctx, sample, signals):
    """Insert a 'candidate' row, or refresh an existing one WITHOUT ever touching
    its state (a dismissed/accepted decision belongs to the admin)."""
    from models import PlaylistCandidate
    from sqlalchemy import select

    row = session.execute(
        select(PlaylistCandidate).where(
            PlaylistCandidate.source == sample.source,
            PlaylistCandidate.external_id == sample.external_id,
        )
    ).scalar_one_or_none()
    payload = _public(signals)
    if row is None:
        session.add(
            PlaylistCandidate(
                source=sample.source,
                external_id=sample.external_id,
                title=_trunc(sample.title),
                owner=_trunc(sample.owner),
                track_count=sample.track_count,
                fans=sample.fans,
                state="candidate",
                score=signals["score"],
                signals=payload,
                first_seen_at=ctx["now"],
                last_evaluated_at=ctx["now"],
            )
        )
        stats["candidates_new"] += 1
        return
    row.signals = payload
    row.score = signals["score"]
    row.last_evaluated_at = ctx["now"]
    if row.state == "candidate":
        # Descriptive metadata only follows the platform while still undecided.
        row.title = _trunc(sample.title)
        row.owner = _trunc(sample.owner)
        row.track_count = sample.track_count
        row.fans = sample.fans
    stats["candidates_updated"] += 1


def _create_auto_entity(session, ctx, sample, signals):
    """Follow an ``auto`` playlist: a WatchedEntity with origin='auto' (no
    UserFollow — the crawl_radar beat crawls every watched row) + flip an existing
    candidate to 'accepted'."""
    from models import PlaylistCandidate, WatchedEntity
    from sqlalchemy import select

    now = ctx["now"]
    session.add(
        WatchedEntity(
            source=sample.source,
            external_id=sample.external_id,
            type="playlist",
            title=_trunc(sample.title),
            owner=_trunc(sample.owner),
            track_count=sample.track_count,
            origin="auto",
            watched=True,
            created_at=now,
            signals={**_public(signals), "low_streak": 0},
        )
    )
    row = session.execute(
        select(PlaylistCandidate).where(
            PlaylistCandidate.source == sample.source,
            PlaylistCandidate.external_id == sample.external_id,
        )
    ).scalar_one_or_none()
    if row is not None:
        row.signals = _public(signals)
        row.score = signals["score"]
        row.last_evaluated_at = now
        if row.state == "candidate":
            row.state = "accepted"
            row.decided_at = now


def _reevaluate_auto(session, stats, ctx, fetch, sc):
    """Re-score every ``origin='auto' AND watched`` playlist, bump its low streak,
    retire it (switch on) once ``should_retire``. Manual rows are never read."""
    from models import WatchedEntity
    from sqlalchemy import select
    from workers import playlist_scoring as ps

    rows = session.execute(
        select(WatchedEntity.id, WatchedEntity.source, WatchedEntity.external_id)
        .where(WatchedEntity.origin == "auto", WatchedEntity.watched.is_(True))
        .order_by(WatchedEntity.id)
    ).all()

    sources = ("deezer", "tidal")
    if ctx.get("beatport_enabled"):
        sources += ("beatport",)
    for entity_id, source, external_id in rows:
        if source not in sources:
            continue
        if source == "deezer" and stats["deezer_quota_stop"]:
            continue
        if source == "tidal" and stats["tidal_unavailable"]:
            continue
        if source == "beatport" and (
            stats["beatport_stop"] or not _beatport_budget_left(stats, ctx)
        ):
            continue
        _check_deadline(ctx)
        try:
            if source == "beatport":
                stats["evaluated_beatport"] += 1
            sample = fetch(source, str(external_id))
            if sample is None:  # Tidal session unavailable
                continue
            signals = _evaluate(session, sample, ctx)
            stats["evaluated"] += 1
            stats["auto_reevaluated"] += 1
            entity = session.get(WatchedEntity, entity_id)
            # Re-check under the fresh row: a human may have followed it
            # (origin reset to 'manual') since the worklist was read.
            if entity is None or entity.origin != "auto" or not entity.watched:
                session.rollback()
                continue
            previous = entity.signals or {}
            streak = ps.next_low_streak(
                previous.get("low_streak"), signals["_freshness_info"]
            )
            new_signals = {**_public(signals), "low_streak": streak}
            if ps.should_retire(streak) and ctx["auto_follow"]:
                entity.watched = False
                new_signals["retired_at"] = ctx["now"].isoformat()
                stats["retired"] += 1
            # Reassign (never mutate in place): plain JSON columns do not track
            # in-place changes.
            entity.signals = new_signals
            session.commit()
        except sc.PlaylistGoneError:
            session.rollback()
            stats["skipped_gone"] += 1
        except sc.DeezerQuotaError:
            session.rollback()
            logger.warning(
                "discover_playlists: Deezer quota hit re-evaluating %s, Deezer "
                "work stopped",
                external_id,
            )
            stats["deezer_quota_stop"] = True
        except _beatport_stop_types() as e:
            session.rollback()
            logger.warning(
                "discover_playlists: Beatport unavailable (%s) re-evaluating %s, "
                "Beatport work stopped",
                getattr(e, "reason", e),
                external_id,
            )
            stats["beatport_stop"] = True
        except _soft_limit_type():
            raise
        except Exception:
            session.rollback()
            logger.exception(
                "discover_playlists: re-evaluation of %s playlist %s failed",
                source,
                external_id,
            )
            stats["errors"] += 1
