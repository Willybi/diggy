"""Tests for the C14.c L5a nightly linking task ``match_community_tracklists``.

Same conventions as test_tasks_yt_tracklists.py:

  * the task WRAPPER lock — celery/redis sys.modules mock harness;
  * the async CORE ``_match_lines`` — end-to-end over an OWN SQLite file
    (aiosqlite for the task, pysqlite for the L3 non-regression check) with the
    L2 matcher ``match_line`` and the HTTP pool FAKED, and the write module
    ``workers.yt_tracklist_link`` + ``_crawl_track`` + ``enrich_from_beatport``
    + ``materialize_parent`` REAL.

Parallel-safe: each test builds its own database file under ``tmp_path``.
"""
import asyncio
import datetime
import os
import sys
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

for _mod in [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions", "requests", "curl_cffi",
]:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()


class _FakeSoftTimeLimitExceeded(Exception):
    pass


_celery_exceptions = sys.modules.setdefault("celery.exceptions", MagicMock())
_celery_exceptions.SoftTimeLimitExceeded = _FakeSoftTimeLimitExceeded


def _task_decorator(*args, **kwargs):
    def decorator(fn):
        fn.name = kwargs.get("name", fn.__name__)
        fn.autoretry_for = kwargs.get("autoretry_for", ())
        fn.bind = kwargs.get("bind", False)
        fn.soft_time_limit = kwargs.get("soft_time_limit")
        fn.time_limit = kwargs.get("time_limit")
        fn.delay = MagicMock()
        fn.s = MagicMock()
        return fn
    if args and callable(args[0]):
        return _task_decorator()(args[0])
    return decorator


_celery_mock = MagicMock()
_celery_mock.task.side_effect = _task_decorator
_celery_app_mod = MagicMock(celery_app=_celery_mock, REDIS_URL="redis://test")
sys.modules["workers.celery_app"] = _celery_app_mod

from workers import yt_tracklist_match as ytm  # noqa: E402
from workers.async_http import (  # noqa: E402
    BeatportDailyCapReached,
    DeezerHTTPError,
)

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 9, 4, 40, tzinfo=UTC)
D = datetime.date


@pytest.fixture
def task_mod(monkeypatch):
    """Import the real task module with celery mocked (fresh workers.tasks init)."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.tasks.yt_tracklists as task_mod

    return task_mod


@pytest.fixture(autouse=True)
def _sqlite_bulk(monkeypatch):
    """``bulk_get_or_create_catalog`` inserts with a PG-only ON CONFLICT."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from workers import db as workers_db

    monkeypatch.setattr(workers_db, "pg_insert", sqlite_insert)


# ── Task wrapper: single-instance Redis lock ──────────────────────────────────


@pytest.fixture
def lock_redis(monkeypatch):
    client = MagicMock()
    client.set.return_value = True
    client.get.return_value = "task-link"
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def lock_self():
    task_self = MagicMock()
    task_self.request.id = "task-link"
    return task_self


