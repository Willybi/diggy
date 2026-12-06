"""
Celery task for computing radar trend scores (v2).

Formula v2:
  base_score = SUM(decay * source_weight * size_weight)
  size_weight = 1 / sqrt(track_count)
                except a set under SET_SIZE_FLOOR identified tracks:
                sqrt(track_count) / SET_SIZE_FLOOR
  velocity  = recent_7d / max(previous_7d, 1) - 1   (clamped 0..5)
  convergence = 1 + 0.3 * (distinct_sources - 1)
  final      = base_score * convergence * (1 + 0.5 * velocity)

Rank computed per genre family and globally, over tracks with a platform link only.

Source weight (C15 lot 4) — replaces the former flat "set 3.0 / else 1.0" factor.
Module defaults, each overridable at RUNTIME by an env var (read at every run):
  set (DJ tracklist)                 3.0  TREND_WEIGHT_SET
  playlist deezer                    1.0  TREND_WEIGHT_DEEZER
  playlist tidal                     1.0  TREND_WEIGHT_TIDAL
  playlist spotify                   0.5  TREND_WEIGHT_SPOTIFY
  playlist beatport (curation)       1.5  TREND_WEIGHT_BEATPORT
  Beatport Top 100 (per genre)       1.0  TREND_WEIGHT_BEATPORT_TOP100
  Beatport DJ chart (per chart)      1.5  TREND_WEIGHT_BEATPORT_DJ_CHART
  unknown source                     1.0
A playlist detection is keyed on radar_tracks.source (= the watched entity's
platform). With the defaults every existing detection keeps its former weight,
except spotify (1.0 -> 0.5, product decision).

Editorial charts (C15 lot 4) — third detection branch, read from
editorial_chart_entries (written by tasks/charts.py):
  * top100 is a DAILY SNAPSHOT (chart_date = capture day): a title staying 20 days
    has 20 rows. Counting each row would make the score grow with the length of
    the stay, so a (title, genre Top 100) pair is ONE detection per trend window,
    dated at its FIRST presence in the window (MIN(chart_date)).
  * dj_chart is ONE publication (chart_date = publication day): one detection per
    (title, chart), so two DJ charts = two detections.
  Both use the playlist size weight 1/sqrt(n), n = the chart size (track_count,
  else the number of rows of that chart on that day). The two chart kinds are two
  DISTINCT sources ('beatport_top100' / 'beatport_dj_chart'), so they count in the
  convergence bonus (COUNT DISTINCT source) on top of playlists and sets: an
  intended effect, a chart presence is an independent editorial signal.
"""

import logging
import os

from workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# Source weights (see module docstring): env var -> (bind param, default).
TREND_WEIGHT_SET = 3.0
TREND_WEIGHT_DEEZER = 1.0
TREND_WEIGHT_TIDAL = 1.0
TREND_WEIGHT_SPOTIFY = 0.5
TREND_WEIGHT_BEATPORT = 1.5
TREND_WEIGHT_BEATPORT_TOP100 = 1.0
TREND_WEIGHT_BEATPORT_DJ_CHART = 1.5

_SOURCE_WEIGHTS = {
    "TREND_WEIGHT_SET": ("w_set", TREND_WEIGHT_SET),
    "TREND_WEIGHT_DEEZER": ("w_deezer", TREND_WEIGHT_DEEZER),
    "TREND_WEIGHT_TIDAL": ("w_tidal", TREND_WEIGHT_TIDAL),
    "TREND_WEIGHT_SPOTIFY": ("w_spotify", TREND_WEIGHT_SPOTIFY),
    "TREND_WEIGHT_BEATPORT": ("w_beatport", TREND_WEIGHT_BEATPORT),
    "TREND_WEIGHT_BEATPORT_TOP100": ("w_top100", TREND_WEIGHT_BEATPORT_TOP100),
    "TREND_WEIGHT_BEATPORT_DJ_CHART": ("w_djchart", TREND_WEIGHT_BEATPORT_DJ_CHART),
}


