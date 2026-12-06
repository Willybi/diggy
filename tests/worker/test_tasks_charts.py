"""Tests for the C15 lot 3 Beatport charts task (workers/tasks/charts).

Same conventions as test_tasks_playlists.py:

  * the single-instance Redis lock in the task WRAPPER — celery/redis mocked
    via sys.modules, the run body stubbed;
  * the CORE ``_ingest`` — driven against the shared sync SQLite
    ``sync_session`` fixture with the network replaced by a fake ``HttpPool``
    (``beatport_curation.run_beatport`` routed to it) and the lot 2 genre
    selection + the lot 1 payload stamp stubbed, so the parsing → catalog
    attach → chart rows writes run for real.

The AV9 deadline clock is faked by replacing the task module's ``time``
attribute (never the global one). Parallel-safe: every test has its own
in-memory DB and only monkeypatches (auto-restored).
"""
import asyncio
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

for _mod in [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions", "curl_cffi",
]:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()


class _FakeSoftTimeLimitExceeded(Exception):
    pass


_celery_exceptions = sys.modules.setdefault("celery.exceptions", MagicMock())
if not isinstance(getattr(_celery_exceptions, "SoftTimeLimitExceeded", None), type):
    _celery_exceptions.SoftTimeLimitExceeded = _FakeSoftTimeLimitExceeded


def _task_decorator(*args, **kwargs):
    def decorator(fn):
        fn.name = kwargs.get("name", fn.__name__)
        fn.autoretry_for = kwargs.get("autoretry_for", ())
        fn.soft_time_limit = kwargs.get("soft_time_limit")
        fn.time_limit = kwargs.get("time_limit")
        fn.delay = MagicMock()
        return fn
    if args and callable(args[0]):
        return _task_decorator()(args[0])
    return decorator


_celery_mock = MagicMock()
_celery_mock.task.side_effect = _task_decorator
_celery_app_mod = MagicMock(celery_app=_celery_mock, REDIS_URL="redis://test")

NOW = datetime(2026, 12, 6, 0, 20, tzinfo=timezone.utc)
TODAY = NOW.date()
YESTERDAY = TODAY - timedelta(days=1)


