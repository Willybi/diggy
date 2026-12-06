"""
Celery tasks for radar playlist crawling.
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timezone

import redis as redis_lib
from workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# crawl_radar's beat fires every 24h sharp, but last_crawled_at is stamped at the
# END of a crawl (+queue latency +run time). Without slack, a playlist crawled
# last night reads ~23h55 < 1.0d at the next beat and would wait a whole extra
# day (daily tier → every other day). The margin cannot cause over-crawling:
# the decision is only evaluated at beat passes, which are 24h apart.
CADENCE_SLACK_DAYS = 0.25  # 6h: queue latency + crawl duration + clock skew


def _load_crawlable_playlists(session) -> list[dict]:
    """
    Every watched playlist (C6.e: crawl the whole watchlist — a follower is now
    a crawl-priority signal, not a filter; C15.0: retired rows, watched=false,
    are excluded). has_followers / last_changed_at /
    created_at feed the adaptive cadence applied in crawl_radar.
    """
    from sqlalchemy import select

    sys.path.insert(0, "/app")
    from models import UserFollow, WatchedEntity

    has_followers_col = (
        select(UserFollow.entity_id)
        .where(UserFollow.entity_id == WatchedEntity.id)
        .correlate(WatchedEntity)
        .exists()
        .label("has_followers")
    )
    # C15.0: a retired playlist (watched=false) is kept for its trend history
    # but never crawled again by the beat
    rows = session.execute(
        select(WatchedEntity, has_followers_col).where(WatchedEntity.watched.is_(True))
    ).all()
    return [
        {
            "id": e.id,
            "source": e.source,
            "external_id": e.external_id,
            # has_changed() implementations parse ISO strings — keep the
            # format the HTTP JSON payload used to carry (string or None)
            "last_crawled_at": (
                e.last_crawled_at.isoformat() if e.last_crawled_at else None
            ),
            "has_followers": bool(followed),
            # datetimes (not ISO): only _crawl_decision consumes these
            "last_changed_at": e.last_changed_at,
            "created_at": e.created_at,
        }
        for e, followed in rows
    ]


def _as_utc(dt):
    """Normalize a naive datetime (SQLite test runs) to UTC; PG returns aware."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _crawl_decision(
    now, has_followers, last_changed_at, created_at, last_crawled_at
) -> str:
    """Adaptive crawl cadence: returns 'crawl' or 'wait'.

    No 'final' state — unlike a TrackID set, a playlist can always come back to
    life, so it is never permanently abandoned. Followed playlists keep the
    daily floor (the former unconditional behaviour). For the rest, a stability
    age (now - last_changed_at, falling back to created_at) picks the backoff
    tier: <14d → daily, 14-60d → weekly, >60d → monthly. A playlist never
    crawled — or with no stability reference at all — is always due.
    """
    if has_followers:
        min_days = 1.0
    else:
        reference = last_changed_at or created_at
        if reference is None:
            return "crawl"
        stable_days = (now - _as_utc(reference)).total_seconds() / 86400
        if stable_days > 60:
            min_days = 30.0
        elif stable_days > 14:
            min_days = 7.0
        else:
            min_days = 1.0
    if last_crawled_at is None:
        return "crawl"
    crawled_days = (now - _as_utc(last_crawled_at)).total_seconds() / 86400
    return "crawl" if crawled_days > min_days - CADENCE_SLACK_DAYS else "wait"