class TestLock:
    def test_skips_when_lock_held(self, task_mod, lock_redis, lock_self, monkeypatch):
        run = MagicMock()
        monkeypatch.setattr(task_mod, "_run_match_community_tracklists", run)
        lock_redis.set.return_value = False
        lock_redis.get.return_value = "task-other"

        result = task_mod.match_community_tracklists(lock_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()
        lock_redis.delete.assert_not_called()

    def test_acquires_runs_and_releases(
        self, task_mod, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock(return_value={"lines": 3})
        monkeypatch.setattr(task_mod, "_run_match_community_tracklists", run)

        assert task_mod.match_community_tracklists(lock_self) == {"lines": 3}
        _, kwargs = lock_redis.set.call_args
        assert kwargs.get("nx") is True
        assert kwargs.get("ex") == task_mod.YT_LINK_LOCK_TTL
        lock_redis.delete.assert_called_once_with("lock:match_community_tracklists")

    def test_limits_and_no_autoretry(self, task_mod):
        assert task_mod.YT_LINK_LOCK_TTL > task_mod.YT_LINK_TIME_LIMIT
        t = task_mod.match_community_tracklists
        assert t.soft_time_limit == task_mod.YT_LINK_SOFT_TIME_LIMIT
        assert t.time_limit == task_mod.YT_LINK_TIME_LIMIT
        assert t.autoretry_for == ()
        assert 0 < task_mod.YT_LINK_DEADLINE_MARGIN < task_mod.YT_LINK_SOFT_TIME_LIMIT

    def test_routed_to_enrich_and_scheduled(self):
        path = os.path.join(_SERVER_PATH, "workers", "celery_app.py")
        with open(path, encoding="utf-8") as f:
            source = f.read()
        assert (
            '"workers.tasks.match_community_tracklists": {"queue": "enrich"}'
            in source
        )
        assert '"task": "workers.tasks.match_community_tracklists"' in source


class TestEnv:
    def test_defaults(self, task_mod, monkeypatch):
        for name in (
            "YT_TRACKLIST_LINK_MAX_LINES_PER_RUN",
            "YT_TRACKLIST_RELINK_DAYS",
            "YT_TRACKLIST_LINK_BEATPORT",
        ):
            monkeypatch.delenv(name, raising=False)
        assert task_mod._link_max_lines() == 500
        assert task_mod._relink_days() == 365
        assert task_mod._link_use_beatport() is True

    def test_beatport_switch_off(self, task_mod, monkeypatch):
        monkeypatch.setenv("YT_TRACKLIST_LINK_BEATPORT", "0")
        assert task_mod._link_use_beatport() is False


# ── Fakes ─────────────────────────────────────────────────────────────────────


class FakePool:
    """Stand-in for HttpPool: serves /track/{id} (Beatport is never re-read)."""

    def __init__(self, deezer=None, beatport=None):
        self.deezer = deezer or {}
        self.beatport = beatport or {}
        self.beatport_stop = None
        self.calls = []

    async def deezer_get(self, path, params=None):
        self.calls.append(("deezer", path))
        value = self.deezer[path.rsplit("/", 1)[-1]]
        if isinstance(value, Exception):
            raise value
        return value

    async def beatport_api_get(self, path, params=None):
        self.calls.append(("beatport", path))
        value = self.beatport[path.strip("/").rsplit("/", 1)[-1]]
        if isinstance(value, Exception):
            raise value
        return value


def _install_matcher(monkeypatch, script, calls=None):
    """Replace ``match_line``: ``script[left]`` = a LineMatch, an exception, or a
    callable ``(use_beatport) -> LineMatch``."""
    calls = calls if calls is not None else []

    async def _fake(pool, line, *, use_beatport=False, rcache=None):
        calls.append((line.left, use_beatport))
        value = script.get(line.left, ytm.NOT_FOUND)
        if callable(value) and not isinstance(value, ytm.LineMatch):
            value = value(use_beatport)
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(ytm, "match_line", _fake)
    return calls


def _deezer_match(track_id, rejected=0):
    return ytm.LineMatch(status=ytm.STATUS_DEEZER, deezer_track_id=str(track_id),
                         orientation="forward", rejected_deezer=rejected)


def _deezer_hit(track_id, title, artist, isrc):
    return {
        "id": track_id,
        "title": title,
        "artist": {"id": track_id + 5000, "name": artist},
        "isrc": isrc,
        "duration": 300,
    }


def _bp_raw(track_id, name, mix, artists, isrc=None):
    return {
        "id": track_id,
        "name": name,
        "mix_name": mix,
        "artists": [{"id": i, "name": a} for i, a in enumerate(artists, 1)],
        "bpm": 125,
        "isrc": isrc,
        "release": {},
        "length_ms": 400000,
    }


# ── DB harness ────────────────────────────────────────────────────────────────


def _engines(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.ext.asyncio import create_async_engine

    db_file = tmp_path / "link.db"
    sync_engine = create_engine(f"sqlite:///{db_file}")
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    return sync_engine, async_engine


def _run(tmp_path, seed_fn, pool, *, max_lines=500, relink_days=365,
         use_beatport=True, deadline=float("inf"), stop=lambda: False, now=NOW):
    import workers.tasks.yt_tracklists as task_mod
    from database import Base
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session, sessionmaker

    sync_engine, async_engine = _engines(tmp_path)
    Base.metadata.create_all(sync_engine)
    with Session(sync_engine) as s:
        seed_fn(s)
        s.commit()

    stats = task_mod._new_link_stats()

    async def _go():
        factory = sessionmaker(async_engine, class_=AsyncSession,
                               expire_on_commit=False)
        try:
            await task_mod._match_lines(
                factory, pool, stats=stats, deadline=deadline,
                stop_requested=stop, max_lines=max_lines,
                relink_days=relink_days, use_beatport=use_beatport, now=now,
            )
        finally:
            await async_engine.dispose()

    asyncio.run(_go())
    return stats, sync_engine


def _add_set(session, *, source="youtube", tracklist_source="community",
             played_date=D(2026, 6, 1), parent_set_id=None, is_virtual=False,
             title="Set"):
    from models import DJSet

    dj = DJSet(source=source, external_id=None, title=title,
               played_date=played_date, tracklist_source=tracklist_source,
               parent_set_id=parent_set_id, is_virtual=is_virtual)
    session.add(dj)
    session.flush()
    return dj.id


def _add_line(session, set_id, position, artist, title, *, is_id=False,
              attempted=None, catalog_id=None):
    from models import SetTrack

    st = SetTrack(set_id=set_id, position=position, raw_artist=artist,
                  raw_title=title, is_id=is_id, match_attempted_at=attempted,
                  catalog_id=catalog_id)
    session.add(st)
    session.flush()
    return st.id


def _lines(sync_engine):
    from models import SetTrack
    from sqlalchemy.orm import Session

    with Session(sync_engine) as s:
        return {
            st.raw_artist or st.raw_title: (st.catalog_id, st.match_attempted_at)
            for st in s.query(SetTrack).order_by(SetTrack.id)
        }


def _naive(dt):
    return dt.replace(tzinfo=None)


# ── Eligibility ───────────────────────────────────────────────────────────────


class TestEligibility:
    def test_only_community_clean_unlinked_due_lines(self, task_mod, tmp_path,
                                                     monkeypatch):
        calls = _install_matcher(monkeypatch, {})

        def seed(s):
            from models import CatalogEntry

            entry = CatalogEntry(title="X", artist="Y", normalized_key="y|x")
            s.add(entry)
            s.flush()
            comm = _add_set(s)
            other = _add_set(s, source="trackid", tracklist_source=None)
            _add_line(s, comm, 1, "Fresh", "T")
            _add_line(s, comm, 2, "ID", "ID", is_id=True)
            _add_line(s, comm, 3, None, "Intro")
            _add_line(s, comm, 4, "Linked", "T", catalog_id=entry.id)
            _add_line(s, comm, 5, "Recent", "T",
                      attempted=NOW - datetime.timedelta(days=30))
            _add_line(s, comm, 6, "Old", "T",
                      attempted=NOW - datetime.timedelta(days=400))
            _add_line(s, other, 1, "TrackIdLine", "T")

        stats, _ = _run(tmp_path, seed, FakePool())
        assert sorted(left for left, _bp in calls) == ["Fresh", "Old"]
        assert stats["eligible"] == 2
        assert stats["lines"] == 2

    def test_cap_and_fresh_lines_first(self, task_mod, tmp_path, monkeypatch):
        calls = _install_matcher(monkeypatch, {})

        def seed(s):
            old_set = _add_set(s, played_date=D(2025, 1, 1))
            new_set = _add_set(s, played_date=D(2026, 11, 1))
            _add_line(s, old_set, 1, "Relink", "T",
                      attempted=NOW - datetime.timedelta(days=400))
            _add_line(s, old_set, 2, "OldSet", "T")
            _add_line(s, new_set, 1, "NewSet1", "T")
            _add_line(s, new_set, 2, "NewSet2", "T")

        stats, _ = _run(tmp_path, seed, FakePool(), max_lines=3)
        assert [left for left, _bp in calls] == ["NewSet1", "NewSet2", "OldSet"]
        assert stats["eligible"] == 3


# ── Outcomes ──────────────────────────────────────────────────────────────────


class TestOutcomes:
    def test_none_and_skipped_are_stamped(self, task_mod, tmp_path, monkeypatch):
        _install_matcher(monkeypatch, {
            "Nope": ytm.LineMatch(status=ytm.STATUS_NONE, rejected_deezer=1,
                                  rejected_beatport=1),
            "Skip": ytm.SKIPPED,
        })

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Nope", "T")
            _add_line(s, sid, 2, "Skip", "T")

        stats, engine = _run(tmp_path, seed, FakePool())
        lines = _lines(engine)
        assert lines["Nope"] == (None, _naive(NOW))
        assert lines["Skip"] == (None, _naive(NOW))
        assert stats["none"] == 1 and stats["skipped"] == 1
        assert stats["version_rejected"] == 2
        assert stats["errors"] == 0

    def test_deezer_link_creates_entry_and_refreshes_completion(
        self, task_mod, tmp_path, monkeypatch
    ):
        from models import CatalogEntry, DJSet
        from sqlalchemy.orm import Session
        from workers.tasks.sets import FLUX_PRIORITY

        _install_matcher(monkeypatch, {"Bicep": _deezer_match(111)})
        pool = FakePool(deezer={"111": _deezer_hit(111, "Glue", "Bicep", "GB0000000001")})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Bicep", "Glue")
            _add_line(s, sid, 2, "Nobody", "Nothing")

        stats, engine = _run(tmp_path, seed, pool)
        assert stats["linked_deezer"] == 1
        assert stats["created_entries"] == 1
        assert stats["none"] == 1
        assert stats["sets_touched"] == 1
        with Session(engine) as s:
            entry = s.query(CatalogEntry).one()
            assert entry.deezer_id == "111"
            assert entry.enrich_priority == FLUX_PRIORITY
            assert s.query(DJSet).one().completion_pct == pytest.approx(0.5)
        assert _lines(engine)["Bicep"][0] == entry.id

    def test_beatport_link(self, task_mod, tmp_path, monkeypatch):
        from models import CatalogEntry
        from sqlalchemy.orm import Session

        from beatport.client import _normalize_api_track

        payload = _normalize_api_track(
            _bp_raw(999, "Aria", "Omiki Remix", ["Artbat", "Omiki"])
        )
        _install_matcher(monkeypatch, {
            "Artbat": ytm.LineMatch(status=ytm.STATUS_BEATPORT, beatport_id="999",
                                    beatport_track=payload),
        })
        pool = FakePool()  # no Beatport entry: a re-read would KeyError

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Artbat", "Aria (Omiki Remix)")

        stats, engine = _run(tmp_path, seed, pool)
        assert stats["linked_beatport"] == 1
        with Session(engine) as s:
            entry = s.query(CatalogEntry).one()
            assert entry.title == "Aria (Omiki Remix)"
            assert entry.beatport_id == "999"
        assert _lines(engine)["Artbat"][0] == entry.id
        assert not [c for c in pool.calls if c[0] == "beatport"]

    def test_beatport_match_without_payload_is_an_error(self, task_mod, tmp_path,
                                                         monkeypatch):
        _install_matcher(monkeypatch, {
            "Artbat": ytm.LineMatch(status=ytm.STATUS_BEATPORT, beatport_id="999"),
        })
        pool = FakePool()

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Artbat", "Aria (Omiki Remix)")

        stats, engine = _run(tmp_path, seed, pool)
        assert stats["errors"] == 1
        assert stats["linked_beatport"] == 0
        assert _lines(engine)["Artbat"] == (None, None)  # untouched, retried later
        assert pool.calls == []

    def test_deezer_outage_stamps_nothing(self, task_mod, tmp_path, monkeypatch):
        _install_matcher(monkeypatch, {
            "Down": DeezerHTTPError(503, "/search"),
            "FetchDown": _deezer_match(222),
        })
        pool = FakePool(deezer={"222": DeezerHTTPError(500, "/track/222")})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Down", "T")
            _add_line(s, sid, 2, "FetchDown", "T")

        stats, engine = _run(tmp_path, seed, pool)
        lines = _lines(engine)
        assert lines["Down"] == (None, None)
        assert lines["FetchDown"] == (None, None)
        assert stats["errors"] == 2
        assert stats["linked_deezer"] == 0

    def test_beatport_stop_keeps_deezer_going(self, task_mod, tmp_path,
                                              monkeypatch):
        stop = BeatportDailyCapReached(429, "/catalog/search/")

        calls = _install_matcher(monkeypatch, {
            # Deezer finds nothing, Beatport is asked and stops the run.
            "First": lambda use_bp: stop if use_bp else ytm.NOT_FOUND,
            "DeezerHit": _deezer_match(333),
            "Later": ytm.NOT_FOUND,
        })
        pool = FakePool(deezer={"333": _deezer_hit(333, "Song", "DeezerHit", None)})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "First", "T")
            _add_line(s, sid, 2, "DeezerHit", "Song")
            _add_line(s, sid, 3, "Later", "T")

        stats, engine = _run(tmp_path, seed, pool)
        assert calls == [("First", True), ("DeezerHit", False), ("Later", False)]
        lines = _lines(engine)
        assert lines["First"] == (None, None)  # deferred, untouched
        assert lines["Later"] == (None, None)  # Beatport never asked: untouched
        assert lines["DeezerHit"][0] is not None
        assert stats["linked_deezer"] == 1
        assert stats["deferred_beatport"] == 2
        assert stats["beatport_stop_reason"] == "daily_cap"
        assert stats["errors"] == 0

    def test_beatport_off_by_env_stamps_deezer_miss(self, task_mod, tmp_path,
                                                    monkeypatch):
        calls = _install_matcher(monkeypatch, {"Miss": ytm.NOT_FOUND})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Miss", "T")

        stats, engine = _run(tmp_path, seed, FakePool(), use_beatport=False)
        assert calls == [("Miss", False)]
        assert _lines(engine)["Miss"] == (None, _naive(NOW))
        assert stats["none"] == 1

    def test_isrc_blocked_is_stamped_not_linked(self, task_mod, tmp_path,
                                                monkeypatch):
        from models import CatalogEntry
        from sqlalchemy.orm import Session

        monkeypatch.setenv("CATALOG_ISRC_BLOCKED_PREFIXES", "GXLE")
        _install_matcher(monkeypatch, {"Farm": _deezer_match(444)})
        pool = FakePool(deezer={"444": _deezer_hit(444, "Relax", "Farm", "GXLE00000001")})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Farm", "Relax")

        stats, engine = _run(tmp_path, seed, pool)
        assert _lines(engine)["Farm"] == (None, _naive(NOW))
        assert stats["isrc_blocked"] == 1
        with Session(engine) as s:
            assert s.query(CatalogEntry).count() == 0


    def test_key_conflict_is_stamped_not_linked(self, task_mod, tmp_path,
                                                monkeypatch):
        from models import CatalogEntry
        from sqlalchemy.orm import Session
        from utils import make_normalized_key

        _install_matcher(monkeypatch, {"Farm": _deezer_match(444)})
        pool = FakePool(deezer={"444": _deezer_hit(444, "Relax", "Farm", "GBNEW0000001")})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Farm", "Relax")
            s.add(CatalogEntry(title="Relax", artist="Someone Else",
                               normalized_key=make_normalized_key("Relax", "Farm"),
                               isrc="USOTHER00001"))

        stats, engine = _run(tmp_path, seed, pool)
        assert _lines(engine)["Farm"] == (None, _naive(NOW))
        assert stats["key_conflicts"] == 1
        with Session(engine) as s:
            assert s.query(CatalogEntry).count() == 1


# ── Run guards ────────────────────────────────────────────────────────────────


class TestGuards:
    def test_deadline_stops_before_first_batch(self, task_mod, tmp_path,
                                               monkeypatch):
        calls = _install_matcher(monkeypatch, {})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "A", "T")

        stats, engine = _run(tmp_path, seed, FakePool(), deadline=0)
        assert calls == []
        assert stats["deadline_hit"] is True
        assert _lines(engine)["A"] == (None, None)

    def test_deadline_between_batches(self, task_mod, tmp_path, monkeypatch):
        calls = _install_matcher(monkeypatch, {})
        clock = iter([0.0, 10.0])
        # Fake the MODULE's ``time`` attribute (never the global time.monotonic,
        # which the asyncio loop consumes too).
        fake_time = MagicMock()
        fake_time.monotonic.side_effect = lambda: next(clock)
        monkeypatch.setattr(task_mod, "time", fake_time)

        def seed(s):
            sid = _add_set(s)
            for i in range(task_mod.YT_LINK_BATCH + 3):
                _add_line(s, sid, i + 1, f"A{i:03d}", "T")

        stats, _ = _run(tmp_path, seed, FakePool(), deadline=5.0)
        assert len(calls) == task_mod.YT_LINK_BATCH
        assert stats["deadline_hit"] is True
        assert stats["none"] == task_mod.YT_LINK_BATCH

    def test_shutdown_flag_stops_cleanly(self, task_mod, tmp_path, monkeypatch):
        calls = _install_matcher(monkeypatch, {})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "A", "T")

        stats, engine = _run(tmp_path, seed, FakePool(), stop=lambda: True)
        assert calls == []
        assert stats["shutdown_hit"] is True
        assert _lines(engine)["A"] == (None, None)