@pytest.fixture
def ch_task(monkeypatch):
    """Import the real task module with celery mocked (fresh workers.tasks)."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import models  # noqa: F401  (register every table before create_all)
    import workers.tasks.charts as ch_task

    return ch_task


# ── Wrapper: single-instance Redis lock ──────────────────────────────────────


@pytest.fixture
def lock_redis(monkeypatch):
    client = MagicMock()
    client.set.return_value = True
    client.get.return_value = "task-ch"
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def lock_self():
    task_self = MagicMock()
    task_self.request.id = "task-ch"
    return task_self


class TestIngestChartsLock:
    def test_skips_when_lock_held(self, ch_task, lock_redis, lock_self, monkeypatch):
        run = MagicMock()
        monkeypatch.setattr(ch_task, "_run_ingest_beatport_charts", run)
        lock_redis.set.return_value = False
        lock_redis.get.return_value = "task-other"

        result = ch_task.ingest_beatport_charts(lock_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()

    def test_acquires_runs_and_releases(
        self, ch_task, lock_redis, lock_self, monkeypatch
    ):
        monkeypatch.setattr(
            ch_task, "_run_ingest_beatport_charts", MagicMock(return_value={"ok": 1})
        )
        assert ch_task.ingest_beatport_charts(lock_self) == {"ok": 1}
        args, kwargs = lock_redis.set.call_args
        assert args[0] == "lock:ingest_beatport_charts"
        assert kwargs["nx"] is True
        assert kwargs["ex"] == ch_task.BEATPORT_CHARTS_LOCK_TTL
        lock_redis.delete.assert_called_once_with("lock:ingest_beatport_charts")

    def test_limits_and_no_autoretry(self, ch_task):
        assert (
            ch_task.BEATPORT_CHARTS_LOCK_TTL
            > ch_task.BEATPORT_CHARTS_TIME_LIMIT
            > ch_task.BEATPORT_CHARTS_SOFT_TIME_LIMIT
            > ch_task.BEATPORT_CHARTS_DEADLINE_MARGIN
            > 0
        )
        assert ch_task.ingest_beatport_charts.autoretry_for == ()


# ── Beat / route / Sentry cron registration (source-level) ───────────────────


class TestRegistration:
    def _celery_source(self):
        with open(
            os.path.join(_SERVER_PATH, "workers", "celery_app.py"), encoding="utf-8"
        ) as f:
            return f.read()

    def test_beat_entry_route_and_cron(self):
        source = self._celery_source()
        assert re.search(
            r'"task":\s*"workers\.tasks\.ingest_beatport_charts",\s*'
            r'"schedule":\s*crontab\(hour=1, minute=20\)',
            source,
        )
        assert '"workers.tasks.ingest_beatport_charts": {"queue": "enrich"}' in source
        with open(
            os.path.join(_SERVER_PATH, "workers", "sentry_cron.py"), encoding="utf-8"
        ) as f:
            assert '"workers.tasks.ingest_beatport_charts": "20 1 * * *"' in f.read()

    def test_exported_by_tasks_package(self):
        with open(
            os.path.join(_SERVER_PATH, "workers", "tasks", "__init__.py"),
            encoding="utf-8",
        ) as f:
            source = f.read()
        assert "from workers.tasks.charts import ingest_beatport_charts" in source
        assert '"ingest_beatport_charts"' in source


# ── Parsing (pure) ───────────────────────────────────────────────────────────


def _track(tid, name="Song", isrc=None, artist="Artist A", mix="Original Mix"):
    return {
        "id": tid,
        "name": f"{name} {tid}",
        "mix_name": mix,
        "artists": [{"name": artist}],
        "isrc": isrc,
        "length_ms": 300000,
    }


class TestParseChartTracks:
    def test_enveloped_items_keep_their_position(self, ch_task):
        items = [
            {"id": 9, "position": 3, "track": _track(1)},
            {"id": 8, "position": 1, "track": _track(2)},
        ]
        parsed = ch_task.parse_chart_tracks(items)
        assert [(raw["id"], pos) for raw, pos in parsed] == [(1, 3), (2, 1)]

    def test_bare_items_rank_in_order_and_skip_unusable(self, ch_task):
        items = [_track(1), None, "x", {"name": "no id"}, {"track": {}}, _track(2)]
        parsed = ch_task.parse_chart_tracks(items)
        assert [(raw["id"], pos) for raw, pos in parsed] == [(1, 1), (2, 2)]

    def test_duplicate_track_kept_once(self, ch_task):
        parsed = ch_task.parse_chart_tracks([_track(1), _track(1), _track(2)])
        assert [raw["id"] for raw, _ in parsed] == [1, 2]

    def test_bad_envelope_position_falls_back_to_rank(self, ch_task):
        parsed = ch_task.parse_chart_tracks([{"position": "x", "track": _track(1)}])
        assert parsed[0][1] == 1

    def test_none_and_empty(self, ch_task):
        assert ch_task.parse_chart_tracks(None) == []
        assert ch_task.parse_chart_tracks([]) == []


class TestParseChartListing:
    def test_parses_publish_date_with_offset(self, ch_task):
        charts = ch_task.parse_chart_listing(
            [
                {
                    "id": 42,
                    "name": " My Chart ",
                    "publish_date": "2026-12-05T21:59:33-07:00",
                    "track_count": "10",
                    "genres": [{"id": 6}],
                }
            ]
        )
        assert charts == [
            {
                "id": "42",
                "name": "My Chart",
                "published_at": datetime(
                    2026, 12, 5, 21, 59, 33,
                    tzinfo=timezone(timedelta(hours=-7)),
                ),
                "track_count": 10,
            }
        ]
        # The publication DAY is the publisher-local date of the ISO string.
        assert charts[0]["published_at"].date() == date(2026, 12, 5)

    def test_drops_charts_without_id_or_date(self, ch_task):
        charts = ch_task.parse_chart_listing(
            [
                {"name": "no id", "publish_date": "2026-12-05"},
                {"id": 1, "publish_date": None},
                {"id": 2, "publish_date": "garbage"},
                "not a dict",
                {"id": 3, "publish_date": "2026-12-05"},
            ]
        )
        assert [c["id"] for c in charts] == ["3"]
        assert charts[0]["published_at"].tzinfo is not None
        assert charts[0]["track_count"] is None


# ── Core: _ingest over a sync SQLite session ─────────────────────────────────

TOP100_TRACKS = [
    {"id": 1, "position": 1, "track": _track(101, isrc="GBAAA2600101")},
    {"id": 2, "position": 2, "track": _track(102)},
]


def _chart(cid, day, track_count=2):
    return {
        "id": cid,
        "name": f"Chart {cid}",
        "publish_date": f"{day.isoformat()}T10:00:00-07:00",
        "track_count": track_count,
        "genres": [{"id": 5}],
        "person": {"owner_name": "DJ", "owner_type": "djprofile"},
    }


class _FakePool:
    """Answers ``beatport_api_get`` from a path → payload (or exception) map."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def beatport_api_get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        answer = self.routes.get(path)
        if callable(answer):
            answer = answer(path, params or {})
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            return {"results": [], "next": None}
        return answer