def _select_crawl_batch(playlists, now, max_dispatch):
    """Pick the playlists due for a crawl this run (C6.e).

    Drops those still inside their cadence window (skipped_cadence), then orders
    the rest — followed playlists first, most-recently-changed next — and caps
    the fan-out at max_dispatch so the cap sheds the lowest-priority playlists
    (dropped_by_cap counts the overflow). Same sort+cap idiom as
    recrawl_incomplete_sets. Returns (batch, skipped_cadence, dropped_by_cap).
    """
    eligible = []
    skipped_cadence = 0
    for pl in playlists:
        lc_iso = pl.get("last_crawled_at")
        last_crawled = datetime.fromisoformat(lc_iso) if lc_iso else None
        decision = _crawl_decision(
            now,
            pl["has_followers"],
            pl.get("last_changed_at"),
            pl.get("created_at"),
            last_crawled,
        )
        if decision == "crawl":
            eligible.append(pl)
        else:
            skipped_cadence += 1

    # Newest change first (recrawl cap idiom); then followed playlists ahead of
    # the rest — the stable sort keeps the recency order within each group.
    eligible.sort(
        key=lambda pl: _as_utc(pl.get("last_changed_at") or pl.get("created_at"))
        if (pl.get("last_changed_at") or pl.get("created_at"))
        else datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    eligible.sort(key=lambda pl: not pl["has_followers"])

    dropped_by_cap = 0
    if len(eligible) > max_dispatch:
        dropped_by_cap = len(eligible) - max_dispatch
        logger.warning(
            "crawl_radar: cap %d reached, dropping %d lower-priority playlists",
            max_dispatch,
            dropped_by_cap,
        )
        eligible = eligible[:max_dispatch]
    return eligible, skipped_cadence, dropped_by_cap


def _is_initial_crawl(last_crawled_at, now) -> bool:
    """Whether a crawl's diff must be kept out of trend velocity (is_initial).

    True when the playlist was never crawled or has been dormant for over 30
    days — a reawakened playlist dumps its whole accumulated diff at once, which
    must not count as a burst of activity.
    """
    from datetime import timedelta

    if last_crawled_at is None:
        return True
    return _as_utc(last_crawled_at) < now - timedelta(days=30)


@celery_app.task(
    name="workers.tasks.crawl_radar",
    bind=True,
    # NO autoretry_for=(Exception,): acks_late + reject_on_worker_lost already
    # re-deliver a crashed run once. crawl_radar is an idempotent daily beat that
    # only fans out crawl_single_playlist jobs (each self-locked), so a failed
    # dispatch is simply retried at the next beat — no retry decorator needed.
)
def crawl_radar(self):
    """
    Crawl toutes les playlists surveillées (Deezer, TIDAL, Spotify).
    Cadence adaptative (C6.e) puis fan-out: lance crawl_single_playlist en
    parallèle via Celery.
    """
    from sqlalchemy.orm import Session
    from workers.db import get_engine
    from workers.source_clients import get_fetchers

    now = datetime.now(timezone.utc)
    max_dispatch = int(os.environ.get("CRAWL_RADAR_MAX_DISPATCH", "200"))

    engine = get_engine()
    with Session(engine) as session:
        playlists = _load_crawlable_playlists(session)

    batch, skipped_cadence, dropped_by_cap = _select_crawl_batch(
        playlists, now, max_dispatch
    )

    with Session(engine) as log_session:
        from workers.crawl_logger import CrawlLogger

        with CrawlLogger(
            log_session,
            task_type="crawl_radar",
            target_label=f"{len(playlists)} playlists",
            celery_task_id=self.request.id,
        ) as clog:
            dispatched = 0
            skipped = 0
            errors = 0

            for pl in batch:
                source = pl.get("source")
                try:
                    _, _, has_changed = get_fetchers(source)
                except ValueError:
                    logger.warning(
                        "Unknown source %s for playlist %s, skipping", source, pl["id"]
                    )
                    continue

                try:
                    if not has_changed(pl["external_id"], pl.get("last_crawled_at")):
                        skipped += 1
                        continue
                except Exception as e:
                    logger.warning(
                        "has_changed check failed for %s/%s: %s", source, pl["id"], e
                    )

                try:
                    crawl_single_playlist.delay(pl["id"])
                    dispatched += 1
                except Exception as e:
                    logger.error(
                        "Failed to dispatch crawl for %s/%s: %s", source, pl["id"], e
                    )
                    errors += 1

            clog.set_stats(
                {
                    "dispatched": dispatched,
                    "skipped": skipped,
                    "skipped_cadence": skipped_cadence,
                    "dropped_by_cap": dropped_by_cap,
                    "errors": errors,
                }
            )

    return {
        "dispatched": dispatched,
        "skipped_playlists": skipped,
        "skipped_cadence": skipped_cadence,
        "dropped_by_cap": dropped_by_cap,
        "errors": errors,
    }


@celery_app.task(
    name="workers.tasks.crawl_single_playlist",
    bind=True,
    soft_time_limit=3600,
    time_limit=4500,
    # NO autoretry_for=(Exception,): the run holds a Redis lock and can run up to
    # the 3600s soft limit; a retry over SoftTimeLimitExceeded (which IS an
    # Exception) would loop the whole playlist crawl. acks_late +
    # reject_on_worker_lost re-deliver a genuine crash once, and any playlist
    # missed this pass is re-dispatched at the next crawl_radar beat.
)
def crawl_single_playlist(self, playlist_id: int):
    """
    Crawl une seule playlist (Deezer, TIDAL, Spotify ou Beatport) par son watched_entity ID.
    Uses direct DB access (bulk ops) + concurrent async enrichment.
    """
    from workers.source_clients import BeatportUnavailableError, DeezerQuotaError

    r = redis_lib.from_url(os.environ.get("REDIS_URL", "redis://redis:6379/0"))
    # Lock timeout must exceed the task's time_limit (4500s) so it cannot expire mid-run
    lock = r.lock(f"crawl:playlist:{playlist_id}", timeout=4600)
    if not lock.acquire(blocking=False):
        logger.info("Crawl already running for playlist %s, skipping", playlist_id)
        return {"skipped": True, "playlist_id": playlist_id, "reason": "lock"}

    try:
        return _crawl_single_playlist_inner(self, playlist_id)
    except DeezerQuotaError:
        # A Deezer quota/rate-limit is transient, not a terminal failure: skip
        # gracefully (no DLQ, no ERROR log) — the playlist is re-dispatched at
        # the next crawl_radar beat. Caught at the wrapper so both fetch_meta
        # AND fetch_tracks (which reach _deezer_get) are covered.
        logger.warning(
            "Deezer quota exceeded crawling playlist %s — skipping, retried next beat",
            playlist_id,
        )
        return {"skipped": True, "playlist_id": playlist_id, "reason": "deezer_quota"}
    except BeatportUnavailableError as e:
        # C15 twin of the Deezer quota skip: a Beatport run-wide stop (daily cap
        # spent, 429, no token) is transient — no DLQ, no ERROR log, retried at
        # the next crawl_radar beat. Never a cleanup (only PlaylistGoneError is).
        logger.warning(
            "Beatport unavailable (%s) crawling playlist %s — skipping, retried "
            "next beat",
            e.reason,
            playlist_id,
        )
        return {
            "skipped": True,
            "playlist_id": playlist_id,
            "reason": "beatport_unavailable",
        }
    finally:
        try:
            lock.release()
        except redis_lib.exceptions.LockNotOwnedError:
            pass  # lock expired before we finished


def _crawl_single_playlist_inner(self, playlist_id: int):
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    sys.path.insert(0, "/app")
    from models import CatalogEntry, RadarTrack, UserFollow, WatchedEntity
    from services.image_service import BUCKET_PLAYLIST, ImageService
    from workers.db import (
        bulk_get_or_create_catalog,
        bulk_insert_radar_tracks,
        get_engine,
    )
    from workers.source_clients import PlaylistGoneError, get_fetchers

    engine = get_engine()

    # Load playlist info from DB directly
    with Session(engine) as session:
        entity = session.get(WatchedEntity, playlist_id)
        if not entity:
            return {"error": "playlist not found"}
        source = entity.source
        external_id = entity.external_id
        entity_title = entity.title

    try:
        fetch_meta, fetch_tracks, _ = get_fetchers(source)
    except ValueError:
        return {"error": f"unknown source: {source}"}

    ImageService.ensure_bucket("catalog-artworks")

    # 0. Fetch playlist metadata + update entity
    try:
        meta = fetch_meta(external_id)
    except PlaylistGoneError:
        # Source confirmed the playlist no longer exists; any other exception
        # propagates and fails the task (captured in the DLQ) — the playlist is
        # re-dispatched at the next crawl_radar beat.
        logger.warning(
            "Playlist %s (%s) no longer exists on %s — removing",
            playlist_id,
            entity_title,
            source,
        )
        with Session(engine) as session:
            session.execute(
                sa_delete(RadarTrack).where(
                    RadarTrack.watched_entity_id == playlist_id
                )
            )
            session.execute(
                sa_delete(UserFollow).where(UserFollow.entity_id == playlist_id)
            )
            entity = session.get(WatchedEntity, playlist_id)
            if entity:
                session.delete(entity)
            session.commit()
        return {
            "deleted": True,
            "playlist_id": playlist_id,
            "source": source,
            "reason": "not_found_on_source",
        }

    # CrawlLogger wraps the main work
    from workers.crawl_logger import CrawlLogger

    with Session(engine) as log_session:
        with CrawlLogger(
            log_session,
            task_type="crawl_playlist",
            target_id=playlist_id,
            target_label=entity_title,
            source=source,
            celery_task_id=self.request.id,
        ) as clog:
            with Session(engine) as session:
                entity = session.get(WatchedEntity, playlist_id)
                if entity:
                    if meta.track_count is not None:
                        entity.track_count = meta.track_count
                    if meta.description:
                        entity.description = meta.description
                    if meta.owner:
                        entity.owner = meta.owner
                    if meta.title and not entity.title:
                        entity.title = meta.title
                    if not entity.has_artwork and meta.cover_url:
                        ImageService.ensure_bucket(BUCKET_PLAYLIST)
                        if ImageService.upload_from_url(
                            meta.cover_url, BUCKET_PLAYLIST, f"{playlist_id}.jpg"
                        ):
                            entity.has_artwork = True
                    session.commit()

            # 1. Fetch all tracks from source
            source_tracks = fetch_tracks(external_id)

            # 2. Bulk insert radar tracks (direct DB, replaces per-track HTTP POST)
            with Session(engine) as session:
                # C6.e: never crawled OR dormant >30d counts as an initial crawl
                # so the accumulated diff stays out of trend velocity
                entity_for_crawl = session.get(WatchedEntity, playlist_id)
                is_initial = entity_for_crawl is not None and _is_initial_crawl(
                    entity_for_crawl.last_crawled_at, datetime.now(timezone.utc)
                )

                track_dicts = [
                    {
                        "title": st.title,
                        "artist": st.artist,
                        "isrc": st.isrc,
                        "duration_ms": st.duration_ms,
                    }
                    for st in source_tracks
                ]
                catalog_map = bulk_get_or_create_catalog(session, track_dicts)
                crawl_result = bulk_insert_radar_tracks(
                    session, playlist_id, source, source_tracks, catalog_map,
                    is_initial_crawl=is_initial,
                )
                inserted = crawl_result["inserted"]
                removed = crawl_result["removed"]
                # C15: catalog id → raw Beatport payload, captured before the
                # commit expires the entries (first source track wins on a dup).
                payload_by_catalog_id = _raw_payloads_by_catalog_id(
                    source_tracks, catalog_map
                )
                session.commit()

            # 2b. C15 — a Beatport playlist ships the full track payload: write
            # it straight to the catalog (ISRC-guarded) instead of searching.
            bp_stamped = 0
            if payload_by_catalog_id:
                bp_stamped = _stamp_beatport_payloads(
                    engine, playlist_id, payload_by_catalog_id
                )

            # 3 & 4. Async enrichment (Deezer + Beatport) — concurrent
            async def _async_enrich():
                from datetime import datetime, timezone

                from workers.async_http import HttpPool, beatport_trends_reserve
                from workers.enrichment import (
                    enrich_beatport_batch,
                    enrich_deezer_batch,
                    not_recently_searched,
                )
                from workers.rate_limiter import RateLimiter
                from workers.tasks.catalog import _commit_batch_or_discard

                limiter = RateLimiter()
                now = datetime.now(timezone.utc)
                dz_stats = {"enriched": 0, "errors": 0}
                bp_stats = {"enriched": 0, "not_found": 0, "errors": 0}

                # C15: the inline Beatport search leaves the trends reserve of the
                # daily cap to the editorial tasks (Deezer calls are unaffected).
                async with HttpPool(
                    limiter, beatport_reserve=beatport_trends_reserve()
                ) as pool:
                    with Session(engine) as session:
                        # Preload ISRCs
                        existing_isrcs = {
                            r[0]
                            for r in session.execute(
                                select(CatalogEntry.isrc).where(
                                    CatalogEntry.isrc.isnot(None)
                                )
                            ).all()
                        }

                        # Get catalog IDs from radar tracks for this playlist
                        radar_rows = session.execute(
                            select(
                                RadarTrack.external_track_id, RadarTrack.catalog_id
                            ).where(RadarTrack.watched_entity_id == playlist_id)
                        ).all()
                        catalog_ids = {
                            row.catalog_id for row in radar_rows if row.catalog_id
                        }

                        # Deezer enrichment — entries missing deezer_id
                        dz_entries = (
                            session.execute(
                                select(CatalogEntry).where(
                                    CatalogEntry.id.in_(catalog_ids),
                                    CatalogEntry.deezer_id.is_(None),
                                    not_recently_searched(
                                        CatalogEntry.deezer_searched_at, now
                                    ),
                                )
                            )
                            .scalars()
                            .all()
                        )

                        if dz_entries:
                            ext_id_map = None
                            if source == "deezer":
                                ext_to_catalog = {
                                    row.external_track_id: row.catalog_id
                                    for row in radar_rows
                                }
                                ext_id_map = {}
                                for ext_id, cat_id in ext_to_catalog.items():
                                    if cat_id:
                                        ext_id_map[cat_id] = ext_id

                            dz_stats = await enrich_deezer_batch(
                                session,
                                dz_entries,
                                pool,
                                None,
                                existing_isrcs,
                                source=source if source == "deezer" else "cross-search",
                                ext_id_map=ext_id_map,
                            )

                        # DIGGY-APP-22/1Y/1N/23/H: a concurrent write (stale
                        # row, poisoned Session, exhausted deadlock) discards
                        # this batch only — rolled back, entries stay
                        # E1-eligible — and the crawl carries on to Beatport and
                        # to the "playlist crawled" stamp. An empty batch commits
                        # nothing, so the call stays harmless.
                        if not _commit_batch_or_discard(
                            session,
                            label=f"crawl_single_playlist[{playlist_id}] deezer",
                            batch_len=len(dz_entries),
                        ):
                            dz_stats = {"enriched": 0, "errors": len(dz_entries)}

                        # Beatport enrichment — entries missing beatport_id.
                        # C15: skipped for a Beatport playlist — its payload was
                        # stamped in 2b; the rows it could not stamp (no equal
                        # ISRC) are left to the hourly drain's validated
                        # matchers rather than spending calls here.
                        bp_entries = []
                        if source != "beatport":
                            bp_entries = (
                                session.execute(
                                    select(CatalogEntry).where(
                                        CatalogEntry.id.in_(catalog_ids),
                                        CatalogEntry.beatport_id.is_(None),
                                        not_recently_searched(
                                            CatalogEntry.beatport_searched_at, now
                                        ),
                                    )
                                )
                                .scalars()
                                .all()
                            )

                        if bp_entries:
                            bp_stats = await enrich_beatport_batch(
                                session, bp_entries, pool, None
                            )

                        if not _commit_batch_or_discard(
                            session,
                            label=f"crawl_single_playlist[{playlist_id}] beatport",
                            batch_len=len(bp_entries),
                        ):
                            bp_stats = {
                                "enriched": 0,
                                "not_found": 0,
                                "errors": len(bp_entries),
                            }

                return dz_stats, bp_stats

            try:
                dz_stats, bp_stats = asyncio.run(_async_enrich())
            except Exception:
                logger.exception("Async enrichment failed for playlist %s", playlist_id)
                raise

            # 5. Mark playlist as crawled
            with Session(engine) as session:
                entity = session.get(WatchedEntity, playlist_id)
                if entity:
                    now = datetime.now(timezone.utc)
                    entity.last_crawled_at = now
                    # C6.e: only a real diff (insert or removal) advances the
                    # cadence clock; a no-op crawl leaves last_changed_at alone
                    if inserted or removed:
                        entity.last_changed_at = now
                    session.commit()

            clog.set_stats(
                {
                    "inserted": inserted,
                    "removed": removed,
                    "enriched": dz_stats.get("enriched", 0),
                    "bp_enriched": bp_stats.get("enriched", 0),
                    "bp_stamped": bp_stamped,
                    "total_tracks": len(source_tracks),
                }
            )

    return {
        "playlist_id": playlist_id,
        "source": source,
        "title": entity_title or (meta.title if meta else None),
        "inserted": inserted,
        "removed": removed,
        "enriched": dz_stats.get("enriched", 0),
        "bp_enriched": bp_stats.get("enriched", 0),
        "bp_stamped": bp_stamped,
        "total_tracks": len(source_tracks),
    }


def _raw_payloads_by_catalog_id(source_tracks, catalog_map) -> dict[int, dict]:
    """Map each catalog id to the raw payload of its source track (C15).

    Only source tracks carrying a ``raw`` payload (Beatport) contribute; the
    catalog row is found the way ``bulk_insert_radar_tracks`` finds it. The first
    source track wins when two resolve to the same row.
    """
    payloads: dict[int, dict] = {}
    if not any(getattr(st, "raw", None) for st in source_tracks):
        return payloads

    sys.path.insert(0, "/app")
    from utils import make_normalized_key

    for st in source_tracks:
        raw = getattr(st, "raw", None)
        if not raw:
            continue
        entry = catalog_map.get(make_normalized_key(st.title, st.artist))
        if entry is None or entry.id is None:
            continue
        payloads.setdefault(entry.id, raw)
    return payloads


def _stamp_beatport_payloads(engine, playlist_id: int, payloads: dict[int, dict]) -> int:
    """Write the Beatport payloads onto their catalog rows; return how many.

    Runs in its own session AFTER the radar insert is committed, so a failed
    stamp never costs the crawl itself. Committed through the shared
    ``_commit_batch_or_discard`` (a concurrent-write failure discards the batch:
    the rows stay un-stamped and the hourly drain picks them up).
    """
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from sqlalchemy.orm.exc import ObjectDeletedError

    sys.path.insert(0, "/app")
    from models import CatalogEntry
    from workers.beatport_curation import stamp_beatport_payload
    from workers.tasks.catalog import _commit_batch_or_discard

    stamped = 0
    with Session(engine) as session:
        entries = (
            session.execute(
                select(CatalogEntry).where(CatalogEntry.id.in_(list(payloads)))
            )
            .scalars()
            .all()
        )
        for entry in entries:
            # A merge earlier in this loop may have deleted this row: resolve
            # the PK once, under guard (same race as the enrichment batches).
            try:
                entry_id = entry.id
            except ObjectDeletedError:
                continue
            try:
                if stamp_beatport_payload(session, entry, payloads[entry_id]):
                    stamped += 1
            except Exception:
                # Per-row failure: the row stays un-stamped (E1-eligible for the
                # drain); a poisoned session is handled by the commit helper.
                logger.warning(
                    "Beatport payload stamp failed for catalog %s (playlist %s)",
                    entry_id,
                    playlist_id,
                    exc_info=True,
                )
        if not _commit_batch_or_discard(
            session,
            label=f"crawl_single_playlist[{playlist_id}] beatport stamp",
            batch_len=len(entries),
        ):
            stamped = 0
    return stamped