def _source_weight_params():
    """Bind params of the per-source weights, env overrides read at call time.

    An unparsable value falls back to the module default (logged), so a typo in
    the .env never breaks the nightly run.
    """
    params = {}
    for env_name, (param, default) in _SOURCE_WEIGHTS.items():
        raw = os.environ.get(env_name)
        if raw is None or raw.strip() == "":
            params[param] = default
            continue
        try:
            params[param] = float(raw)
        except ValueError:
            logger.warning(
                "compute_trends: invalid %s=%r, using default %s",
                env_name,
                raw,
                default,
            )
            params[param] = default
    return params

# A set's track_count only counts IDENTIFIED tracks (the importer drops the rest),
# so a low count means a poorly identified set, not a short one: under 1/sqrt(n) alone,
# a 1-track set would weigh 3x a 9-track set and could carry a track to #1 on its own.
# Below the floor the weight therefore RISES with the count (1 track: 0.10, 10: 0.32,
# 30: 0.18), so a set is trusted as far as it is identified but never drops to zero.
# 10 = median identified tracks per set (prod, 2026-11-04). Playlists keep 1/sqrt(n).
SET_SIZE_FLOOR = 10

# Root genres -> pillar (mirrors genre_service._ROOT_TO_PILLAR)
_ROOT_TO_PILLAR = {
    "house music": "house",
    "disco": "house",
    "UK garage": "house",
    "techno": "techno",
    "trance": "trance",
    "drum and bass": "dnb",
    "dubstep": "dnb",
    "breakbeat": "dnb",
    "hardcore": "hardcore",
    "hard dance": "harddance",
}


def _build_pillar_cache(session):
    """Build genre_name -> pillar mapping from genre_nodes/edges/mappings (sync)."""
    from sqlalchemy import text

    root_labels = list(_ROOT_TO_PILLAR.keys())
    rows = session.execute(
        text("""
        WITH RECURSIVE mapped AS (
            SELECT gm.raw_name, gm.node_id, gn.label AS node_label
            FROM genre_mappings gm
            JOIN genre_nodes gn ON gn.id = gm.node_id
        ),
        anc AS (
            SELECT m.raw_name, m.node_id, ge.to_node_id AS ancestor_id, 1 AS depth
            FROM mapped m
            JOIN genre_edges ge ON ge.from_node_id = m.node_id AND ge.type = 'parent'
            UNION ALL
            SELECT a.raw_name, a.node_id, ge.to_node_id, a.depth + 1
            FROM anc a
            JOIN genre_edges ge ON ge.from_node_id = a.ancestor_id AND ge.type = 'parent'
            WHERE a.depth < 10
        ),
        ancestor_match AS (
            SELECT a.raw_name, gn.label AS ancestor_label, MIN(a.depth) AS depth
            FROM anc a
            JOIN genre_nodes gn ON gn.id = a.ancestor_id
            WHERE gn.label = ANY(:root_labels)
            GROUP BY a.raw_name, gn.label
        ),
        best AS (
            SELECT DISTINCT ON (raw_name) raw_name, ancestor_label, depth
            FROM ancestor_match
            ORDER BY raw_name, depth
        )
        SELECT m.raw_name, m.node_label,
               b.ancestor_label, b.depth AS ancestor_depth
        FROM mapped m
        LEFT JOIN best b ON b.raw_name = m.raw_name
    """),
        {"root_labels": root_labels},
    ).fetchall()

    cache = {}
    for r in rows:
        if r.node_label in _ROOT_TO_PILLAR:
            cache[r.raw_name] = _ROOT_TO_PILLAR[r.node_label]
        elif r.ancestor_label and r.ancestor_label in _ROOT_TO_PILLAR:
            cache[r.raw_name] = _ROOT_TO_PILLAR[r.ancestor_label]
        else:
            cache[r.raw_name] = "autres"

    logger.info("Trend pillar cache: %d genres", len(cache))
    return cache


def _genre_to_family(genres, pillar_cache):
    """Return the family for a list of genre names. Uses first match."""
    if not genres:
        return None
    for g in genres:
        family = pillar_cache.get(g)
        if family and family != "autres":
            return family
    # If all mapped to "autres" or not found, use first mapping
    return pillar_cache.get(genres[0])


def _rows_with_platform_link(rows):
    """Keep the rows the trend surfaces can show: at least one Deezer/Beatport link.

    A track with no link has no cover, preview or BPM and can't be checked anywhere,
    so it gets no radar_trends row. It stays in the catalog and in its sets, and comes
    back by itself at the first compute after enrichment finds a link.
    """
    return [r for r in rows if r.has_platform_link]