def _page(results):
    return {"results": results, "next": None, "count": len(results)}


def _default_routes():
    return {
        "/catalog/genres/5/top/100/": _page(TOP100_TRACKS),
        "/catalog/charts/": _page([_chart(900, YESTERDAY), _chart(901, YESTERDAY)]),
        "/catalog/charts/900/tracks/": _page(
            [{"position": 1, "track": _track(201)}, {"position": 2, "track": _track(101)}]
        ),
        "/catalog/charts/901/tracks/": _page([_track(202)]),
    }


@pytest.fixture
def env(ch_task, monkeypatch):
    """Fake network + genres + stamp; returns a namespace to drive the core."""
    from workers import beatport_curation as bc

    state = SimpleNamespace(
        pools=[], routes=_default_routes(), genres=[(5, "Techno")], stamp=MagicMock()
    )
    state.stamp.return_value = True

    def fake_run(factory, *, beatport_reserve=0):
        assert beatport_reserve == 0
        pool = _FakePool(state.routes)
        state.pools.append(pool)
        return asyncio.run(factory(pool))

    monkeypatch.setattr(bc, "run_beatport", fake_run)
    monkeypatch.setattr(
        bc, "relevant_beatport_genres", lambda session, redis_client=None: state.genres
    )
    monkeypatch.setattr(bc, "stamp_beatport_payload", state.stamp)
    for var in (
        "BEATPORT_CHARTS_MAX_PER_RUN",
        "BEATPORT_CHARTS_MAX_AGE_DAYS",
        "EDITORIAL_CHARTS_RETENTION_DAYS",
    ):
        monkeypatch.delenv(var, raising=False)
    return state


def _run(ch_task, session, deadline=None):
    stats = ch_task._new_stats()
    ch_task._ingest(
        session,
        stats,
        deadline=deadline if deadline is not None else float("inf"),
        now=NOW,
    )
    return stats


def _rows(session):
    from models import EditorialChartEntry

    return (
        session.execute(
            select(EditorialChartEntry).order_by(
                EditorialChartEntry.kind,
                EditorialChartEntry.chart_external_id,
                EditorialChartEntry.position,
            )
        )
        .scalars()
        .all()
    )


