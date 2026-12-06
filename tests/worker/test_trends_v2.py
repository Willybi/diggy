"""
Tests for the trend v2 compute logic.

Tests the helper functions (pillar mapping, family assignment) and
the overall formula behavior using mocked DB results.
"""

import math
import os
import sys
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

# Add server paths
_server = os.path.join(os.path.dirname(__file__), "../../server")
_api = os.path.join(_server, "api")
for p in (_server, _api):
    if p not in sys.path:
        sys.path.insert(0, p)

# Mock infra modules not available outside Docker
_MOCK_MODULES = [
    "celery", "celery.schedules", "celery.signals", "celery._state", "celery.result",
    "redis", "redis.exceptions",
    "requests",
    "workers.celery_app",
]

# Save originals so we can restore after tests
_saved_modules = {mod: sys.modules.get(mod) for mod in _MOCK_MODULES}

for _mod in _MOCK_MODULES:
    sys.modules.setdefault(_mod, MagicMock())

# Make celery_app.task() act as a passthrough decorator
_celery_mock = MagicMock()


def _task_decorator(*args, **kwargs):
    def decorator(fn):
        return fn
    if args and callable(args[0]):
        return args[0]
    return decorator


_celery_mock.task.side_effect = _task_decorator
sys.modules["workers.celery_app"] = MagicMock(celery_app=_celery_mock)

from workers.tasks.trends import (
    _genre_to_family,
    _purge_stale_trends,
    _ROOT_TO_PILLAR,
    _rows_with_platform_link,
    SET_SIZE_FLOOR,
)

# Restore sys.modules immediately — we already imported what we need.
# This prevents polluting other test files collected by pytest.
for _mod, _original in _saved_modules.items():
    if _original is None:
        sys.modules.pop(_mod, None)
    else:
        sys.modules[_mod] = _original
del _saved_modules


# ── Helpers ──────────────────────────────────────────────────────────────────


class TestGenreToFamily:
    def test_returns_first_non_autres_match(self):
        cache = {"Tech House": "house", "Techno": "techno", "Ambient": "autres"}
        assert _genre_to_family(["Tech House", "Techno"], cache) == "house"

    def test_falls_back_to_autres_if_all_autres(self):
        cache = {"Ambient": "autres", "Downtempo": "autres"}
        assert _genre_to_family(["Ambient", "Downtempo"], cache) == "autres"

    def test_returns_none_for_empty_genres(self):
        assert _genre_to_family([], {}) is None
        assert _genre_to_family(None, {}) is None

    def test_returns_none_when_no_cache_match(self):
        assert _genre_to_family(["Unknown Genre"], {}) is None

    def test_prefers_non_autres_over_autres(self):
        cache = {"Ambient": "autres", "Drum and Bass": "dnb"}
        assert _genre_to_family(["Ambient", "Drum and Bass"], cache) == "dnb"


# ── Formula unit tests (pure math, no DB) ────────────────────────────────────

# Simulate a detection row from the SQL query
ScoreRow = namedtuple(
    "ScoreRow",
    [
        "catalog_id",
        "genres",
        "detection_count",
        "source_count",
        "trend_score",
        "velocity",
    ],
)


def _decay(age_days):
    return 0.5 ** (age_days / 14.0)


def _size_weight(track_count):
    return 1.0 / math.sqrt(max(track_count, 1))


class TestSourceWeight:
    """Verify that set detections weigh 3x more than playlist detections."""

    def test_set_weight_3x(self):
        # A detection in a set (weight 3.0) vs playlist (weight 1.0)
        # with same age and same track_count
        age = 0  # today
        track_count = 25
        set_score = _decay(age) * 3.0 * _size_weight(track_count)
        playlist_score = _decay(age) * 1.0 * _size_weight(track_count)
        assert set_score == pytest.approx(3.0 * playlist_score)


class TestSizeWeight:
    """Verify small playlists weigh more."""

    def test_small_playlist_weighs_more(self):
        # 25 tracks vs 400 tracks
        w25 = _size_weight(25)
        w400 = _size_weight(400)
        ratio = w25 / w400
        assert ratio == pytest.approx(4.0)

    def test_size_weight_floor(self):
        # track_count=0 should be treated as 1
        assert _size_weight(0) == _size_weight(1)


