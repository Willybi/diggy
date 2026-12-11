"""Celery task: nightly artist → YouTube channel linking (C14.b, C14.d).

Links artists to their YouTube channel with NO human intervention when the evidence
is safe, and queues every doubtful case as a ``channel_link_proposals`` row (« à
valider ») for the admin. Since C14.d L6 the run combines FOUR sources, the
decision itself living in the PURE module :mod:`workers.channel_link_rules`
(project invariant #4 — when in doubt propose, never link wrongly):

  * Wikidata — Deezer artist id (``P2722``) → every ``P2397`` + the MusicBrainz
    (``P434``) and Discogs (``P1953``) ids, ONE grouped SPARQL query per batch
    (:func:`workers.artist_channel_resolve.wikidata_links_by_deezer_ids`);
  * MusicBrainz — per artist, through the Wikidata mbid when there is one, else
    the Deezer artist URL (STRICT 1 req/s);
  * Discogs — only when neither Wikidata nor MusicBrainz yields a pick and a
    Discogs id is known (``DISCOGS_TOKEN`` absent = source ignored);
  * the sets — the channels hosting the YouTube videos of the artist's DJ sets
    (:mod:`workers.channel_set_evidence`, after a bounded back-fill of
    ``sets.channel_external_id``).

MusicBrainz / Discogs give URLs: their handles / usernames are resolved to « UC… »
ids (:func:`workers.youtube.resolve_channel_refs`), then ``channels.list`` gives
every candidate channel's title and subscriber count (Topic / VEVO / secondary
channels are told apart there). ``search.list`` is NEVER called here.

Run order (AV9 deadline checked before each step / batch):

  a. :func:`_sync_auto_watch` — LINKING is not WATCHING (C14.d L2): an auto-linked
     channel is watched only while its artist is tier 1 of the cohort; the sync
     follows the tier on the rows the task manages (``signals.auto_managed``, or a
     legacy ``signals.method == 'wikidata_deezer'``), except a row frozen by an
     admin toggle (``signals.watch_manual``) or ``excluded``;
  b. back-fill of ``sets.channel_external_id`` (``CHANNEL_SET_FILL_MAX_UNITS``);
  c. worklist: the non-excluded cohort (tier then id), then the « rest » — artists
     OUT of the cohort, not masked, with at least one DJ link on a reliable set.
     Already-linked artists ARE included (a replacement can be proposed); an
     artist carrying an admin dismiss marker (``channels`` row without
     ``external_id``) is skipped;
  d. per-artist Redis dedup ``yt:chanlink:v1:{artist_id}`` (value = the decision
     reason, TTL ``CHANNEL_LINK_DEDUP_TTL``, ~60 days); a source outage records
     NOTHING (the artist is retried next run); fail-open. In ``shadow`` an ``auto``
     link decision is NOT deduped either (proposal written or ``cap_deferred``):
     the artist is re-evaluated each night (its pending proposal refreshed,
     outcome ``updated``) so the first ``live`` run still creates the link;
     ``review`` / ``replace`` / ``none`` keep the dedup;
  e. sources + decision per batch of ``CHANNEL_AUTOLINK_BATCH`` artists;
  f. application — ``live`` + ``auto`` + ``link`` → the channel is upserted
     (``signals.method`` = the decision reason, watched per the tier rule and the
     watched cap); every ``review``, every ``replace`` and, in ``shadow``, every
     ``auto`` → a pending proposal. A ``rejected`` proposal is never resurrected,
     an ``accepted`` one never overwritten. A ``live`` ``auto`` link whose exact
     proposal (same artist, same channel) was ``rejected`` by the admin is NOT
     created (stat ``auto_blocked_rejected``, deduped — the human decision is
     final for that channel; a rejection of another channel does not block; in
     shadow the rejected row is simply kept). When ``live`` creates or confirms an
     artist's link, the PENDING proposal of that artist for that same channel
     (e.g. left by a shadow night) turns ``accepted`` (+ ``decided_at``) in the same
     transaction; its other proposals and decided rows are untouched;
  g. organizer channels (multi-artist venues / radios) → ``review`` proposals only.
     EXECUTED right after b. (before the artist loop c.–f.): DB only, seconds, and
     the MusicBrainz-paced artist loop always runs to the deadline.

Mode ``CHANNEL_AUTOLINK_MODE`` (read at run time): ``shadow`` (DEFAULT, any unknown
value) creates or changes NO channel from a decision — an ``auto`` decision is
written as a pending proposal with ``decision='auto'`` so the admin can judge the
precision first; ``live`` applies them. The watch sync runs in both modes.

Bounds, all read at RUN time from the env (a ``docker compose up -d`` applies them):

  * ``CHANNEL_AUTOLINK_MAX_PER_RUN`` (default 2000) caps the auto links created per
    run (in shadow: the ``auto`` proposals); 0 makes the whole task a no-op kill
    switch (the watch sync included);
  * ``CHANNEL_AUTOLINK_MAX_WATCHED_PER_RUN`` (default 100) caps channels created
    watched + backfills launched (sync promotions included);
  * ``CHANNEL_AUTOLINK_YT_UNITS_PER_RUN`` (default 500) = the run's YouTube quota
    budget, shared by the back-fill, the handle resolutions and ``channels.list``.
    Reached (or a ``YouTubeQuotaError``) → the artist loop stops cleanly; the
    organizer step, which spends no quota, still runs.

Skeleton mirrors ``tasks/youtube.py``: a Redis single-instance lock in the wrapper
(SET NX EX + conditional release), a ``CrawlLogger`` on a sync ``Session`` (status
``degraded`` when most artists failed on a source outage), one commit per batch, an
AV9 internal monotonic deadline (module ``time`` so it is fakeable in tests) and
deliberately NO ``autoretry_for=(Exception,)`` (``SoftTimeLimitExceeded`` IS an
``Exception``). No ``YOUTUBE_API_KEY`` → the artist decisions are skipped (no
channel info = nothing to decide on), nothing is deduped.
"""

import asyncio
import logging
import math
import os
import sys
import time

from workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# Soft/hard limits + lock TTL. Extracted as module constants so the decorator AND
# the internal deadline guard share ONE source of truth (AV9 — never read
# task.soft_time_limit at runtime). The TTL is STRICTLY above the hard time_limit so
# a live run's lock can never expire under it; a worker killed mid-run leaves an
# orphan lock that self-heals within the TTL.
# 2 h window (04:30 → 06:30): the artist loop is MusicBrainz-bound (~40 % of MB
# calls answered 503 in prod on 2026-12-11, whatever our pacing), so a 30 min
# window only covered ~120 artists/run — a ~30k first pass would have taken months.
CHANNEL_AUTOLINK_SOFT_TIME_LIMIT = 7200
CHANNEL_AUTOLINK_TIME_LIMIT = 7500
CHANNEL_AUTOLINK_LOCK_TTL = 7800

# AV9 — margin (seconds) subtracted from the soft limit to build an internal
# monotonic deadline checked before each batch AND before each MusicBrainz call (a
# batch of 100 artists at MB's strict 1 req/s lasts longer than the margin, so the
# batch is truncated rather than run to the end).
CHANNEL_AUTOLINK_DEADLINE_MARGIN = int(
    os.environ.get("CHANNEL_AUTOLINK_DEADLINE_MARGIN", "120")
)