def _purge_stale_trends(session, run_computed_at):
    """Delete radar_trends rows not touched by the current run.

    All entries upserted by a run share the same computed_at timestamp;
    anything older comes from a previous run and would otherwise be served
    alongside fresh rows. Returns the number of deleted rows.
    """
    from models import RadarTrend
    from sqlalchemy import delete

    result = session.execute(
        delete(RadarTrend).where(RadarTrend.computed_at < run_computed_at)
    )
    return result.rowcount


@celery_app.task(
    name="workers.tasks.compute_trends",
    bind=True,
    # NO autoretry_for=(Exception,): the global config is task_acks_late=True +
    # task_reject_on_worker_lost=True, so a crashed run is ALREADY re-delivered
    # once by the broker. compute_trends is an idempotent daily beat (it UPSERTs
    # then purges stale rows), so a failed run is simply recomputed at the next
    # beat; a retry decorator over the global soft time limit would only risk
    # looping the whole recompute (SoftTimeLimitExceeded IS an Exception).
)
def compute_trends(self, window_days=30):
    """Compute trend scores v2 for radar catalog entries."""
    import sys

    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from workers.db import get_engine

    sys.path.insert(0, "/app")

    engine = get_engine()
    with Session(engine) as session:
        from workers.crawl_logger import CrawlLogger

        with CrawlLogger(
            session, task_type="compute_trends", celery_task_id=self.request.id
        ) as clog:
            # Build pillar cache for genre->family mapping
            try:
                pillar_cache = _build_pillar_cache(session)
            except Exception:
                logger.warning("Could not build pillar cache, families will be null")
                pillar_cache = {}

            # C8: exclude unreliable TrackID sets from set-level trend weighting
            # (adds to the roots-only filter, never replaces it). Same SQL fragment
            # the read services use, so one definition governs the exclusion.
            from trackid.reliability import set_reliable_sql

            set_reliable_frag = set_reliable_sql("s")

            # Masked catalog rows (hidden_reason set) are never scored: this query
            # does not go through catalog_visible, so BOTH detection branches
            # (radar + sets) filter `c.hidden_reason IS NULL` explicitly. A masked
            # row thus gets no radar_trends upsert, and its pre-existing row (older
            # computed_at) is removed by _purge_stale_trends in the same run.

            # Main query: scores + velocity in a single pass
            rows = session.execute(
                text("""
                WITH detections AS (
                    -- Radar tracks (playlists surveillées)
                    SELECT
                        rt.catalog_id,
                        'radar:' || rt.watched_entity_id::text AS entity_key,
                        rt.source,
                        rt.detected_at,
                        rt.is_initial_detection,
                        we.type AS entity_type,
                        we.track_count,
                        c.genres,
                        c.release_date
                    FROM radar_tracks rt
                    JOIN watched_entities we ON we.id = rt.watched_entity_id
                    JOIN catalog c ON c.id = rt.catalog_id
                    WHERE rt.catalog_id IS NOT NULL
                      AND c.hidden_reason IS NULL
                      AND rt.detected_at >= NOW() - MAKE_INTERVAL(days => :window)
                      AND rt.removed_at IS NULL

                    UNION ALL

                    -- Set tracks (tracklists DJ — poids 3x), COLLAPSED to one
                    -- row per LOGICAL set. TrackID hosts duplicate audiostreams
                    -- of the same show (re-uploads under distinct external_ids);
                    -- when a dup identifies < 3 tracks, the track-overlap dedup
                    -- (set_dedup_service.match_set, candidate bar = 3 shared
                    -- identified tracks) never even makes it a candidate, so the
                    -- duplicates stay separate roots. A single-track show would
                    -- then count once PER duplicate here — both in
                    -- COUNT(DISTINCT entity_key) and, worse, in the SUM(base_score)
                    -- that ranks trends (a track in 6 copies out-ranks everything).
                    -- So collapse on the SAME logical identity the set-dedup would
                    -- merge on — channel + normalized_title + reliable date (C13.e
                    -- event_date, else played_date) — BEFORE the score SUM, so one
                    -- show contributes exactly once. Falls back to the physical
                    -- set_id when the title isn't normalized yet, so unrelated sets
                    -- are NEVER collapsed (invariant #4: err toward separation).
                    SELECT
                        catalog_id,
                        entity_key,
                        'set' AS source,
                        MAX(detected_at) AS detected_at,
                        false AS is_initial_detection,
                        'set' AS entity_type,
                        MAX(track_count) AS track_count,
                        genres,
                        release_date
                    FROM (
                        SELECT
                            st.catalog_id,
                            CASE
                                WHEN s.normalized_title IS NOT NULL
                                     AND s.normalized_title <> ''
                                THEN 'setgrp:' || md5(
                                    s.normalized_title || '|'
                                    || COALESCE(lower(s.channel), '') || '|'
                                    || COALESCE(s.event_date::text,
                                                s.played_date::text, '')
                                )
                                ELSE 'set:' || st.set_id::text
                            END AS entity_key,
                            COALESCE(s.played_date::timestamptz, s.created_at)
                                AS detected_at,
                            (SELECT COUNT(*) FROM set_tracks st2
                             WHERE st2.set_id = s.id) AS track_count,
                            c.genres,
                            c.release_date
                        FROM set_tracks st
                        JOIN sets s ON s.id = st.set_id
                        JOIN catalog c ON c.id = st.catalog_id
                        WHERE st.catalog_id IS NOT NULL
                          AND c.hidden_reason IS NULL
                          AND s.parent_set_id IS NULL
                          AND """ + set_reliable_frag + """
                          AND COALESCE(s.played_date::timestamptz, s.created_at)
                              >= NOW() - MAKE_INTERVAL(days => :window)
                    ) set_detections
                    GROUP BY catalog_id, entity_key, genres, release_date

                    UNION ALL

                    -- Editorial charts (C15 lot 4, Beatport). top100 rows are
                    -- DAILY snapshots: one detection per (title, genre chart) in
                    -- the window, dated at the first presence (MIN), so a long
                    -- stay never inflates the score. dj_chart rows are one
                    -- publication each: one detection per (title, chart). The
                    -- chart size falls back to the chart's row count that day
                    -- (counted BEFORE the catalog filters, so unmatched rows
                    -- still size the chart). Same masked-row exclusion as the
                    -- other branches.
                    SELECT
                        catalog_id,
                        entity_key,
                        source,
                        MIN(chart_date)::timestamptz AS detected_at,
                        false AS is_initial_detection,
                        'chart' AS entity_type,
                        MAX(track_count) AS track_count,
                        genres,
                        release_date
                    FROM (
                        SELECT
                            e.catalog_id,
                            CASE e.kind
                                WHEN 'top100' THEN 'top100:'
                                ELSE 'djchart:'
                            END || e.chart_external_id AS entity_key,
                            CASE e.kind
                                WHEN 'top100' THEN 'beatport_top100'
                                ELSE 'beatport_dj_chart'
                            END AS source,
                            e.chart_date,
                            COALESCE(e.track_count, e.chart_rows) AS track_count,
                            c.genres,
                            c.release_date
                        FROM (
                            SELECT
                                ece.*,
                                COUNT(*) OVER (
                                    PARTITION BY ece.kind, ece.chart_external_id,
                                                 ece.chart_date
                                ) AS chart_rows
                            FROM editorial_chart_entries ece
                            WHERE ece.source = 'beatport'
                              AND ece.kind IN ('top100', 'dj_chart')
                              AND ece.chart_date
                                  >= (NOW() - MAKE_INTERVAL(days => :window))::date
                        ) e
                        JOIN catalog c ON c.id = e.catalog_id
                        WHERE e.catalog_id IS NOT NULL
                          AND c.hidden_reason IS NULL
                    ) chart_detections
                    GROUP BY catalog_id, entity_key, source, genres, release_date
                ),
                scores AS (
                    SELECT
                        catalog_id,
                        genres,
                        COUNT(DISTINCT source) AS source_count,
                        SUM(
                            POWER(0.5, EXTRACT(EPOCH FROM (NOW() - detected_at))
                                       / 86400.0 / 14.0)
                            -- Per-source weight (module docstring), bound params
                            -- overridable by env. Sets keep the entity_type test
                            -- of the former flat factor; playlists are keyed on
                            -- radar_tracks.source; unknown source = 1.0.
                            * CASE
                                WHEN entity_type = 'set' THEN :w_set
                                WHEN source = 'deezer' THEN :w_deezer
                                WHEN source = 'tidal' THEN :w_tidal
                                WHEN source = 'spotify' THEN :w_spotify
                                WHEN source = 'beatport' THEN :w_beatport
                                WHEN source = 'beatport_top100' THEN :w_top100
                                WHEN source = 'beatport_dj_chart' THEN :w_djchart
                                ELSE 1.0
                              END
                            * CASE
                                WHEN entity_type = 'set' AND track_count < :set_floor
                                  THEN SQRT(track_count) / :set_floor
                                ELSE 1.0 / SQRT(GREATEST(track_count, 1))
                              END
                        )
                        -- Freshness: non-linear decay by release age
                        -- 0-5y: 1.0→0.70 | 5-20y: 0.70→0.50 | 20y+: 0.50→0.10 floor
                        * CASE
                            WHEN release_date IS NULL THEN 1.0
                            WHEN EXTRACT(EPOCH FROM (NOW() - release_date::timestamptz)) / 86400.0 / 365.0 <= 5
                              THEN 1.0 - 0.06 * EXTRACT(EPOCH FROM (NOW() - release_date::timestamptz)) / 86400.0 / 365.0
                            WHEN EXTRACT(EPOCH FROM (NOW() - release_date::timestamptz)) / 86400.0 / 365.0 <= 20
                              THEN 0.70 - (0.20 / 15.0) * (EXTRACT(EPOCH FROM (NOW() - release_date::timestamptz)) / 86400.0 / 365.0 - 5)
                            ELSE GREATEST(0.50 - 0.01 * (EXTRACT(EPOCH FROM (NOW() - release_date::timestamptz)) / 86400.0 / 365.0 - 20), 0.10)
                          END
                        AS base_score,
                        COUNT(DISTINCT entity_key) AS detection_count,
                        COUNT(DISTINCT entity_key) FILTER (
                            WHERE entity_type = 'chart'
                        ) AS chart_detection_count
                    FROM detections
                    GROUP BY catalog_id, genres, release_date
                ),
                velocity AS (
                    SELECT
                        catalog_id,
                        COUNT(*) FILTER (
                            WHERE detected_at >= NOW() - INTERVAL '7 days'
                              AND NOT is_initial_detection
                        ) AS recent,
                        COUNT(*) FILTER (
                            WHERE detected_at >= NOW() - INTERVAL '14 days'
                              AND detected_at < NOW() - INTERVAL '7 days'
                              AND NOT is_initial_detection
                        ) AS previous
                    FROM detections
                    GROUP BY catalog_id
                )
                SELECT
                    s.catalog_id,
                    s.genres,
                    s.detection_count,
                    s.chart_detection_count,
                    s.source_count,
                    s.base_score
                        * (1 + 0.3 * (s.source_count - 1))
                        * (1 + 0.5 * LEAST(
                            GREATEST(
                                v.recent::float / GREATEST(v.previous, 1) - 1,
                                0
                            ), 5
                          ))
                    AS trend_score,
                    LEAST(
                        GREATEST(
                            v.recent::float / GREATEST(v.previous, 1) - 1,
                            0
                        ), 5
                    ) AS velocity,
                    (c.deezer_id IS NOT NULL OR c.beatport_id IS NOT NULL)
                        AS has_platform_link
                FROM scores s
                LEFT JOIN velocity v ON v.catalog_id = s.catalog_id
                JOIN catalog c ON c.id = s.catalog_id
            """),
                {
                    "window": window_days,
                    "set_floor": SET_SIZE_FLOOR,
                    **_source_weight_params(),
                },
            ).fetchall()

            if not rows:
                clog.set_stats({"upserted": 0, "chart_detections": 0})
                return {"upserted": 0}

            # Additive stat: chart detections scored this run (before the
            # platform-link filter, i.e. what the charts branch contributed).
            chart_detections = sum(r.chart_detection_count or 0 for r in rows)
            scored_count = len(rows)
            rows = _rows_with_platform_link(rows)
            hidden_no_link = scored_count - len(rows)

            # Assign family + compute ranks
            from datetime import datetime, timezone

            from models import RadarTrend
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            now = datetime.now(timezone.utc)

            # Build scored entries with family
            entries = []
            for r in rows:
                genres = r.genres if r.genres else []
                family = _genre_to_family(genres, pillar_cache)
                entries.append({
                    "catalog_id": r.catalog_id,
                    "trend_score": round(r.trend_score, 4),
                    "window_days": window_days,
                    "detection_count": r.detection_count,
                    "source_count": r.source_count,
                    "velocity": round(r.velocity or 0, 4),
                    "family": family,
                    "computed_at": now,
                })

            # Sort by score desc for global rank
            entries.sort(key=lambda e: e["trend_score"], reverse=True)
            for i, e in enumerate(entries, 1):
                e["rank_global"] = i

            # Rank within each family
            from collections import defaultdict

            by_family = defaultdict(list)
            for e in entries:
                if e["family"]:
                    by_family[e["family"]].append(e)
            for family_entries in by_family.values():
                # Already sorted by score desc (global sort)
                for i, e in enumerate(family_entries, 1):
                    e["rank_in_family"] = i

            # Entries without family get no family rank
            for e in entries:
                e.setdefault("rank_in_family", None)

            # Guard the radar_trends FK: a catalog row can be deleted concurrently
            # (merge-on-collision during the overlapping 07:00 Beatport enrich run)
            # between the detections SELECT above and this upsert. Re-checking
            # existence in Python only SHRINKS the race (1ff2683): a delete that
            # commits between the re-check and the INSERT's per-row FK trigger still
            # raises ForeignKeyViolation and sends the whole run to the DLQ
            # (DIGGY-APP-4/-1W, regressed 2026-10-10). So retry: each attempt rolls
            # back, re-filters against a fresh snapshot and re-inserts. Concurrent
            # deletes are bounded (the enrich merge run finishes) -> converges fast.
            from sqlalchemy.exc import IntegrityError

            purged = 0
            max_attempts = 3
            for attempt in range(1, max_attempts + 1):
                try:
                    if entries:
                        existing_ids = set(
                            session.execute(
                                text("SELECT id FROM catalog WHERE id = ANY(:ids)"),
                                {"ids": [e["catalog_id"] for e in entries]},
                            ).scalars()
                        )
                        if len(existing_ids) != len(entries):
                            dropped = len(entries) - len(existing_ids)
                            entries = [
                                e for e in entries if e["catalog_id"] in existing_ids
                            ]
                            logger.warning(
                                "compute_trends: dropped %d trend rows for catalog "
                                "ids deleted mid-run (FK guard)",
                                dropped,
                            )

                    if entries:
                        stmt = pg_insert(RadarTrend).values(entries)
                        stmt = stmt.on_conflict_do_update(
                            index_elements=["catalog_id"],
                            set_={
                                "trend_score": stmt.excluded.trend_score,
                                "window_days": stmt.excluded.window_days,
                                "detection_count": stmt.excluded.detection_count,
                                "source_count": stmt.excluded.source_count,
                                "velocity": stmt.excluded.velocity,
                                "family": stmt.excluded.family,
                                "rank_in_family": stmt.excluded.rank_in_family,
                                "rank_global": stmt.excluded.rank_global,
                                "computed_at": stmt.excluded.computed_at,
                            },
                        )
                        session.execute(stmt)
                    purged = _purge_stale_trends(session, now)
                    session.commit()
                    break
                except IntegrityError:
                    session.rollback()
                    if attempt == max_attempts:
                        raise
                    logger.warning(
                        "compute_trends: radar_trends FK violation (attempt %d/%d), "
                        "re-filtering against a fresh snapshot and retrying",
                        attempt,
                        max_attempts,
                    )

            logger.info(
                "compute_trends v2: upserted %d entries, purged %d stale, "
                "hidden %d without platform link",
                len(entries),
                purged,
                hidden_no_link,
            )
            clog.set_stats({
                "upserted": len(entries),
                "purged": purged,
                "hidden_no_link": hidden_no_link,
                "chart_detections": chart_detections,
            })

    return {
        "upserted": len(entries),
        "purged": purged,
        "hidden_no_link": hidden_no_link,
    }