# ── Virtual parent + L3 non-regression ───────────────────────────────────────


class TestParentAndResolve:
    def test_virtual_parent_is_rematerialized(self, task_mod, tmp_path,
                                              monkeypatch):
        from models import SetTrack
        from sqlalchemy.orm import Session

        _install_matcher(monkeypatch, {"Bicep": _deezer_match(555)})
        pool = FakePool(deezer={"555": _deezer_hit(555, "Glue", "Bicep", None)})
        ids = {}

        def seed(s):
            parent = _add_set(s, is_virtual=True, tracklist_source=None,
                              title="Parent")
            child = _add_set(s, parent_set_id=parent)
            _add_line(s, child, 1, "Bicep", "Glue")
            ids.update(parent=parent, child=child)

        stats, engine = _run(tmp_path, seed, pool)
        assert stats["linked_deezer"] == 1
        with Session(engine) as s:
            child_line = s.query(SetTrack).filter_by(set_id=ids["child"]).one()
            parent_lines = s.query(SetTrack).filter_by(set_id=ids["parent"]).all()
            assert child_line.catalog_id is not None
            assert [t.catalog_id for t in parent_lines] == [child_line.catalog_id]

    def test_resolve_set_tracks_still_ignores_community_lines(
        self, task_mod, tmp_path, monkeypatch
    ):
        from models import CatalogEntry
        from sqlalchemy.orm import Session
        from workers.tasks import sets as sets_mod

        _install_matcher(monkeypatch, {"Nope": ytm.NOT_FOUND})

        def seed(s):
            sid = _add_set(s)
            _add_line(s, sid, 1, "Nope", "Track")

        _stats, engine = _run(tmp_path, seed, FakePool())
        assert sets_mod._resolve_once(engine) == 0
        assert _lines(engine)["Nope"] == (None, _naive(NOW))
        with Session(engine) as s:
            assert s.query(CatalogEntry).count() == 0