# Cap on auto links CREATED per run (in shadow: auto proposals written). 0 = a safe
# no-op kill switch. Env-overridable (no code deploy).
CHANNEL_AUTOLINK_DEFAULT_MAX_PER_RUN = 2000

# Cap on the quota-spending side of a run (C14.d): channels created WATCHED +
# historical backfills launched (sync promotions included). Past it a tier-1 channel
# is created NOT watched and promoted by the watch sync on a later night.
# Env-overridable (CHANNEL_AUTOLINK_MAX_WATCHED_PER_RUN).
CHANNEL_AUTOLINK_DEFAULT_MAX_WATCHED_PER_RUN = 100

# YouTube Data API units the run may spend (back-fill + handle lookups +
# channels.list). The 10 000 daily units are SHARED with the other YouTube tasks.
CHANNEL_AUTOLINK_DEFAULT_YT_UNITS_PER_RUN = 500

# Units of the run's YouTube budget the sets back-fill may take (1 unit / 50 videos).
CHANNEL_SET_FILL_DEFAULT_MAX_UNITS = 200

# CHANNEL_AUTOLINK_MODE values. Anything but "live" reads as shadow (the safe side).
MODE_SHADOW = "shadow"
MODE_LIVE = "live"

# The resolver's method tag: identifies the auto-linked rows created before the
# explicit ``signals.auto_managed`` flag existed (legacy rows, C14.b v2).
AUTOLINK_METHOD = "wikidata_deezer"

# Per-artist decision dedup TTL (~60 days): an artist already decided on is not
# re-queried every night. Env-tunable.
CHANNEL_LINK_DEDUP_TTL = int(
    os.environ.get("CHANNEL_LINK_DEDUP_TTL", str(60 * 24 * 3600))
)

# Artists per batch: one grouped Wikidata query, then MusicBrainz per artist, one
# channels.list round (≤ 50 ids per unit), one commit.
CHANNEL_AUTOLINK_BATCH = int(os.environ.get("CHANNEL_AUTOLINK_BATCH", "100"))

# Spacing (seconds) between the historical backfills dispatched for the channels
# created by a run, so they do not all land on the worker's slots at once.
CHANNEL_AUTOLINK_BACKFILL_STAGGER = int(
    os.environ.get("CHANNEL_AUTOLINK_BACKFILL_STAGGER", "30")
)

# Chunk size for the batched Redis MGET dedup read (cheap pre-filter).
_DEDUP_MGET_CHUNK = 500

# channels.list accepts ≤ 50 ids per call (1 unit).
_CHANNELS_PER_INFO_CALL = 50

# Worst-case quota cost of resolving one YouTube URL ref (resolve_channel_refs):
# a « UC… » id is free, a handle / username 1 unit, a /c/ name up to 2.
_REF_COST = {"channel_id": 0, "handle": 1, "user": 1, "custom": 2}

# subject_key column width (ChannelLinkProposal).
_SUBJECT_KEY_MAX = 300


@celery_app.task(
    name="workers.tasks.autolink_official_channels",
    bind=True,
    # Deliberately NO autoretry_for=(Exception,): SoftTimeLimitExceeded IS an
    # Exception, so that decorator would turn a soft timeout into a retry loop (same
    # footgun as the youtube/sets/artist tasks). The Redis lock + per-batch inline
    # commits + the internal deadline guard are what bound the run.
    soft_time_limit=CHANNEL_AUTOLINK_SOFT_TIME_LIMIT,
    time_limit=CHANNEL_AUTOLINK_TIME_LIMIT,
)
def autolink_official_channels(self):
    """Nightly: link artists to their YouTube channel, or propose it (C14.b, C14.d).

    Single-instance: a Redis lock skips the run if another one is still in flight.
    """
    import redis as redis_lib

    sys.path.insert(0, "/app")
    from workers.celery_app import REDIS_URL

    lock_key = "lock:autolink_official_channels"
    r = redis_lib.from_url(REDIS_URL, decode_responses=True)
    if not r.set(lock_key, self.request.id, nx=True, ex=CHANNEL_AUTOLINK_LOCK_TTL):
        holder = r.get(lock_key)
        logger.warning(
            "autolink_official_channels already running (task %s), skipping", holder
        )
        return {"skipped": "already_running", "holder": holder}

    try:
        return _run_autolink_official_channels(self)
    finally:
        # Release only if we still own it (TTL may have expired mid-run).
        if r.get(lock_key) == self.request.id:
            r.delete(lock_key)


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _read_mode() -> str:
    """``CHANNEL_AUTOLINK_MODE``: "live" applies auto links, anything else is shadow."""
    raw = (os.environ.get("CHANNEL_AUTOLINK_MODE") or MODE_SHADOW).strip().lower()
    return MODE_LIVE if raw == MODE_LIVE else MODE_SHADOW


def _run_autolink_official_channels(task):
    from celery.exceptions import SoftTimeLimitExceeded
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from workers.crawl_logger import CrawlLogger, silent_failure_reason
    from workers.db import get_engine

    engine = get_engine()

    # AV9 internal deadline (see CHANNEL_AUTOLINK_DEADLINE_MARGIN).
    deadline = (
        time.monotonic()
        + CHANNEL_AUTOLINK_SOFT_TIME_LIMIT
        - CHANNEL_AUTOLINK_DEADLINE_MARGIN
    )
    # Everything read at RUNTIME (a `docker compose up -d` applies a change without
    # a code redeploy).
    kwargs = {
        "api_key": os.environ.get("YOUTUBE_API_KEY", ""),
        "discogs_token": os.environ.get("DISCOGS_TOKEN", ""),
        "mode": _read_mode(),
        "max_per_run": _env_int(
            "CHANNEL_AUTOLINK_MAX_PER_RUN", CHANNEL_AUTOLINK_DEFAULT_MAX_PER_RUN
        ),
        "max_watched_per_run": _env_int(
            "CHANNEL_AUTOLINK_MAX_WATCHED_PER_RUN",
            CHANNEL_AUTOLINK_DEFAULT_MAX_WATCHED_PER_RUN,
        ),
        "yt_units_per_run": _env_int(
            "CHANNEL_AUTOLINK_YT_UNITS_PER_RUN",
            CHANNEL_AUTOLINK_DEFAULT_YT_UNITS_PER_RUN,
        ),
        "fill_max_units": _env_int(
            "CHANNEL_SET_FILL_MAX_UNITS", CHANNEL_SET_FILL_DEFAULT_MAX_UNITS
        ),
    }

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="autolink_official_channels",
            celery_task_id=task.request.id,
        ) as clog:
            try:
                stats = asyncio.run(_autolink_driver(deadline=deadline, **kwargs))
            except SoftTimeLimitExceeded:
                # Every batch is committed inline, so progress is persisted. Flush a
                # partial log and return normally rather than routing to the DLQ (no
                # autoretry is present); the next run resumes from the un-deduped
                # artists.
                logger.warning(
                    "autolink_official_channels: cut by soft time limit "
                    "(per-batch progress persisted, next run resumes)"
                )
                stats = {"status": "interrupted"}
            clog.set_stats(stats)
            # A run that "succeeds" while most artists failed on a source outage
            # must show (E3): degraded status + Sentry warning.
            reason = silent_failure_reason(
                stats,
                total=stats.get("processed", 0),
                errors=stats.get("source_errors", 0),
            )
            if reason:
                clog.mark_degraded(reason)

    return stats