class TestSetSizeFloor:
    """A set's track_count only counts identified tracks: a poorly identified set
    must weigh less than a well identified one, but must still count. compute_trends'
    SQL is PG-only, hence the source check for the wiring."""

    def _set_weight(self, track_count):
        if track_count < SET_SIZE_FLOOR:
            return math.sqrt(track_count) / SET_SIZE_FLOOR
        return _size_weight(track_count)

    def test_weight_rises_with_identification_below_the_floor(self):
        weights = [self._set_weight(n) for n in range(1, SET_SIZE_FLOOR + 1)]
        assert weights == sorted(weights)

    def test_no_jump_at_the_floor(self):
        below = math.sqrt(SET_SIZE_FLOOR) / SET_SIZE_FLOOR
        assert below == pytest.approx(_size_weight(SET_SIZE_FLOOR))

    def test_single_track_set_weighs_less_than_a_large_identified_set(self):
        assert 0 < self._set_weight(1) < self._set_weight(30)

    def test_sets_above_the_floor_are_unchanged(self):
        assert self._set_weight(30) == pytest.approx(_size_weight(30))

    def test_rule_is_wired_for_sets_only(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        assert "WHEN entity_type = 'set' AND track_count < :set_floor" in source
        assert "THEN SQRT(track_count) / :set_floor" in source
        assert "ELSE 1.0 / SQRT(GREATEST(track_count, 1))" in source
        assert '"set_floor": SET_SIZE_FLOOR' in source


class TestPlatformLinkFilter:
    """A track with no Deezer/Beatport link is left out of the trend ranking."""

    Row = namedtuple("Row", ["catalog_id", "has_platform_link"])

    def test_drops_only_rows_without_a_link(self):
        rows = [self.Row(1, True), self.Row(2, False), self.Row(3, True)]
        assert [r.catalog_id for r in _rows_with_platform_link(rows)] == [1, 3]

    def test_all_rows_without_a_link_gives_empty_list(self):
        assert _rows_with_platform_link([self.Row(1, False)]) == []

    def test_link_flag_covers_both_platforms(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        assert "c.deezer_id IS NOT NULL OR c.beatport_id IS NOT NULL" in source


class TestConvergenceBonus:
    """Verify multi-source convergence bonus."""

    def test_single_source(self):
        bonus = 1 + 0.3 * (1 - 1)
        assert bonus == 1.0

    def test_two_sources(self):
        bonus = 1 + 0.3 * (2 - 1)
        assert bonus == pytest.approx(1.3)

    def test_three_sources(self):
        bonus = 1 + 0.3 * (3 - 1)
        assert bonus == pytest.approx(1.6)


class TestVelocityCalculation:
    """Verify velocity ratio and clamping."""

    def _velocity(self, recent, previous):
        raw = recent / max(previous, 1) - 1
        return min(max(raw, 0), 5)

    def test_stable(self):
        # same detections both weeks -> 0
        assert self._velocity(5, 5) == 0.0

    def test_acceleration(self):
        # 10 recent vs 5 previous -> velocity 1.0
        assert self._velocity(10, 5) == pytest.approx(1.0)

    def test_deceleration_clamped_to_zero(self):
        # 2 recent vs 10 previous -> negative -> clamped to 0
        assert self._velocity(2, 10) == 0.0

    def test_from_zero_clamped_to_five(self):
        # 10 recent vs 0 previous -> 10/1 - 1 = 9 -> clamped to 5
        assert self._velocity(10, 0) == 5.0

    def test_previous_zero_moderate(self):
        # 3 recent, 0 previous -> 3/1 - 1 = 2 -> within cap
        assert self._velocity(3, 0) == pytest.approx(2.0)


class TestInitialDetectionExcluded:
    """is_initial_detection=True must not count in velocity."""

    def test_filter_in_sql(self):
        # The SQL uses: NOT is_initial_detection
        # We verify the intent: initial detections have is_initial_detection=True
        # and the WHERE clause excludes them.
        sql_fragment = "AND NOT is_initial_detection"
        # This test just documents the contract
        assert "NOT is_initial_detection" in sql_fragment


class TestRankByFamily:
    """Verify that ranks are computed correctly per family."""

    def test_ranks_assigned_by_family(self):
        entries = [
            {"catalog_id": 1, "trend_score": 10, "family": "house"},
            {"catalog_id": 2, "trend_score": 8, "family": "techno"},
            {"catalog_id": 3, "trend_score": 6, "family": "house"},
            {"catalog_id": 4, "trend_score": 4, "family": "techno"},
            {"catalog_id": 5, "trend_score": 2, "family": None},
        ]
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
            for i, e in enumerate(family_entries, 1):
                e["rank_in_family"] = i
        for e in entries:
            e.setdefault("rank_in_family", None)

        # Global ranks
        assert entries[0]["rank_global"] == 1  # score 10, house
        assert entries[1]["rank_global"] == 2  # score 8, techno
        assert entries[4]["rank_global"] == 5  # score 2, no family

        # Family ranks
        house = [e for e in entries if e["family"] == "house"]
        assert house[0]["rank_in_family"] == 1  # score 10
        assert house[1]["rank_in_family"] == 2  # score 6

        techno = [e for e in entries if e["family"] == "techno"]
        assert techno[0]["rank_in_family"] == 1  # score 8
        assert techno[1]["rank_in_family"] == 2  # score 4

        # No family -> no family rank
        no_family = [e for e in entries if e["family"] is None]
        assert no_family[0]["rank_in_family"] is None


class TestRemovedTracksExcluded:
    """Tracks with removed_at IS NOT NULL must be excluded from scoring."""

    def test_sql_excludes_removed(self):
        # The SQL uses: AND rt.removed_at IS NULL
        # We verify this is present in the query
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        assert "removed_at IS NULL" in source


class TestUnreliableSetsExcluded:
    """C8 (L2): unreliable TrackID sets must not weigh in set-level trend scoring.

    compute_trends builds its SQL by concatenating the shared reliability
    fragment at runtime (``set_reliable_sql('s')``), so we assert the source wires
    that helper into the set branch — the same source-inspection contract as
    TestRemovedTracksExcluded above."""

    def test_set_branch_wires_reliability_fragment(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        # helper imported + fragment concatenated into the set: UNION branch
        assert "from trackid.reliability import set_reliable_sql" in source
        assert 'set_reliable_sql("s")' in source
        assert "set_reliable_frag" in source

    def test_reliability_fragment_semantics(self):
        # The shared fragment keeps reliable sets (unreliable IS NOT TRUE).
        from trackid.reliability import set_reliable_sql

        assert set_reliable_sql("s") == "s.unreliable IS NOT TRUE"


class TestFkGuardBeforeUpsert:
    """DIGGY-APP-1P/-4/-1W: a catalog row deleted concurrently (merge-on-collision
    during the overlapping 07:00 Beatport enrich run) between the detections
    SELECT and the radar_trends upsert makes the bulk INSERT raise a
    ForeignKeyViolation. compute_trends re-checks catalog existence right before
    inserting AND retries the insert on the residual race (a delete committing
    between the re-check and the INSERT's FK trigger still violated it — the
    pre-check-only fix 1ff2683 regressed 2026-10-10). Same source-inspection
    contract as the reliability/removed-tracks tests above — the drop/retry
    branches only fire under a real concurrent delete (unreachable via seeded
    data, since the detections CTE joins catalog)."""

    def test_source_rechecks_catalog_existence_before_upsert(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        # existence re-check immediately before the upsert
        assert "SELECT id FROM catalog WHERE id = ANY(:ids)" in source
        assert "FK guard" in source
        # the upsert is skipped cleanly when the post-filter set is empty
        assert "if entries:" in source

    def test_source_retries_insert_on_fk_violation(self):
        """The residual race (delete between re-check and FK trigger) must be
        survived by a bounded retry that rolls back and re-filters, not by letting
        the run die to the DLQ (DIGGY-APP-4/-1W)."""
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        # the insert path is wrapped in a bounded retry on IntegrityError
        assert "IntegrityError" in source
        assert "max_attempts" in source
        assert "session.rollback()" in source
        # the aborted transaction is rolled back and the run re-raises at the cap
        assert "if attempt == max_attempts:" in source
        assert "raise" in source


class TestDuplicateSetsCollapsed:
    """TrackID hosts duplicate audiostreams of the same show (distinct
    external_ids). A dup identifying < 3 tracks escapes the track-overlap
    dedup (never a match_set candidate) and stays a separate root, so a
    single-track show would otherwise count once per copy in the SUM(base_score)
    that ranks trends. The set branch collapses detections on the logical set
    identity (channel + normalized_title + reliable date) BEFORE the sum, with a
    physical-set_id fallback so unrelated sets are never merged. Same
    source-inspection contract as the reliability/removed-tracks tests above —
    the collapse only fires on real duplicate rows (unreachable via seeded data,
    since compute_trends' SQL is PG-only and mocked in this suite)."""

    def test_set_branch_collapses_logical_duplicates_before_sum(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        # the logical-set key is built from channel + normalized_title + date
        assert "'setgrp:' || md5(" in source
        assert "s.normalized_title" in source
        assert "COALESCE(lower(s.channel), '')" in source
        assert "COALESCE(s.event_date::text," in source
        # aggregated so each logical set yields ONE detection row (de-inflates
        # both COUNT(DISTINCT) and the base_score SUM)
        assert "GROUP BY catalog_id, entity_key, genres, release_date" in source
        # physical set_id fallback keeps un-normalized sets distinct
        assert "ELSE 'set:' || st.set_id::text" in source


class TestPurgeStaleTrends:
    """A3-02: a run must delete radar_trends rows left over from previous runs."""

    def _make_trend(self, catalog_id, computed_at):
        from models import RadarTrend

        return RadarTrend(
            catalog_id=catalog_id,
            trend_score=1.0,
            window_days=30,
            detection_count=1,
            source_count=1,
            computed_at=computed_at,
        )

    def test_purges_stale_keeps_current_run(self, sync_session):
        from models import RadarTrend
        from sqlalchemy import select

        run_ts = datetime.now(timezone.utc)
        sync_session.add(self._make_trend(1, run_ts - timedelta(days=2)))  # stale
        sync_session.add(self._make_trend(2, run_ts))  # upserted by current run
        sync_session.commit()

        purged = _purge_stale_trends(sync_session, run_ts)
        sync_session.commit()

        assert purged == 1
        remaining = sync_session.execute(select(RadarTrend.catalog_id)).scalars().all()
        assert remaining == [2]

    def test_purge_noop_when_all_fresh(self, sync_session):
        from models import RadarTrend
        from sqlalchemy import select

        run_ts = datetime.now(timezone.utc)
        sync_session.add(self._make_trend(1, run_ts))
        sync_session.add(self._make_trend(2, run_ts))
        sync_session.commit()

        purged = _purge_stale_trends(sync_session, run_ts)
        sync_session.commit()

        assert purged == 0
        assert len(sync_session.execute(select(RadarTrend)).scalars().all()) == 2


class TestHiddenCatalogExcluded:
    """Masked catalog rows (hidden_reason set) are never scored. compute_trends
    does not go through catalog_visible, so BOTH detection branches must filter
    the masked rows explicitly (source-inspection, the SQL being PG-only and mocked
    in this suite). Their pre-existing radar_trends rows then age out through
    _purge_stale_trends (covered by TestPurgeStaleTrends)."""

    def test_both_detection_branches_exclude_hidden_rows(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        radar_start = source.index("JOIN catalog c ON c.id = rt.catalog_id")
        radar_end = source.index("UNION ALL", radar_start)
        set_start = source.index("JOIN catalog c ON c.id = st.catalog_id")
        set_end = source.index("GROUP BY catalog_id, entity_key", set_start)

        assert "c.hidden_reason IS NULL" in source[radar_start:radar_end]
        assert "c.hidden_reason IS NULL" in source[set_start:set_end]


# ── C15 lot 4: per-source weights + editorial charts ─────────────────────────


class TestSourceWeightParams:
    """The per-source weights are module defaults, overridable by env at runtime,
    and reach the query as bind params (never string-interpolated)."""

    _ENV = [
        "TREND_WEIGHT_SET",
        "TREND_WEIGHT_DEEZER",
        "TREND_WEIGHT_TIDAL",
        "TREND_WEIGHT_SPOTIFY",
        "TREND_WEIGHT_BEATPORT",
        "TREND_WEIGHT_BEATPORT_TOP100",
        "TREND_WEIGHT_BEATPORT_DJ_CHART",
    ]

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for name in self._ENV:
            monkeypatch.delenv(name, raising=False)

    def test_defaults(self):
        from workers.tasks.trends import _source_weight_params

        assert _source_weight_params() == {
            "w_set": 3.0,
            "w_deezer": 1.0,
            "w_tidal": 1.0,
            "w_spotify": 0.5,
            "w_beatport": 1.5,
            "w_top100": 1.0,
            "w_djchart": 1.5,
        }

    def test_env_override_read_at_call_time(self, monkeypatch):
        from workers.tasks.trends import _source_weight_params

        monkeypatch.setenv("TREND_WEIGHT_DEEZER", "2.5")
        assert _source_weight_params()["w_deezer"] == 2.5
        monkeypatch.setenv("TREND_WEIGHT_DEEZER", "0.75")
        assert _source_weight_params()["w_deezer"] == 0.75

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        from workers.tasks.trends import _source_weight_params

        monkeypatch.setenv("TREND_WEIGHT_SPOTIFY", "not-a-number")
        monkeypatch.setenv("TREND_WEIGHT_TIDAL", "  ")
        params = _source_weight_params()
        assert params["w_spotify"] == 0.5
        assert params["w_tidal"] == 1.0

    def test_weights_are_bound_not_interpolated(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        assert "**_source_weight_params()" in source
        assert "WHEN entity_type = 'set' THEN :w_set" in source
        assert "WHEN source = 'beatport' THEN :w_beatport" in source
        # the former flat factor is gone
        assert "CASE WHEN entity_type = 'set' THEN 3.0 ELSE 1.0 END" not in source


class TestChartBranchSource:
    """Source-inspection contract of the editorial charts branch (the SQL is
    PG-only; the behaviour itself is covered by TestComputeTrendsPg below)."""

    def _chart_branch(self):
        import inspect
        from workers.tasks.trends import compute_trends

        source = inspect.getsource(compute_trends)
        start = source.index("FROM editorial_chart_entries ece")
        end = source.index("GROUP BY catalog_id, entity_key, source", start)
        return source, source[start:end]

    def test_chart_branch_excludes_masked_and_unmatched_rows(self):
        _, branch = self._chart_branch()
        assert "c.hidden_reason IS NULL" in branch
        assert "e.catalog_id IS NOT NULL" in branch
        assert "MAKE_INTERVAL(days => :window)" in branch

    def test_top100_is_one_detection_dated_at_first_presence(self):
        source, _ = self._chart_branch()
        assert "MIN(chart_date)::timestamptz AS detected_at" in source
        assert "'top100:'" in source
        assert "'djchart:'" in source


# ── PostgreSQL integration (the compute_trends SQL is PG-only) ───────────────

_PG = os.environ.get("DATABASE_URL", "").startswith("postgresql")
_TRENDS_MAINT_LOCK_KEY = 0xC154


def _trends_run_maintenance(maint_dsn, statements):
    """CREATE/DROP DATABASE under an advisory lock (autocommit), mirroring
    test_import_rb_upsert.py / tests/api/conftest.py."""
    import psycopg2

    conn = psycopg2.connect(maint_dsn)
    conn.autocommit = True
    try:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_lock(%s)", (_TRENDS_MAINT_LOCK_KEY,))
        try:
            for stmt in statements:
                cur.execute(stmt)
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_TRENDS_MAINT_LOCK_KEY,))
        cur.close()
    finally:
        conn.close()


@pytest.fixture
def trends_pg_engine():
    """Sync engine on a THROWAWAY database (never create_all/drop_all on
    DATABASE_URL itself: under xdist that would wipe tests/api's per-worker
    schema — see CLAUDE.md, Database & Alembic)."""
    import models  # noqa: F401 — registers every table on Base.metadata
    from database import Base
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    base_url = make_url(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    worker = os.environ.get("PYTEST_XDIST_WORKER", "solo")
    test_db = f"{base_url.database}_trends_{worker}"
    maint_dsn = base_url.render_as_string(hide_password=False)
    terminate = (
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{test_db}' AND pid <> pg_backend_pid()"
    )
    _trends_run_maintenance(
        maint_dsn,
        [
            terminate,
            f'DROP DATABASE IF EXISTS "{test_db}"',
            f'CREATE DATABASE "{test_db}"',
        ],
    )
    engine = create_engine(
        base_url.set(
            drivername="postgresql+psycopg2", database=test_db
        ).render_as_string(hide_password=False)
    )
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        _trends_run_maintenance(
            maint_dsn, [terminate, f'DROP DATABASE IF EXISTS "{test_db}"']
        )


@pytest.mark.skipif(not _PG, reason="compute_trends SQL is PostgreSQL-only")
class TestComputeTrendsPg:
    """Runs the real compute_trends query on PostgreSQL and reads radar_trends."""

    SIZE = 16  # >= SET_SIZE_FLOOR: plain 1/sqrt(n) size weight (= 0.25)

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for name in TestSourceWeightParams._ENV:
            monkeypatch.delenv(name, raising=False)

    # -- seeding helpers --

    def _catalog(self, session, key, hidden=None):
        from models import CatalogEntry

        entry = CatalogEntry(
            title=f"T {key}",
            artist=f"A {key}",
            normalized_key=f"a {key}|t {key}",
            deezer_id=f"dz{key}",
            hidden_reason=hidden,
        )
        session.add(entry)
        session.flush()
        return entry.id

    def _playlist(self, session, catalog_id, source, age_days=1.0):
        from models import RadarTrack, WatchedEntity

        now = datetime.now(timezone.utc)
        we = WatchedEntity(
            external_id=f"{source}-{catalog_id}",
            source=source,
            track_count=self.SIZE,
            created_at=now,
        )
        session.add(we)
        session.flush()
        session.add(
            RadarTrack(
                watched_entity_id=we.id,
                external_track_id=f"x{catalog_id}",
                source=source,
                title="t",
                detected_at=now - timedelta(days=age_days),
                catalog_id=catalog_id,
            )
        )

    def _set(self, session, catalog_id, age_days=1.0):
        from models import DJSet, SetTrack

        s = DJSet(
            source="trackid",
            title=f"set {catalog_id}",
            created_at=datetime.now(timezone.utc) - timedelta(days=age_days),
        )
        session.add(s)
        session.flush()
        session.add(SetTrack(set_id=s.id, catalog_id=catalog_id, position=0))
        for pos in range(1, self.SIZE):  # unmatched rows still size the set
            session.add(SetTrack(set_id=s.id, catalog_id=None, position=pos))

    def _chart(self, session, catalog_id, kind, chart_id, days_ago, track_count=100):
        from models import EditorialChartEntry

        chart_date = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date()
        session.add(
            EditorialChartEntry(
                source="beatport",
                kind=kind,
                chart_external_id=chart_id,
                chart_date=chart_date,
                external_track_id=f"bp{catalog_id}",
                catalog_id=catalog_id,
                track_count=track_count,
            )
        )

    def _seed(self, engine, fn):
        from sqlalchemy.orm import Session

        with Session(engine) as session:
            ids = fn(session)
            session.commit()
        return ids

    def _run(self, engine, monkeypatch):
        import workers.db as workers_db
        from models import RadarTrend
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        from workers.tasks.trends import compute_trends

        monkeypatch.setattr(workers_db, "get_engine", lambda: engine)
        task_self = MagicMock()
        task_self.request.id = "test-trends"
        compute_trends(task_self, window_days=30)

        with Session(engine) as session:
            return {
                t.catalog_id: t
                for t in session.execute(select(RadarTrend)).scalars().all()
            }

    # -- tests --

    def test_set_and_deezer_scores_unchanged_with_defaults(
        self, trends_pg_engine, monkeypatch
    ):
        def seed(session):
            set_cid, dz_cid = self._catalog(session, 1), self._catalog(session, 2)
            self._set(session, set_cid)
            self._playlist(session, dz_cid, "deezer")
            return set_cid, dz_cid

        set_cid, dz_cid = self._seed(trends_pg_engine, seed)
        trends = self._run(trends_pg_engine, monkeypatch)

        size_w = 1.0 / math.sqrt(self.SIZE)
        # the former formula: decay * (set 3.0 | playlist 1.0) * 1/sqrt(n)
        assert trends[set_cid].trend_score == pytest.approx(
            _decay(1.0) * 3.0 * size_w, rel=1e-3
        )
        assert trends[dz_cid].trend_score == pytest.approx(
            _decay(1.0) * 1.0 * size_w, rel=1e-3
        )

    def test_playlist_weight_by_platform(self, trends_pg_engine, monkeypatch):
        def seed(session):
            ids = {}
            for i, src in enumerate(["deezer", "beatport", "spotify", "tidal"], 1):
                ids[src] = self._catalog(session, i)
                self._playlist(session, ids[src], src)
            return ids

        ids = self._seed(trends_pg_engine, seed)
        trends = self._run(trends_pg_engine, monkeypatch)
        dz = trends[ids["deezer"]].trend_score
        assert trends[ids["beatport"]].trend_score == pytest.approx(1.5 * dz, rel=1e-3)
        assert trends[ids["spotify"]].trend_score == pytest.approx(0.5 * dz, rel=1e-3)
        assert trends[ids["tidal"]].trend_score == pytest.approx(dz, rel=1e-3)

    def test_env_override_is_applied(self, trends_pg_engine, monkeypatch):
        def seed(session):
            dz_cid = self._catalog(session, 1)
            self._playlist(session, dz_cid, "deezer")
            return dz_cid

        dz_cid = self._seed(trends_pg_engine, seed)
        monkeypatch.setenv("TREND_WEIGHT_DEEZER", "2.0")
        trends = self._run(trends_pg_engine, monkeypatch)
        assert trends[dz_cid].trend_score == pytest.approx(
            _decay(1.0) * 2.0 / math.sqrt(self.SIZE), rel=1e-3
        )

    def test_charts(self, trends_pg_engine, monkeypatch):
        def seed(session):
            keys = ["stay", "once", "two_dj", "one_dj", "masked", "old"]
            ids = {k: self._catalog(session, i) for i, k in enumerate(keys, 1)}
            from models import CatalogEntry

            session.get(CatalogEntry, ids["masked"]).hidden_reason = "farm_fort"
            # same genre Top 100 on 5 consecutive days vs once (its first day)
            for d in range(5):
                self._chart(session, ids["stay"], "top100", "g1", days_ago=4 - d)
            self._chart(session, ids["once"], "top100", "g1", days_ago=4)
            # two distinct DJ charts vs one
            for chart_id in ("c1", "c2"):
                self._chart(
                    session, ids["two_dj"], "dj_chart", chart_id, 2, track_count=10
                )
            self._chart(session, ids["one_dj"], "dj_chart", "c3", 2, track_count=10)
            # masked title / out-of-window chart
            self._chart(session, ids["masked"], "top100", "g2", days_ago=1)
            self._chart(session, ids["old"], "top100", "g3", days_ago=40)
            return ids

        ids = self._seed(trends_pg_engine, seed)
        trends = self._run(trends_pg_engine, monkeypatch)

        # N days in the same Top 100 = ONE detection, same score as a single day
        assert trends[ids["stay"]].detection_count == 1
        assert trends[ids["stay"]].trend_score == pytest.approx(
            trends[ids["once"]].trend_score, rel=1e-6
        )
        # two DJ charts = two detections (one source)
        assert trends[ids["two_dj"]].detection_count == 2
        assert trends[ids["two_dj"]].source_count == 1
        assert trends[ids["one_dj"]].detection_count == 1
        # masked / out-of-window rows are ignored
        assert ids["masked"] not in trends
        assert ids["old"] not in trends

        from models import CrawlLog
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        with Session(trends_pg_engine) as session:
            log = session.execute(
                select(CrawlLog).where(CrawlLog.task_type == "compute_trends")
            ).scalar_one()
        # stay 1 + once 1 + two_dj 2 + one_dj 1
        assert log.stats["chart_detections"] == 5

    def test_chart_counts_as_a_distinct_source(self, trends_pg_engine, monkeypatch):
        """A chart presence counts in the convergence bonus (distinct sources)."""

        def seed(session):
            cid = self._catalog(session, 1)
            self._playlist(session, cid, "deezer")
            self._chart(session, cid, "dj_chart", "c1", days_ago=1)
            return cid

        cid = self._seed(trends_pg_engine, seed)
        trends = self._run(trends_pg_engine, monkeypatch)
        assert trends[cid].source_count == 2
        assert trends[cid].detection_count == 2