class TestIngestCore:
    def test_full_run_writes_top100_and_dj_charts(self, ch_task, env, sync_session):
        stats = _run(ch_task, sync_session)

        rows = _rows(sync_session)
        dj = [r for r in rows if r.kind == "dj_chart"]
        top = [r for r in rows if r.kind == "top100"]
        assert [(r.external_track_id, r.position) for r in top] == [
            ("101", 1), ("102", 2)
        ]
        assert all(
            r.chart_external_id == "5"
            and r.chart_date == TODAY
            and r.genre_name == "Techno"
            and r.track_count == 2
            and r.source == "beatport"
            and r.catalog_id is not None
            for r in top
        )
        assert top[0].isrc == "GBAAA2600101"
        assert {(r.chart_external_id, r.external_track_id) for r in dj} == {
            ("900", "201"), ("900", "101"), ("901", "202")
        }
        assert all(
            r.chart_date == YESTERDAY and r.chart_title.startswith("Chart ")
            for r in dj
        )
        # Same Beatport title in the Top 100 and a chart → same catalog row.
        by_track = {(r.kind, r.external_track_id): r.catalog_id for r in rows}
        assert by_track[("top100", "101")] == by_track[("dj_chart", "101")]
        assert stats["genres"] == 1
        assert stats["top100_rows"] == 2
        assert stats["charts"] == 2
        assert stats["chart_rows"] == 3
        assert stats["catalog_created"] == 4  # 101, 102, 201, 202
        assert stats["stamped"] == env.stamp.call_count == 5
        assert stats["errors"] == 0
        assert not stats["beatport_stop"] and not stats["deadline_hit"]

    def test_charts_listing_is_filtered_by_genre_and_window(
        self, ch_task, env, sync_session
    ):
        _run(ch_task, sync_session)

        listing = [p for path, p in env.pools[0].calls if path == "/catalog/charts/"]
        start = YESTERDAY - timedelta(days=ch_task.DEFAULT_CHARTS_MAX_AGE_DAYS - 1)
        assert listing[0]["genre_id"] == 5
        assert listing[0]["publish_date"] == f"{start}:{YESTERDAY}"

    def test_rerun_is_idempotent_and_skips_known_charts(
        self, ch_task, env, sync_session
    ):
        _run(ch_task, sync_session)
        before = [(r.kind, r.chart_external_id, r.external_track_id) for r in _rows(sync_session)]

        stats = _run(ch_task, sync_session)

        after = [(r.kind, r.chart_external_id, r.external_track_id) for r in _rows(sync_session)]
        assert after == before
        assert stats["top100_rows"] == 0
        assert stats["charts_known"] == 2 and stats["charts"] == 0
        assert stats["catalog_created"] == 0
        paths = [path for path, _ in env.pools[1].calls]
        assert "/catalog/charts/900/tracks/" not in paths

    def test_max_charts_per_run_keeps_the_newest(
        self, ch_task, env, sync_session, monkeypatch
    ):
        monkeypatch.setenv("BEATPORT_CHARTS_MAX_PER_RUN", "1")
        older = YESTERDAY - timedelta(days=1)
        env.routes["/catalog/charts/"] = _page(
            [_chart(900, older), _chart(901, YESTERDAY)]
        )

        stats = _run(ch_task, sync_session)

        assert stats["charts_listed"] == 2 and stats["charts"] == 1
        assert {r.chart_external_id for r in _rows(sync_session) if r.kind == "dj_chart"} == {"901"}

    def test_chart_with_several_genres_is_read_once(self, ch_task, env, sync_session):
        env.genres = [(5, "Techno"), (6, "House")]
        env.routes["/catalog/genres/6/top/100/"] = _page([])

        stats = _run(ch_task, sync_session)

        paths = [path for path, _ in env.pools[0].calls]
        assert paths.count("/catalog/charts/900/tracks/") == 1
        assert stats["charts"] == 2
        genre_of_900 = {
            r.genre_name for r in _rows(sync_session) if r.chart_external_id == "900"
        }
        assert genre_of_900 == {"Techno"}

    def test_top100_404_skips_the_genre_only(self, ch_task, env, sync_session):
        from workers.async_http import BeatportHTTPError

        env.routes["/catalog/genres/5/top/100/"] = BeatportHTTPError(
            404, "/catalog/genres/5/top/100/"
        )

        stats = _run(ch_task, sync_session)

        assert stats["top100_not_found"] == 1 and stats["errors"] == 0
        assert stats["top100_rows"] == 0 and stats["chart_rows"] == 3

    def test_other_http_error_on_a_chart_counts_an_error(
        self, ch_task, env, sync_session
    ):
        from workers.async_http import BeatportHTTPError

        env.routes["/catalog/charts/900/tracks/"] = BeatportHTTPError(500, "x")

        stats = _run(ch_task, sync_session)

        assert stats["errors"] == 1
        assert stats["chart_rows"] == 1  # chart 901 still written

    def test_beatport_stop_ends_the_run_cleanly(self, ch_task, env, sync_session):
        from workers.async_http import BeatportDailyCapReached

        env.routes["/catalog/charts/"] = BeatportDailyCapReached(
            200, "/catalog/charts/"
        )

        stats = _run(ch_task, sync_session)

        assert stats["beatport_stop"] is True
        assert stats["errors"] == 0
        # The Top 100 committed before the stop is kept.
        assert stats["top100_rows"] == 2
        assert {r.kind for r in _rows(sync_session)} == {"top100"}

    def test_beatport_stop_on_genre_list(self, ch_task, env, sync_session, monkeypatch):
        from workers import beatport_curation as bc
        from workers.async_http import BeatportAuthUnavailable

        def boom(session, redis_client=None):
            raise BeatportAuthUnavailable(401, "/auth")

        monkeypatch.setattr(bc, "relevant_beatport_genres", boom)

        stats = _run(ch_task, sync_session)

        assert stats["beatport_stop"] is True and env.pools == []

    def test_no_relevant_genre_makes_no_call(self, ch_task, env, sync_session):
        env.genres = []

        stats = _run(ch_task, sync_session)

        assert env.pools == [] and stats["genres"] == 0 and _rows(sync_session) == []

    def test_deadline_stops_before_any_genre(
        self, ch_task, env, sync_session, monkeypatch
    ):
        monkeypatch.setattr(
            ch_task, "time", SimpleNamespace(monotonic=lambda: 1000.0)
        )

        stats = _run(ch_task, sync_session, deadline=10.0)

        assert stats["deadline_hit"] is True
        assert env.pools[0].calls == [] and _rows(sync_session) == []

    def test_deadline_between_charts_keeps_committed_work(
        self, ch_task, env, sync_session, monkeypatch
    ):
        # Clock jumps past the deadline once the first chart's tracks are read.
        clock = {"t": 0.0}

        def tracks_900(path, params):
            clock["t"] = 1000.0
            return _page([_track(201)])

        env.routes["/catalog/charts/900/tracks/"] = tracks_900
        env.routes["/catalog/charts/"] = _page(
            [_chart(900, YESTERDAY), _chart(901, YESTERDAY - timedelta(days=1))]
        )
        monkeypatch.setattr(
            ch_task, "time", SimpleNamespace(monotonic=lambda: clock["t"])
        )

        stats = _run(ch_task, sync_session, deadline=10.0)

        assert stats["deadline_hit"] is True
        assert stats["charts"] == 1
        assert {r.chart_external_id for r in _rows(sync_session) if r.kind == "dj_chart"} == {"900"}

    def test_stamp_failure_never_costs_the_chart(self, ch_task, env, sync_session):
        env.stamp.side_effect = RuntimeError("boom")

        stats = _run(ch_task, sync_session)

        assert stats["stamped"] == 0 and stats["errors"] == 0
        assert stats["top100_rows"] == 2 and stats["chart_rows"] == 3