async def _autolink_driver(
    *,
    api_key,
    deadline,
    max_per_run,
    max_watched_per_run,
    mode=MODE_SHADOW,
    yt_units_per_run=CHANNEL_AUTOLINK_DEFAULT_YT_UNITS_PER_RUN,
    fill_max_units=CHANNEL_SET_FILL_DEFAULT_MAX_UNITS,
    discogs_token="",
):
    """Build the async engine + Redis client + HTTP client, then run the core.

    Kept thin so the real work (:func:`_autolink_channels`) stays fully injectable
    for unit tests. Disposes the engine and closes the client in ``finally``. The
    SAME httpx client serves Wikidata, MusicBrainz, Discogs and YouTube (different
    absolute URLs, per-request headers).
    """
    import redis as redis_lib
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker as async_sessionmaker
    from workers import youtube
    from workers.celery_app import REDIS_URL

    redis_client = redis_lib.from_url(REDIS_URL, decode_responses=True)
    async_engine = create_async_engine(os.environ["DATABASE_URL"])
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession)
    client = youtube.default_client()
    try:
        async with client:
            return await _autolink_channels(
                session_factory,
                redis_client,
                client,
                client,
                api_key=api_key,
                deadline=deadline,
                max_per_run=max_per_run,
                max_watched_per_run=max_watched_per_run,
                mode=mode,
                yt_units_per_run=yt_units_per_run,
                fill_max_units=fill_max_units,
                discogs_token=discogs_token,
            )
    finally:
        await async_engine.dispose()


def _new_stats(mode: str) -> dict:
    return {
        "mode": mode,
        "candidates": 0,
        "skipped_dedup": 0,
        "processed": 0,
        "decisions": {},
        "links_created": 0,
        "created_watched": 0,
        "proposals_created": 0,
        "proposals_updated": 0,
        "proposals_kept": 0,
        "auto_proposals": 0,
        "cap_deferred": 0,
        "auto_blocked_rejected": 0,
        "org_candidates": 0,
        "org_proposals": 0,
        "yt_units": 0,
        "mb_calls": 0,
        "discogs_calls": 0,
        "source_errors": 0,
        "source_failures": {},
        "quota_stopped": False,
        "yt_budget_exhausted": False,
        "no_api_key": False,
        "fill": None,
        "backfills_dispatched": 0,
        "watch_promoted": 0,
        "watch_demoted": 0,
        "watch_deferred": 0,
        "deadline_hit": False,
    }


class _YtBudget:
    """Run-wide YouTube Data API unit budget (fill + ref lookups + channels.list)."""

    def __init__(self, limit):
        self.limit = max(0, int(limit))
        self.spent = 0

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.spent)

    def spend(self, units) -> None:
        self.spent += max(0, int(units or 0))


async def _autolink_channels(
    session_factory,
    redis_client,
    http_client,
    yt_client,
    *,
    api_key,
    deadline,
    max_per_run,
    max_watched_per_run=CHANNEL_AUTOLINK_DEFAULT_MAX_WATCHED_PER_RUN,
    mode=MODE_SHADOW,
    yt_units_per_run=CHANNEL_AUTOLINK_DEFAULT_YT_UNITS_PER_RUN,
    fill_max_units=CHANNEL_SET_FILL_DEFAULT_MAX_UNITS,
    discogs_token="",
):
    """Watch sync → sets back-fill → organizers → multi-source artist decisions.

    ``session_factory`` is an async ``sessionmaker``; ``redis_client`` a sync Redis
    (or stand-in) for the per-artist dedup; ``http_client`` serves Wikidata /
    MusicBrainz / Discogs, ``yt_client`` the YouTube Data API. The sources are
    called through their modules (``workers.artist_channel_resolve``,
    ``workers.youtube``, ``workers.channel_set_evidence``) so a test can replace
    them. Returns the stats dict (see :func:`_new_stats`).
    """
    mode = MODE_LIVE if mode == MODE_LIVE else MODE_SHADOW
    stats = _new_stats(mode)

    # cap <= 0 → a safe no-op kill switch (nothing read, nothing written — the
    # watch sync included).
    if max_per_run <= 0:
        logger.info(
            "autolink_official_channels: CHANNEL_AUTOLINK_MAX_PER_RUN=%d → no-op",
            max_per_run,
        )
        return stats

    # ONE watched budget for the whole run, shared by the sync and the creations;
    # ONE YouTube unit budget shared by the fill, the ref lookups and channels.list.
    budget = _WatchBudget(max_watched_per_run)
    yt_budget = _YtBudget(yt_units_per_run)

    # a. Follow the cohort tier on the rows this task manages (both modes).
    await _sync_auto_watch(
        session_factory, budget=budget, deadline=deadline, stats=stats
    )
    if stats["deadline_hit"]:
        return _finish(stats, yt_budget)

    # b. Back-fill the channel id of the YouTube sets (bounded).
    await _fill_step(
        session_factory,
        yt_client,
        api_key=api_key,
        fill_max_units=fill_max_units,
        deadline=deadline,
        yt_budget=yt_budget,
        stats=stats,
    )
    if stats["deadline_hit"]:
        return _finish(stats, yt_budget)

    # g. Organizer channels — run BEFORE the artist loop: DB only (seconds, no
    # quota, no external call) and it needs the channel ids filled just above,
    # whereas the MusicBrainz-paced artist loop always runs to the deadline (a step
    # placed after it never ran in prod, 2026-12-11).
    if time.monotonic() >= deadline:
        stats["deadline_hit"] = True
        return _finish(stats, yt_budget)
    await _propose_organizers(session_factory, stats=stats)

    # c./d. Worklist (cohort T1 → T2 → …, then the rest) minus the deduped artists.
    candidates = await _load_link_candidates(session_factory)
    stats["candidates"] = len(candidates)
    pending = _filter_pending(redis_client, candidates)
    stats["skipped_dedup"] = len(candidates) - len(pending)

    # e./f. Sources + decision + application, per batch.
    if not api_key:
        # Without channels.list nothing can be picked: deciding now would dedup
        # every artist on a false "no evidence" for 60 days.
        stats["no_api_key"] = True
        logger.warning(
            "autolink_official_channels: no YOUTUBE_API_KEY — artist decisions skipped"
        )
    elif not stats["quota_stopped"]:
        await _link_artists(
            pending,
            session_factory=session_factory,
            redis_client=redis_client,
            http_client=http_client,
            yt_client=yt_client,
            api_key=api_key,
            discogs_token=discogs_token,
            deadline=deadline,
            mode=mode,
            max_per_run=max_per_run,
            budget=budget,
            yt_budget=yt_budget,
            stats=stats,
        )

    return _finish(stats, yt_budget)


def _finish(stats, yt_budget):
    stats["yt_units"] = yt_budget.spent
    logger.info("autolink_official_channels: %s", stats)
    return stats


async def _fill_step(
    session_factory, yt_client, *, api_key, fill_max_units, deadline, yt_budget, stats
):
    """Back-fill ``sets.channel_external_id`` within the run's YouTube budget."""
    from workers import channel_set_evidence as cse

    if not api_key or fill_max_units <= 0:
        return
    units = min(int(fill_max_units), yt_budget.remaining)
    if units <= 0:
        return
    fill = await cse.fill_set_channel_ids(
        session_factory, yt_client, api_key, max_units=units, deadline=deadline
    )
    yt_budget.spend(fill.get("units", 0))
    stats["fill"] = fill
    if fill.get("quota_stopped"):
        stats["quota_stopped"] = True
    if fill.get("deadline_hit"):
        stats["deadline_hit"] = True


async def _link_artists(
    pending,
    *,
    session_factory,
    redis_client,
    http_client,
    yt_client,
    api_key,
    discogs_token,
    deadline,
    mode,
    max_per_run,
    budget,
    yt_budget,
    stats,
):
    """Collect the evidence, decide and apply, one batch (= one commit) at a time."""
    for batch in _chunks(pending, CHANNEL_AUTOLINK_BATCH):
        # AV9 deadline: exit cleanly BEFORE the next batch (never mid-write).
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            logger.warning(
                "autolink_official_channels hit internal deadline (soft %ds - "
                "margin %ds); stopping (processed %d, next run resumes)",
                CHANNEL_AUTOLINK_SOFT_TIME_LIMIT,
                CHANNEL_AUTOLINK_DEADLINE_MARGIN,
                stats["processed"],
            )
            break
        if stats["quota_stopped"] or stats["yt_budget_exhausted"]:
            break

        collected = await _collect_batch(
            batch,
            session_factory=session_factory,
            http_client=http_client,
            yt_client=yt_client,
            api_key=api_key,
            discogs_token=discogs_token,
            deadline=deadline,
            yt_budget=yt_budget,
            stats=stats,
        )
        if collected is None:
            # Stopped on the YouTube budget / quota mid-batch: nothing decided,
            # nothing deduped (the batch is retried next run).
            break
        items, info = collected
        if items:
            backfill_ids = await _apply_batch(
                items,
                info,
                session_factory=session_factory,
                redis_client=redis_client,
                mode=mode,
                max_per_run=max_per_run,
                budget=budget,
                stats=stats,
            )
            # AFTER the commit, so the worker can load each row in its own session.
            await _dispatch_and_stamp(session_factory, backfill_ids, stats)
        if stats["deadline_hit"]:
            break


# ── Evidence collection ───────────────────────────────────────────────────────


def _new_evidence() -> dict:
    return {
        "wikidata": [],
        "mbid": None,
        "discogs_id": None,
        "mb_refs": [],
        "musicbrainz": [],
        "dg_refs": [],
        "discogs": [],
        # Name of the source that failed (→ no decision, no dedup), else None.
        "failed": None,
        # True when the deadline cut the collection for this artist (no decision,
        # no dedup, not counted processed).
        "deferred": False,
    }


def _log_source_error(source, exc):
    # Type only: an exception text may carry a URL with a key / token.
    logger.warning(
        "autolink_official_channels: %s failed (%s) — artist(s) retried next run",
        source,
        type(exc).__name__,
    )


def _source_failed(ev, source, exc):
    _log_source_error(source, exc)
    ev["failed"] = ev["failed"] or source


def _refs_of(urls) -> list:
    from workers.artist_channel_resolve import parse_youtube_ref

    out = []
    for url in urls or []:
        ref = parse_youtube_ref(url)
        if ref and ref not in out:
            out.append(ref)
    return out


async def _collect_batch(
    batch,
    *,
    session_factory,
    http_client,
    yt_client,
    api_key,
    discogs_token,
    deadline,
    yt_budget,
    stats,
):
    """Gather every source for ``batch`` → ``(items, info)``, or ``None`` when the
    YouTube budget / quota stopped the batch before any decision.

    ``items`` = one dict per decidable artist (``candidate`` + the resolved channel
    ids of each source + the set groups + the existing link); ``info`` = the
    ``channels.list`` data of every candidate id. An artist whose source failed is
    counted (``processed`` + ``source_errors``) but absent from ``items``.
    """
    from workers import artist_channel_resolve as acr
    from workers import channel_link_rules as rules
    from workers import channel_set_evidence as cse

    ev = {c["artist_id"]: _new_evidence() for c in batch}

    # 1. Wikidata — one grouped query for the batch.
    by_deezer = {c["deezer_id"]: c["artist_id"] for c in batch if c["deezer_id"]}
    if by_deezer:
        try:
            wd = await acr.wikidata_links_by_deezer_ids(
                list(by_deezer), client=http_client
            )
        except Exception as exc:
            wd = {}
            _log_source_error("wikidata", exc)
            for aid in by_deezer.values():
                ev[aid]["failed"] = "wikidata"
        for deezer_id, entry in (wd or {}).items():
            aid = by_deezer.get(deezer_id)
            if aid is None:
                continue
            e = ev[aid]
            e["wikidata"] = list(entry.get("youtube_ids") or [])
            e["mbid"] = entry.get("mbid")
            e["discogs_id"] = entry.get("discogs_id")

    # 2. MusicBrainz — per artist (strict 1 req/s), deadline checked before each.
    kept = []
    for c in batch:
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            break
        kept.append(c)
        e = ev[c["artist_id"]]
        if e["failed"] or not (e["mbid"] or c["deezer_id"]):
            continue
        stats["mb_calls"] += 1
        try:
            if e["mbid"]:
                mb = await acr.musicbrainz_links_by_mbid(e["mbid"], client=http_client)
            else:
                mb = await acr.musicbrainz_links_by_deezer_id(
                    c["deezer_id"], client=http_client
                )
        except Exception as exc:
            _source_failed(e, "musicbrainz", exc)
            continue
        if mb:
            e["mb_refs"] = _refs_of(mb.get("youtube_urls"))
            if not e["discogs_id"] and mb.get("discogs_ids"):
                e["discogs_id"] = mb["discogs_ids"][0]
    batch = kept
    if not batch:
        return [], {}
    ids = [c["artist_id"] for c in batch]

    # 3. Sets evidence + current links (sequential reads on one session).
    async with session_factory() as db:
        set_groups = await cse.load_artist_set_channels(db, ids)
        existing = await _load_existing_links(db, ids)

    # 4. Resolve the MusicBrainz handles / usernames, then channels.list on every
    #    candidate id known so far (+ the current link, to read its title).
    if not await _resolve_refs(
        batch, ev, "mb_refs", "musicbrainz",
        yt_client=yt_client, api_key=api_key, yt_budget=yt_budget, stats=stats,
    ):
        return None
    info: dict = {}
    requested: set = set()
    round1 = []
    for c in batch:
        aid = c["artist_id"]
        e = ev[aid]
        round1 += e["wikidata"] + e["musicbrainz"]
        round1 += [g["external_id"] for g in set_groups.get(aid, [])]
        if existing.get(aid):
            round1.append(existing[aid]["external_id"])
    status = await _fetch_info(
        round1, info, requested,
        yt_client=yt_client, api_key=api_key, yt_budget=yt_budget, stats=stats,
    )
    if status == "stop":
        return None
    if status == "error":
        for c in batch:
            ev[c["artist_id"]]["failed"] = ev[c["artist_id"]]["failed"] or "youtube"

    # 5. Discogs — only without a Wikidata / MusicBrainz pick and with a known id.
    if discogs_token:
        for c in batch:
            e = ev[c["artist_id"]]
            if e["failed"] or not e["discogs_id"]:
                continue
            if rules.pick_main_channel(e["wikidata"], info) or rules.pick_main_channel(
                e["musicbrainz"], info
            ):
                continue
            if time.monotonic() >= deadline:
                stats["deadline_hit"] = True
                e["deferred"] = True
                continue
            stats["discogs_calls"] += 1
            try:
                urls = await acr.discogs_links(
                    e["discogs_id"], client=http_client, token=discogs_token
                )
            except Exception as exc:
                _source_failed(e, "discogs", exc)
                continue
            e["dg_refs"] = _refs_of(urls)
        if not await _resolve_refs(
            batch, ev, "dg_refs", "discogs",
            yt_client=yt_client, api_key=api_key, yt_budget=yt_budget, stats=stats,
        ):
            return None
        round2 = [cid for c in batch for cid in ev[c["artist_id"]]["discogs"]]
        status = await _fetch_info(
            round2, info, requested,
            yt_client=yt_client, api_key=api_key, yt_budget=yt_budget, stats=stats,
        )
        if status == "stop":
            return None
        if status == "error":
            for c in batch:
                e = ev[c["artist_id"]]
                if e["discogs"]:
                    e["failed"] = e["failed"] or "youtube"

    # 6. Assemble.
    items = []
    for c in batch:
        aid = c["artist_id"]
        e = ev[aid]
        if e["deferred"]:
            continue
        stats["processed"] += 1
        if e["failed"]:
            stats["source_errors"] += 1
            failures = stats["source_failures"]
            failures[e["failed"]] = failures.get(e["failed"], 0) + 1
            continue
        items.append(
            {
                "candidate": c,
                "wikidata": e["wikidata"],
                "musicbrainz": e["musicbrainz"],
                "discogs": e["discogs"],
                "set_groups": set_groups.get(aid, []),
                "existing": existing.get(aid),
            }
        )
    return items, info