# ── Retention ────────────────────────────────────────────────────────────────


def _entry(**kw):
    from models import EditorialChartEntry

    base = {
        "source": "beatport",
        "kind": "top100",
        "chart_external_id": "5",
        "chart_date": TODAY,
        "external_track_id": "1",
    }
    base.update(kw)
    return EditorialChartEntry(**base)


class TestRetention:
    def test_purges_rows_older_than_retention(self, ch_task, sync_session, monkeypatch):
        monkeypatch.setenv("EDITORIAL_CHARTS_RETENTION_DAYS", "120")
        sync_session.add_all(
            [
                _entry(external_track_id="old", chart_date=TODAY - timedelta(days=121)),
                _entry(external_track_id="edge", chart_date=TODAY - timedelta(days=120)),
                _entry(external_track_id="new", chart_date=TODAY),
            ]
        )
        sync_session.commit()
        stats = {"purged": 0}

        ch_task._purge_old_rows(sync_session, stats, today=TODAY)

        assert stats["purged"] == 1
        assert {r.external_track_id for r in _rows(sync_session)} == {"edge", "new"}


# ── Catalog merge repoints editorial_chart_entries ───────────────────────────


class TestCatalogMergeRepoint:
    def test_chart_rows_follow_the_canonical(self, sync_session):
        from models import CatalogEntry
        from workers.catalog_merge import merge_catalog_entries

        canon = CatalogEntry(title="A", artist="X", normalized_key="charts-nk-1")
        loser = CatalogEntry(title="A", artist="X", normalized_key="charts-nk-2")
        sync_session.add_all([canon, loser])
        sync_session.commit()
        sync_session.add(_entry(catalog_id=loser.id))
        sync_session.commit()

        merge_catalog_entries(sync_session, canon.id, loser.id)
        sync_session.commit()

        assert _rows(sync_session)[0].catalog_id == canon.id