async def _resolve_refs(
    batch, ev, ref_key, dest_key, *, yt_client, api_key, yt_budget, stats
):
    """Resolve ``ev[aid][ref_key]`` refs into « UC… » ids stored under
    ``ev[aid][dest_key]`` (``musicbrainz`` / ``discogs``). ``False`` = stop the
    batch (budget / quota).

    The worst-case cost is checked against the budget BEFORE any call. A non-quota
    YouTube failure marks the artists that needed a paid lookup as failed.
    """
    from workers import youtube as yt

    refs = []
    for c in batch:
        e = ev[c["artist_id"]]
        if e["failed"]:
            continue
        for ref in e[ref_key]:
            if ref not in refs:
                refs.append(ref)
    if not refs:
        return True
    cost = sum(_REF_COST.get(kind, 0) for kind, _ in refs)
    if cost > yt_budget.remaining:
        stats["yt_budget_exhausted"] = True
        return False
    try:
        mapping, units = await yt.resolve_channel_refs(yt_client, refs, api_key)
    except yt.YouTubeQuotaError:
        stats["quota_stopped"] = True
        yt_budget.spend(cost)
        logger.warning(
            "autolink_official_channels: YouTube key refused (handle lookup), stopping"
        )
        return False
    except Exception as exc:
        yt_budget.spend(cost)
        mapping = {r: r[1] for r in refs if r[0] == "channel_id"}
        for c in batch:
            e = ev[c["artist_id"]]
            if any(r[0] != "channel_id" for r in e[ref_key]):
                e["failed"] = e["failed"] or dest_key
        _log_source_error(dest_key, exc)
    else:
        yt_budget.spend(units)
    for c in batch:
        e = ev[c["artist_id"]]
        resolved = []
        for ref in e[ref_key]:
            cid = mapping.get(ref)
            if cid and cid not in resolved:
                resolved.append(cid)
        e[dest_key] = resolved
    return True


async def _fetch_info(ids, info, requested, *, yt_client, api_key, yt_budget, stats):
    """``channels.list`` on the ids not requested yet, merged into ``info``.

    Returns "ok", "stop" (budget exhausted or key refused — stop the batch) or
    "error" (another YouTube failure — the callers mark the affected artists).
    """
    from workers import youtube as yt

    todo = []
    for cid in ids:
        if cid and cid not in requested and cid not in todo:
            todo.append(cid)
    if not todo:
        return "ok"
    cost = math.ceil(len(todo) / _CHANNELS_PER_INFO_CALL)
    if cost > yt_budget.remaining:
        stats["yt_budget_exhausted"] = True
        return "stop"
    requested.update(todo)
    try:
        got = await yt.fetch_channels_info(yt_client, todo, api_key)
    except yt.YouTubeQuotaError:
        yt_budget.spend(cost)
        stats["quota_stopped"] = True
        logger.warning(
            "autolink_official_channels: YouTube key refused (channels.list), stopping"
        )
        return "stop"
    except Exception as exc:
        yt_budget.spend(cost)
        logger.warning(
            "autolink_official_channels: channels.list failed (%s)",
            type(exc).__name__,
        )
        return "error"
    yt_budget.spend(cost)
    info.update(got or {})
    return "ok"


async def _load_existing_links(db, artist_ids) -> dict[int, dict]:
    """``{artist_id: {"id", "external_id", "name"}}`` — the YouTube channel already
    linked to each artist (a non-excluded row first, then the lowest id)."""
    from models import Channel
    from sqlalchemy import select

    if not artist_ids:
        return {}
    rows = (
        await db.execute(
            select(
                Channel.id,
                Channel.artist_id,
                Channel.external_id,
                Channel.name,
                Channel.excluded,
            )
            .where(
                Channel.platform == "youtube",
                Channel.artist_id.in_(list(artist_ids)),
                Channel.external_id.isnot(None),
            )
            .order_by(Channel.id.asc())
        )
    ).all()
    out: dict[int, dict] = {}
    for cid, aid, ext, name, excluded in sorted(rows, key=lambda r: (bool(r[4]), r[0])):
        if aid not in out:
            out[aid] = {"id": cid, "external_id": ext, "name": name}
    return out


# ── Decision + application ────────────────────────────────────────────────────


def _proposal_sources(item, set_class, info, channel_id) -> dict:
    """Per-source evidence stored on a proposal (JSON-safe)."""
    ids = set(item["wikidata"]) | set(item["musicbrainz"]) | set(item["discogs"])
    ids |= {g["external_id"] for g in item["set_groups"]}
    if channel_id:
        ids.add(channel_id)
    if item["existing"]:
        ids.add(item["existing"]["external_id"])
    return {
        "wikidata": list(item["wikidata"]),
        "musicbrainz": list(item["musicbrainz"]),
        "discogs": list(item["discogs"]),
        "sets": {
            "exact": set_class.get("exact"),
            "included": set_class.get("included"),
            "guard": set_class.get("guard"),
            "groups": list(item["set_groups"][:10]),
        },
        "channels": {cid: dict(info[cid]) for cid in sorted(ids) if cid in info},
    }


async def _apply_batch(
    items, info, *, session_factory, redis_client, mode, max_per_run, budget, stats
):
    """Decide each artist and apply it in ONE transaction; dedup AFTER the commit.

    Returns the ids of the channels whose historical backfill must be dispatched.
    """
    from workers import channel_link_rules as rules

    dedup = []
    backfill_ids = []
    async with session_factory() as db:
        for item in items:
            c = item["candidate"]
            aid = c["artist_id"]
            set_class = rules.classify_set_evidence(c["name"], item["set_groups"])
            existing = item["existing"]
            existing_arg = None
            if existing:
                existing_arg = {
                    "external_id": existing["external_id"],
                    "title": (info.get(existing["external_id"]) or {}).get("title")
                    or existing["name"],
                }
            res = rules.decide_artist(
                c["name"],
                wikidata=item["wikidata"],
                musicbrainz=item["musicbrainz"],
                discogs=item["discogs"],
                sets=set_class,
                info=info,
                existing=existing_arg,
            )
            decision, reason = res["decision"], res["reason"]
            kind, channel_id = res["proposal_kind"], res["channel_id"]
            stats["decisions"][reason] = stats["decisions"].get(reason, 0) + 1

            if decision == rules.NONE or not channel_id:
                dedup.append((aid, reason))
                continue

            title = (info.get(channel_id) or {}).get("title") or channel_id
            if decision == rules.AUTO and kind == rules.LINK and mode == MODE_LIVE:
                if await _proposal_rejected(db, aid, channel_id):
                    # The admin rejected this exact link: a human decision is
                    # final for that channel — never auto-link it, dedup it.
                    stats["auto_blocked_rejected"] += 1
                    dedup.append((aid, reason))
                    continue
                if stats["links_created"] >= max_per_run:
                    # Cap reached: leave it un-deduped so a later run links it.
                    stats["cap_deferred"] += 1
                    continue
                outcome = await _upsert_autolink_channel(
                    db,
                    c,
                    {
                        "channel_id": channel_id,
                        "channel_title": title,
                        "method": reason,
                        "confidence": "high",
                    },
                    budget=budget,
                )
                if outcome["created"]:
                    stats["links_created"] += 1
                    if outcome["watched"]:
                        stats["created_watched"] += 1
                if outcome["promoted"]:
                    stats["watch_promoted"] += 1
                if outcome["demoted"]:
                    stats["watch_demoted"] += 1
                if outcome["deferred"]:
                    stats["watch_deferred"] += 1
                if outcome["backfill_id"] is not None:
                    backfill_ids.append(outcome["backfill_id"])
                dedup.append((aid, reason))
                continue

            if decision == rules.AUTO and stats["auto_proposals"] >= max_per_run:
                # Shadow mirror of the live cap.
                stats["cap_deferred"] += 1
                continue
            outcome = await _upsert_proposal(
                db,
                subject_kind="artist",
                subject_key=f"artist:{aid}",
                artist_id=aid,
                org_name=None,
                proposal_kind=kind,
                proposed_external_id=channel_id,
                proposed_name=title,
                current_channel_id=(
                    existing["id"] if existing and kind == rules.REPLACE else None
                ),
                decision=decision,
                reason=reason,
                sources=_proposal_sources(item, set_class, info, channel_id),
            )
            _count_proposal(outcome, stats)
            if decision == rules.AUTO and outcome != "kept":
                stats["auto_proposals"] += 1
            if decision == rules.AUTO and kind == rules.LINK and outcome != "kept":
                # Shadow AUTO link written: NOT deduped, so the first live run
                # still creates the link (the pending proposal is refreshed each
                # night meanwhile, bounded by the cap). A "kept" row (already
                # accepted / rejected by the admin) keeps the usual dedup.
                continue
            dedup.append((aid, reason))
        await db.commit()

    for aid, reason in dedup:
        _dedup_store(redis_client, aid, reason)
    return backfill_ids


def _count_proposal(outcome, stats):
    key = {
        "created": "proposals_created",
        "updated": "proposals_updated",
    }.get(outcome, "proposals_kept")
    stats[key] += 1


async def _upsert_proposal(
    db,
    *,
    subject_kind,
    subject_key,
    artist_id,
    org_name,
    proposal_kind,
    proposed_external_id,
    proposed_name,
    current_channel_id,
    decision,
    reason,
    sources,
) -> str:
    """Insert or refresh a PENDING proposal on ``(subject_key, proposed_external_id)``.

    Returns "created", "updated" (a pending row refreshed) or "kept" — a
    ``rejected`` row is never resurrected and an ``accepted`` one never overwritten.
    Commit is the caller's.
    """
    from datetime import datetime, timezone

    from models import ChannelLinkProposal
    from sqlalchemy import select

    subject_key = subject_key[:_SUBJECT_KEY_MAX]
    proposed_name = (proposed_name or "")[:255] or None
    row = (
        await db.execute(
            select(ChannelLinkProposal).where(
                ChannelLinkProposal.subject_key == subject_key,
                ChannelLinkProposal.proposed_external_id == proposed_external_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(
            ChannelLinkProposal(
                subject_kind=subject_kind,
                subject_key=subject_key,
                artist_id=artist_id,
                org_name=org_name,
                proposal_kind=proposal_kind,
                platform="youtube",
                proposed_external_id=proposed_external_id,
                proposed_name=proposed_name,
                current_channel_id=current_channel_id,
                decision=decision,
                reason=reason,
                sources=sources,
                state="pending",
            )
        )
        await db.flush()
        return "created"
    if row.state != "pending":
        return "kept"
    row.proposal_kind = proposal_kind
    row.proposed_name = proposed_name
    row.current_channel_id = current_channel_id
    row.decision = decision
    row.reason = reason
    row.sources = sources
    row.updated_at = datetime.now(timezone.utc)
    return "updated"


async def _propose_organizers(session_factory, *, stats):
    """Organizer / venue channels → ``review`` proposals (never auto)."""
    from workers import channel_link_rules as rules
    from workers import channel_set_evidence as cse
    from workers.artist_names import punct_fold_key

    min_artists = rules.ORG_MIN_ARTISTS
    async with session_factory() as db:
        orgs = await cse.load_organizer_candidates(db, min_artists=min_artists)
        stats["org_candidates"] = len(orgs)
        for org in orgs:
            verdict = rules.decide_organizer(
                org["n_artists"], org["dominant_share"], min_artists=min_artists
            )
            if verdict != rules.REVIEW:
                continue
            name = org.get("name")
            key = punct_fold_key(name or "") or org["external_id"]
            outcome = await _upsert_proposal(
                db,
                subject_kind="organizer",
                subject_key=f"org:{key}",
                artist_id=None,
                org_name=(name or "")[:255] or None,
                proposal_kind=rules.LINK,
                proposed_external_id=org["external_id"],
                proposed_name=name,
                current_channel_id=None,
                decision=rules.REVIEW,
                reason="organizer",
                sources={
                    "n_artists": org["n_artists"],
                    "n_videos": org["n_videos"],
                    "dominant_share": org["dominant_share"],
                },
            )
            if outcome == "created":
                stats["org_proposals"] += 1
        await db.commit()


class _WatchBudget:
    """Run-wide counter of the quota-spending actions (watched creations +
    backfills). ``take()`` consumes one slot and says whether one was available."""

    def __init__(self, limit):
        self.remaining = max(0, int(limit))

    def take(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


def _is_auto_managed(signals) -> bool:
    """A row this task manages: the explicit C14.d flag, or a legacy auto-linked
    row recognised by the resolver's method tag."""
    sig = signals or {}
    return bool(sig.get("auto_managed")) or sig.get("method") == AUTOLINK_METHOD


def _follows_tier(signals) -> bool:
    """Auto-managed AND not frozen by an admin toggle of ``watched``."""
    return _is_auto_managed(signals) and not (signals or {}).get("watch_manual")


def _needs_backfill(signals) -> bool:
    return not (signals or {}).get("backfill_dispatched_at")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


async def _sync_auto_watch(session_factory, *, budget, deadline, stats):
    """Re-align ``watched`` on the cohort tier for the rows this task manages.

    Scope: ``platform='youtube'`` channels with an artist, a resolved
    ``external_id``, NOT excluded, auto-managed (:func:`_is_auto_managed`) and
    without ``signals.watch_manual``. Target = the artist's EFFECTIVE tier is 1 —
    an artist out of the cohort, or excluded from it, is not watched. The JSON
    ``signals`` is read in Python (dialect-neutral, like ``channel_service``).

    A demotion is free. A promotion that needs the historical backfill
    (``backfill_dispatched_at`` absent) takes a slot of the run's watched ``budget``
    — when none is left the promotion is DEFERRED (row left unwatched, a later night
    retries it). Applied per chunk of :data:`CHANNEL_AUTOLINK_BATCH` (one commit
    each, then the backfills of that chunk), with the AV9 deadline checked before
    each chunk. Mutates ``stats`` (``watch_promoted`` / ``watch_demoted`` /
    ``watch_deferred`` / ``backfills_dispatched`` / ``deadline_hit``).
    """
    from models import ArtistCohort, Channel
    from sqlalchemy import select

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(
                    Channel.id,
                    Channel.watched,
                    Channel.signals,
                    ArtistCohort.tier,
                    ArtistCohort.excluded,
                )
                .outerjoin(
                    ArtistCohort, ArtistCohort.artist_id == Channel.artist_id
                )
                .where(
                    Channel.platform == "youtube",
                    Channel.artist_id.isnot(None),
                    Channel.external_id.isnot(None),
                    Channel.excluded.isnot(True),
                )
                .order_by(Channel.id.asc())
            )
        ).all()

    # Plan the changes in Python: [(channel_id, target_watched)].
    changes = []
    for channel_id, watched, signals, tier, cohort_excluded in rows:
        if not _follows_tier(signals):
            continue
        target = tier == 1 and not cohort_excluded
        if bool(watched) != target:
            changes.append((channel_id, target))

    for chunk in _chunks(changes, CHANNEL_AUTOLINK_BATCH):
        if time.monotonic() >= deadline:
            stats["deadline_hit"] = True
            logger.warning(
                "autolink_official_channels: deadline hit during the watch sync "
                "(promoted %d, demoted %d; next run resumes)",
                stats["watch_promoted"],
                stats["watch_demoted"],
            )
            return
        targets = dict(chunk)
        backfill_ids = []
        async with session_factory() as db:
            channels = (
                (
                    await db.execute(
                        select(Channel)
                        .where(Channel.id.in_(list(targets)))
                        .order_by(Channel.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            for row in channels:
                # Re-check on the live row (an admin may have acted since the read).
                if row.excluded or not _follows_tier(row.signals):
                    continue
                target = targets[row.id]
                if bool(row.watched) == target:
                    continue
                if not target:
                    row.watched = False
                    stats["watch_demoted"] += 1
                    continue
                needs_backfill = _needs_backfill(row.signals)
                if needs_backfill and not budget.take():
                    stats["watch_deferred"] += 1
                    continue
                row.watched = True
                stats["watch_promoted"] += 1
                if needs_backfill:
                    backfill_ids.append(row.id)
            await db.commit()
        await _dispatch_and_stamp(session_factory, backfill_ids, stats)


def _valid_deezer_id(value) -> str | None:
    value = str(value or "").strip()
    if not value or value == "NOT_FOUND":
        return None
    return value


async def _load_link_candidates(session_factory):
    """The artists to (re-)decide on, in priority order.

    1. The non-excluded ``artist_cohort`` members, tier asc then id asc;
    2. the « rest »: artists OUT of the cohort with at least one ``set_artists``
       link role 'dj' on a reliable set, id asc.

    Both skip masked artists (``hidden_reason`` set) and the artists carrying an
    admin dismiss marker (a ``channels`` row linked to them WITHOUT
    ``external_id`` — « Pas de chaîne » / « Ne pas suivre »). Already-linked
    artists stay in (a replacement can be proposed). ``deezer_id`` is normalised
    to ``None`` when absent or ``NOT_FOUND`` (such an artist only goes through the
    sets evidence). Returns detached dicts ``{artist_id, name, deezer_id, tier}``
    (``tier`` None for the rest).
    """
    from models import Artist, ArtistCohort, Channel, DJSet, SetArtist
    from sqlalchemy import select
    from trackid.reliability import set_reliable

    dismissed = (
        select(Channel.id)
        .where(Channel.artist_id == Artist.id, Channel.external_id.is_(None))
        .exists()
    )
    async with session_factory() as db:
        cohort_rows = (
            await db.execute(
                select(Artist.id, Artist.name, Artist.deezer_id, ArtistCohort.tier)
                .join(ArtistCohort, ArtistCohort.artist_id == Artist.id)
                .where(
                    ArtistCohort.excluded.isnot(True),
                    Artist.hidden_reason.is_(None),
                    ~dismissed,
                )
                .order_by(ArtistCohort.tier.asc(), Artist.id.asc())
            )
        ).all()
        in_cohort = (
            select(ArtistCohort.artist_id)
            .where(ArtistCohort.artist_id == Artist.id)
            .exists()
        )
        has_reliable_set = (
            select(SetArtist.set_id)
            .join(DJSet, DJSet.id == SetArtist.set_id)
            .where(
                SetArtist.artist_id == Artist.id,
                SetArtist.role == "dj",
                set_reliable(),
            )
            .exists()
        )
        rest_rows = (
            await db.execute(
                select(Artist.id, Artist.name, Artist.deezer_id)
                .where(
                    ~in_cohort,
                    Artist.hidden_reason.is_(None),
                    has_reliable_set,
                    ~dismissed,
                )
                .order_by(Artist.id.asc())
            )
        ).all()

    out = [
        {
            "artist_id": aid,
            "name": name,
            "deezer_id": _valid_deezer_id(deezer_id),
            "tier": tier,
        }
        for aid, name, deezer_id, tier in cohort_rows
    ]
    out += [
        {
            "artist_id": aid,
            "name": name,
            "deezer_id": _valid_deezer_id(deezer_id),
            "tier": None,
        }
        for aid, name, deezer_id in rest_rows
    ]
    return out


async def _dispatch_and_stamp(session_factory, channel_ids, stats):
    """Dispatch the backfills of ``channel_ids`` (already committed), then stamp
    ``signals.backfill_dispatched_at`` on the ones actually dispatched so the watch
    sync never re-launches them. Updates ``stats["backfills_dispatched"]``."""
    if not channel_ids:
        return
    dispatched = _dispatch_backfills(
        channel_ids, start_index=stats["backfills_dispatched"]
    )
    stats["backfills_dispatched"] += len(dispatched)
    if dispatched:
        await _stamp_backfill_dispatched(session_factory, dispatched)


async def _stamp_backfill_dispatched(session_factory, channel_ids):
    """Record ``signals.backfill_dispatched_at`` (ISO UTC) on each channel. The JSON
    column is not mutation-tracked → a NEW dict is assigned. Best-effort: a failure
    is logged (the backfill is already queued; the worst case is one re-dispatch on
    a later demotion/promotion cycle)."""
    from models import Channel
    from sqlalchemy import select

    stamp = _now_iso()
    try:
        async with session_factory() as db:
            rows = (
                (await db.execute(select(Channel).where(Channel.id.in_(channel_ids))))
                .scalars()
                .all()
            )
            for row in rows:
                row.signals = {**(row.signals or {}), "backfill_dispatched_at": stamp}
            await db.commit()
    except Exception:
        logger.warning(
            "autolink_official_channels: backfill_dispatched_at stamp failed for %s "
            "(best-effort)",
            channel_ids,
            exc_info=True,
        )


def _dispatch_backfills(channel_ids, *, start_index=0):
    """Fire the one-shot historical backfill of each newly watched channel.

    Without it an auto-linked channel only ever sees the ~15 uploads of its RSS feed.
    Staggered by :data:`CHANNEL_AUTOLINK_BACKFILL_STAGGER`, continuing from
    ``start_index`` across batches. Best-effort, like the admin add path: a dispatch
    failure is logged and never fails the run (the nightly crawl still covers the
    channel). Returns the list of channel ids actually dispatched.
    """
    dispatched = []
    for channel_id in channel_ids:
        try:
            celery_app.send_task(
                "workers.tasks.backfill_youtube_channel",
                args=[channel_id],
                countdown=(start_index + len(dispatched))
                * CHANNEL_AUTOLINK_BACKFILL_STAGGER,
            )
            dispatched.append(channel_id)
        except Exception:
            logger.warning(
                "autolink_official_channels: backfill dispatch failed for channel "
                "%s (best-effort)",
                channel_id,
                exc_info=True,
            )
    return dispatched


async def _upsert_autolink_channel(db, candidate, res, *, budget):
    """Upsert the ``artist`` channel of a resolved hit (linking ≠ watching).

    Idempotent on ``(platform='youtube', external_id)``. A brand-new row is linked
    to the artist, flagged ``signals.auto_managed`` and watched only when the
    artist is tier 1 AND the run's watched ``budget`` has a slot left (else created
    unwatched — the watch sync promotes it on a later night). On an EXISTING row:
    an EXCLUDED row (an operator's curated "no") is left entirely untouched; else
    the artist backlink is set if free, and — only for an auto-managed row without
    ``watch_manual`` — ``watched`` follows the same tier rule (a promotion needing a
    backfill takes a budget slot or is deferred). A non-auto-managed row keeps its
    ``watched`` as is. Commit is the caller's (per batch).

    Returns ``{created, watched, promoted, demoted, deferred, backfill_id}`` —
    ``backfill_id`` is the channel id whose backfill must be dispatched after the
    commit, or None.
    """
    from models import Channel
    from sqlalchemy import select

    outcome = {
        "created": False,
        "watched": False,
        "promoted": False,
        "demoted": False,
        "deferred": False,
        "backfill_id": None,
    }
    channel_id = res["channel_id"]
    title = res.get("channel_title") or channel_id
    want_watch = candidate.get("tier") == 1

    row = (
        await db.execute(
            select(Channel).where(
                Channel.platform == "youtube",
                Channel.external_id == channel_id,
            )
        )
    ).scalar_one_or_none()

    if row is None:
        await _accept_linked_proposal(db, candidate["artist_id"], channel_id)
        watched = want_watch and budget.take()
        if want_watch and not watched:
            outcome["deferred"] = True
        new_row = Channel(
            platform="youtube",
            external_id=channel_id,
            name=title,
            channel_type="artist",
            artist_id=candidate["artist_id"],
            watched=watched,
            excluded=False,
            signals={
                "method": res.get("method", AUTOLINK_METHOD),
                "confidence": res.get("confidence", "high"),
                "auto_managed": True,
            },
        )
        db.add(new_row)
        await db.flush()  # assigns the id the backfill dispatch needs
        outcome["created"] = True
        outcome["watched"] = watched
        if watched:
            outcome["backfill_id"] = new_row.id
        return outcome

    # Existing row: never override a curated exclusion; else link the artist if the
    # slot is free and, when the task manages the row, follow the tier rule.
    if row.excluded:
        return outcome
    if row.artist_id is None:
        row.artist_id = candidate["artist_id"]
    if row.artist_id == candidate["artist_id"]:
        await _accept_linked_proposal(db, candidate["artist_id"], channel_id)
    if not _follows_tier(row.signals) or bool(row.watched) == want_watch:
        outcome["watched"] = bool(row.watched)
        return outcome
    if not want_watch:
        row.watched = False
        outcome["demoted"] = True
        return outcome
    needs_backfill = _needs_backfill(row.signals)
    if needs_backfill and not budget.take():
        outcome["deferred"] = True
        return outcome
    row.watched = True
    outcome["watched"] = True
    outcome["promoted"] = True
    if needs_backfill:
        outcome["backfill_id"] = row.id
    return outcome


async def _proposal_rejected(db, artist_id, channel_id) -> bool:
    """True when the admin rejected the proposal ``artist:{artist_id}`` →
    ``channel_id`` (a rejection of ANOTHER channel of the artist does not count)."""
    from models import ChannelLinkProposal
    from sqlalchemy import select

    row = (
        await db.execute(
            select(ChannelLinkProposal.id).where(
                ChannelLinkProposal.subject_key
                == f"artist:{artist_id}"[:_SUBJECT_KEY_MAX],
                ChannelLinkProposal.proposed_external_id == channel_id,
                ChannelLinkProposal.state == "rejected",
            )
        )
    ).first()
    return row is not None


async def _accept_linked_proposal(db, artist_id, channel_id) -> None:
    """Close the PENDING proposal for the link just created / confirmed.

    Sets ``state='accepted'`` + ``decided_at`` on the pending proposal of
    ``artist:{artist_id}`` whose ``proposed_external_id`` is ``channel_id`` (typically
    a shadow-mode AUTO proposal), so it does not linger orphaned in the admin inbox.
    Other proposals of the artist and non-pending rows are left alone. Same
    transaction as the link (commit is the caller's).
    """
    from datetime import datetime, timezone

    from models import ChannelLinkProposal
    from sqlalchemy import update

    now = datetime.now(timezone.utc)
    await db.execute(
        update(ChannelLinkProposal)
        .where(
            ChannelLinkProposal.subject_key == f"artist:{artist_id}"[:_SUBJECT_KEY_MAX],
            ChannelLinkProposal.proposed_external_id == channel_id,
            ChannelLinkProposal.state == "pending",
        )
        .values(state="accepted", decided_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )


# ── Redis dedup helpers (fail-open) ───────────────────────────────────────────


def _dedup_key(artist_id) -> str:
    return f"yt:chanlink:v1:{artist_id}"


def _filter_pending(redis_client, candidates):
    """Drop the artists already decided on (a dedup key present). Fail-open: a Redis
    read error treats the chunk as all-pending (the run is never blocked by Redis)."""
    if redis_client is None:
        return list(candidates)
    pending = []
    for chunk in _chunks(candidates, _DEDUP_MGET_CHUNK):
        keys = [_dedup_key(c["artist_id"]) for c in chunk]
        try:
            values = redis_client.mget(keys)
        except Exception as exc:  # fail-open: Redis down must not stop the run
            logger.warning(
                "autolink dedup mget skipped (Redis unavailable): %s", exc
            )
            pending.extend(chunk)
            continue
        for c, value in zip(chunk, values):
            if value is None:
                pending.append(c)
    return pending


def _dedup_store(redis_client, artist_id, reason):
    """Record that ``artist_id`` was decided on (value = the decision reason) with a
    long TTL so it is not re-queried every night. Never called after a source
    outage. Fail-open."""
    if redis_client is None:
        return
    try:
        redis_client.set(
            _dedup_key(artist_id), reason or "none", ex=CHANNEL_LINK_DEDUP_TTL
        )
    except Exception as exc:  # fail-open: a cache write must never fail the run
        logger.warning("autolink dedup store skipped (Redis unavailable): %s", exc)


def _chunks(seq, size):
    """Yield successive ``size``-length slices of ``seq`` (local helper)."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]
