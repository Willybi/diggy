"""Tests for the C15.0 playlist-discovery task (workers/tasks/playlists, lot L4).

Two session types, same conventions as test_tasks_channels.py:

  * the single-instance Redis lock in the task WRAPPER (SET NX EX + conditional
    release) — celery/redis mocked via sys.modules, the run body stubbed;
  * the CORE ``_discover`` — driven against the shared sync SQLite
    ``sync_session`` fixture, with the L3 network layer (``playlist_discovery``
    enumerate/evaluate + ``source_clients._get_tidal_session``) and the genre
    loaders of L2 STUBBED, so we exercise the decisions → DB writes for real.

The AV9 deadline clock is faked by replacing the task module's ``time`` attribute
(never the global one). Parallel-safe: every test has its own in-memory DB and
only monkeypatches (auto-restored).
"""
import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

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

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def pl_task(monkeypatch):
    """Import the real task module with celery mocked (fresh workers.tasks)."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    # The task imports ``models`` lazily: register every table on Base.metadata
    # BEFORE ``sync_engine`` runs create_all (requested after this fixture), else
    # the first core test of a run sees "no such table".
    import models  # noqa: F401
    import workers.tasks.playlists as pl_task

    return pl_task


# ── Wrapper: single-instance Redis lock ──────────────────────────────────────


@pytest.fixture
def lock_redis(monkeypatch):
    client = MagicMock()
    client.set.return_value = True
    client.get.return_value = "task-pl"
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def lock_self():
    task_self = MagicMock()
    task_self.request.id = "task-pl"
    return task_self


class TestDiscoverPlaylistsLock:
    def test_skips_when_lock_held(self, pl_task, lock_redis, lock_self, monkeypatch):
        run = MagicMock()
        monkeypatch.setattr(pl_task, "_run_discover_playlists", run)
        lock_redis.set.return_value = False
        lock_redis.get.return_value = "task-other"

        result = pl_task.discover_playlists(lock_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()

    def test_acquires_runs_and_releases(
        self, pl_task, lock_redis, lock_self, monkeypatch
    ):
        monkeypatch.setattr(
            pl_task, "_run_discover_playlists", MagicMock(return_value={"ok": 1})
        )
        assert pl_task.discover_playlists(lock_self) == {"ok": 1}
        args, kwargs = lock_redis.set.call_args
        assert args[0] == "lock:discover_playlists"
        assert kwargs["nx"] is True
        assert kwargs["ex"] == pl_task.PLAYLIST_DISCOVERY_LOCK_TTL
        lock_redis.delete.assert_called_once_with("lock:discover_playlists")

    def test_limits_and_no_autoretry(self, pl_task):
        assert (
            pl_task.PLAYLIST_DISCOVERY_LOCK_TTL
            > pl_task.PLAYLIST_DISCOVERY_TIME_LIMIT
            > pl_task.PLAYLIST_DISCOVERY_SOFT_TIME_LIMIT
            > pl_task.PLAYLIST_DISCOVERY_DEADLINE_MARGIN
            > 0
        )
        assert pl_task.discover_playlists.autoretry_for == ()


# ── Core: _discover over a sync SQLite session ───────────────────────────────

PROFILE = {"techno"}


def _sample(source, external_id, kind, title="PL"):
    """kind: 'auto' (fresh + relevant), 'candidate' (fresh, relevance known but
    under the auto floor: 5 techno out of 12 genre-bearing tracks ≈ 0.42),
    'low' (no recent adds → ignore / low evaluation)."""
    from workers.playlist_scoring import PlaylistSample, SampleTrack

    tracks = []
    if kind in ("auto", "candidate"):
        for i in range(12):
            added = NOW - timedelta(days=2)
            tracks.append(
                SampleTrack(
                    isrc=(
                        f"{external_id}ISRC{i:02d}"
                        if kind == "auto"
                        else f"{external_id}CAND{i:02d}"
                    ),
                    added_at=added,
                    release_date=added.date() - timedelta(days=5),
                )
            )
    return PlaylistSample(
        source=source,
        external_id=str(external_id),
        title=title,
        owner="Editor",
        track_count=len(tracks),
        fans=1000,
        tracks=tracks,
    )


class _Net:
    """Stubbed L3 layer: playlists keyed by (source, id) → kind or exception."""

    def __init__(self, deezer=None, tidal=None, tidal_session_error=False):
        self.deezer = dict(deezer or {})
        self.tidal = dict(tidal or {})
        self.tidal_session_error = tidal_session_error
        self.evaluated = []

    def _resolve(self, source, external_id, table):
        self.evaluated.append((source, external_id))
        value = table[external_id]
        if isinstance(value, BaseException):
            raise value
        return _sample(source, external_id, value)

    def install(self, monkeypatch):
        from workers import playlist_discovery as pd
        from workers import playlist_scoring as ps
        from workers import source_clients as sc

        monkeypatch.setattr(pd, "enumerate_deezer_candidates", lambda: list(self.deezer))
        monkeypatch.setattr(
            pd,
            "evaluate_deezer_playlist",
            lambda eid, cache: self._resolve("deezer", eid, self.deezer),
        )
        monkeypatch.setattr(pd, "enumerate_tidal_candidates", lambda s: list(self.tidal))
        monkeypatch.setattr(
            pd,
            "evaluate_tidal_playlist",
            lambda s, eid: self._resolve("tidal", eid, self.tidal),
        )

        def _session():
            if self.tidal_session_error:
                raise RuntimeError("TIDAL: no valid session")
            return object()

        monkeypatch.setattr(sc, "_get_tidal_session", _session)
        monkeypatch.setattr(ps, "load_genre_profile", lambda session, now=None: PROFILE)
        # Every "auto" ISRC is a techno track of the catalog; a "candidate"
        # playlist has 5 techno + 7 jazz tracks (known relevance under the
        # auto floor); others unknown.
        def _genres(isrc):
            if "ISRC" in isrc:
                return ["techno"]
            return ["techno"] if int(isrc[-2:]) < 5 else ["jazz"]

        monkeypatch.setattr(
            ps,
            "load_catalog_genres_by_isrc",
            lambda session, isrcs: {
                i.upper(): _genres(i) for i in isrcs if "ISRC" in i or "CAND" in i
            },
        )


def _run(pl_task, session, monkeypatch, net, *, auto_follow=False, max_auto=10,
         clock=None, deadline=float("inf"), redis_client=None):
    net.install(monkeypatch)
    if clock is not None:
        monkeypatch.setattr(pl_task, "time", clock)
    stats = pl_task._new_stats(auto_follow)
    pl_task._discover(
        session, stats, deadline=deadline, auto_follow=auto_follow,
        max_auto=max_auto, now=NOW, redis_client=redis_client,
    )
    return stats


class _Clock:
    """Fake ``time`` module: ``monotonic()`` returns 0.0 for the first ``ok``
    calls, then 100.0 (past any test deadline of 50.0)."""

    def __init__(self, ok):
        self.ok = ok
        self.calls = 0

    def monotonic(self):
        self.calls += 1
        return 0.0 if self.calls <= self.ok else 100.0


class _FakeRedis:
    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.ex = None

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = str(value)
        self.ex = ex
        return True


class _BrokenRedis:
    def get(self, key):
        raise ConnectionError("redis down")

    def set(self, key, value, ex=None):
        raise ConnectionError("redis down")


def _deezer_order(net):
    return [eid for src, eid in net.evaluated if src == "deezer"]


def _candidates(session):
    from models import PlaylistCandidate

    return {
        (c.source, c.external_id): c
        for c in session.query(PlaylistCandidate).all()
    }


def _entities(session):
    from models import WatchedEntity

    return {e.external_id: e for e in session.query(WatchedEntity).all()}


def _add_entity(session, external_id, *, origin, signals=None, source="deezer"):
    from models import WatchedEntity

    session.add(
        WatchedEntity(
            source=source, external_id=external_id, title="Existing",
            origin=origin, watched=True, created_at=NOW - timedelta(days=60),
            signals=signals,
        )
    )
    session.commit()


class TestDiscoverCore:
    def test_candidate_created_and_ignore_not_written(
        self, pl_task, sync_session, monkeypatch
    ):
        net = _Net(deezer={"1": "candidate", "2": "low"}, tidal={"t1": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net)

        cands = _candidates(sync_session)
        assert set(cands) == {("deezer", "1"), ("tidal", "t1")}
        c = cands[("deezer", "1")]
        assert c.state == "candidate"
        assert c.first_seen_at is not None and c.score is not None
        for key in ("freshness", "adds_window", "dated_in_window", "relevance",
                    "matched", "fans", "decision", "evaluated_at"):
            assert key in c.signals
        assert c.signals["decision"] == "candidate"
        assert stats["candidates_new"] == 2
        assert stats["evaluated"] == 3
        assert stats["enumerated_deezer"] == 2 and stats["enumerated_tidal"] == 1

    def test_dismissed_candidate_never_reactivated(
        self, pl_task, sync_session, monkeypatch
    ):
        from models import PlaylistCandidate

        sync_session.add(PlaylistCandidate(source="deezer", external_id="1",
                                           state="dismissed"))
        sync_session.commit()
        net = _Net(deezer={"1": "auto"})
        _run(pl_task, sync_session, monkeypatch, net, auto_follow=True)

        assert _candidates(sync_session)[("deezer", "1")].state == "dismissed"
        assert _entities(sync_session) == {}
        assert ("deezer", "1") not in net.evaluated

    def test_existing_dismissed_row_state_kept_on_upsert(
        self, pl_task, sync_session, monkeypatch
    ):
        """Defensive: even when reached, the upsert never rewrites the state."""
        from models import PlaylistCandidate

        sync_session.add(PlaylistCandidate(source="deezer", external_id="9",
                                           state="dismissed"))
        sync_session.commit()
        stats = pl_task._new_stats(False)
        ctx = {"now": NOW}
        sample = _sample("deezer", "9", "candidate")
        pl_task._upsert_candidate(
            sync_session, stats, ctx, sample,
            {"score": 0.4, "decision": "candidate"},
        )
        sync_session.commit()
        row = _candidates(sync_session)[("deezer", "9")]
        assert row.state == "dismissed"
        assert row.score == 0.4 and row.signals == {"score": 0.4,
                                                    "decision": "candidate"}

    def test_switch_off_records_would_auto(self, pl_task, sync_session, monkeypatch):
        net = _Net(deezer={"1": "auto"})
        stats = _run(pl_task, sync_session, monkeypatch, net, auto_follow=False)

        assert _entities(sync_session) == {}
        c = _candidates(sync_session)[("deezer", "1")]
        assert c.state == "candidate" and c.signals["would_auto"] is True
        assert stats["would_auto"] == 1 and stats["auto_created"] == 0
        assert stats["auto_follow_enabled"] is False

    def test_switch_on_creates_auto_entity_and_accepts_candidate(
        self, pl_task, sync_session, monkeypatch
    ):
        from models import PlaylistCandidate, UserFollow

        sync_session.add(PlaylistCandidate(source="deezer", external_id="1",
                                           state="candidate"))
        sync_session.commit()
        net = _Net(deezer={"1": "auto"})
        stats = _run(pl_task, sync_session, monkeypatch, net, auto_follow=True)

        ent = _entities(sync_session)["1"]
        assert ent.origin == "auto" and ent.watched is True
        assert ent.source == "deezer" and ent.created_at is not None
        assert ent.signals["decision"] == "auto" and ent.signals["low_streak"] == 0
        assert sync_session.query(UserFollow).count() == 0
        c = _candidates(sync_session)[("deezer", "1")]
        assert c.state == "accepted" and c.decided_at is not None
        assert stats["auto_created"] == 1

    def test_switch_on_cap_per_run(self, pl_task, sync_session, monkeypatch):
        net = _Net(deezer={str(i): "auto" for i in range(1, 6)})
        stats = _run(pl_task, sync_session, monkeypatch, net, auto_follow=True,
                     max_auto=2)

        assert len(_entities(sync_session)) == 2
        assert stats["auto_created"] == 2 and stats["would_auto"] == 3
        overflow = [c for c in _candidates(sync_session).values()
                    if c.signals.get("would_auto")]
        assert len(overflow) == 3

    def test_auto_reevaluation_streak_then_retire(
        self, pl_task, sync_session, monkeypatch
    ):
        _add_entity(sync_session, "50", origin="auto", signals={"low_streak": 2})
        net = _Net(deezer={})
        net.install(monkeypatch)
        from workers import playlist_discovery as pd

        monkeypatch.setattr(
            pd, "evaluate_deezer_playlist",
            lambda eid, cache: _sample("deezer", eid, "low"),
        )
        monkeypatch.setattr(pd, "enumerate_deezer_candidates", lambda: [])

        stats = pl_task._new_stats(True)
        pl_task._discover(sync_session, stats, deadline=float("inf"),
                          auto_follow=True, max_auto=10, now=NOW)
        ent = _entities(sync_session)["50"]
        assert ent.signals["low_streak"] == 3 and ent.watched is True
        assert stats["auto_reevaluated"] == 1 and stats["retired"] == 0

        stats = pl_task._new_stats(True)
        pl_task._discover(sync_session, stats, deadline=float("inf"),
                          auto_follow=True, max_auto=10, now=NOW)
        sync_session.expire_all()
        ent = _entities(sync_session)["50"]
        assert ent.signals["low_streak"] == 4
        assert ent.watched is False and "retired_at" in ent.signals
        assert stats["retired"] == 1

    def test_no_retirement_when_switch_off(self, pl_task, sync_session, monkeypatch):
        _add_entity(sync_session, "50", origin="auto", signals={"low_streak": 3})
        net = _Net(deezer={})
        net.install(monkeypatch)
        from workers import playlist_discovery as pd

        monkeypatch.setattr(
            pd, "evaluate_deezer_playlist",
            lambda eid, cache: _sample("deezer", eid, "low"),
        )
        stats = pl_task._new_stats(False)
        pl_task._discover(sync_session, stats, deadline=float("inf"),
                          auto_follow=False, max_auto=10, now=NOW)

        ent = _entities(sync_session)["50"]
        assert ent.signals["low_streak"] == 4 and ent.watched is True
        assert stats["retired"] == 0

    def test_good_week_resets_streak(self, pl_task, sync_session, monkeypatch):
        _add_entity(sync_session, "50", origin="auto", signals={"low_streak": 3})
        net = _Net(deezer={})
        net.install(monkeypatch)
        from workers import playlist_discovery as pd

        monkeypatch.setattr(
            pd, "evaluate_deezer_playlist",
            lambda eid, cache: _sample("deezer", eid, "auto"),
        )
        stats = pl_task._new_stats(True)
        pl_task._discover(sync_session, stats, deadline=float("inf"),
                          auto_follow=True, max_auto=10, now=NOW)
        assert _entities(sync_session)["50"].signals["low_streak"] == 0

    def test_manual_never_touched(self, pl_task, sync_session, monkeypatch):
        _add_entity(sync_session, "60", origin="manual", signals=None)
        net = _Net(deezer={"60": "low"})
        stats = _run(pl_task, sync_session, monkeypatch, net, auto_follow=True)

        ent = _entities(sync_session)["60"]
        assert ent.origin == "manual" and ent.watched is True
        assert ent.signals is None
        assert ("deezer", "60") not in net.evaluated
        assert stats["auto_reevaluated"] == 0 and _candidates(sync_session) == {}

    def test_quota_stops_deezer_pass_tidal_continues(
        self, pl_task, sync_session, monkeypatch
    ):
        from workers.source_clients import DeezerQuotaError

        net = _Net(
            deezer={"1": "candidate", "2": DeezerQuotaError("2"), "3": "candidate"},
            tidal={"t1": "candidate"},
        )
        stats = _run(pl_task, sync_session, monkeypatch, net)

        assert stats["deezer_quota_stop"] is True
        assert ("deezer", "3") not in net.evaluated
        assert set(_candidates(sync_session)) == {("deezer", "1"), ("tidal", "t1")}
        assert stats["errors"] == 0

    def test_gone_playlist_skipped(self, pl_task, sync_session, monkeypatch):
        from workers.source_clients import PlaylistGoneError

        net = _Net(deezer={"1": PlaylistGoneError("deezer", "1"), "2": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net)

        assert stats["skipped_gone"] == 1
        assert set(_candidates(sync_session)) == {("deezer", "2")}

    def test_playlist_error_does_not_fail_run(self, pl_task, sync_session, monkeypatch):
        net = _Net(deezer={"1": ValueError("boom"), "2": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net)

        assert stats["errors"] == 1
        assert set(_candidates(sync_session)) == {("deezer", "2")}

    def test_tidal_unavailable_skips_tidal(self, pl_task, sync_session, monkeypatch):
        net = _Net(deezer={"1": "candidate"}, tidal={"t1": "candidate"},
                   tidal_session_error=True)
        stats = _run(pl_task, sync_session, monkeypatch, net)

        assert stats["tidal_unavailable"] is True
        assert set(_candidates(sync_session)) == {("deezer", "1")}
        assert stats["errors"] == 0

    def test_deadline_exits_cleanly(self, pl_task, sync_session, monkeypatch):
        class _Clock:
            def __init__(self):
                self.calls = 0

            def monotonic(self):
                self.calls += 1
                return 0.0 if self.calls == 1 else 100.0

        net = _Net(deezer={"1": "candidate", "2": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net, clock=_Clock(),
                     deadline=50.0)

        assert stats["deadline_hit"] is True
        assert set(_candidates(sync_session)) == {("deezer", "1")}
        assert ("deezer", "2") not in net.evaluated

    def test_pass_order_tidal_before_deezer(self, pl_task, sync_session, monkeypatch):
        """Tidal (bounded) runs before the long Deezer pass."""
        net = _Net(deezer={"1": "candidate"}, tidal={"t1": "candidate"})
        _run(pl_task, sync_session, monkeypatch, net)
        assert net.evaluated == [("tidal", "t1"), ("deezer", "1")]


# ── Deezer resume cursor ─────────────────────────────────────────────────────

CURSOR_KEY = "discover_playlists:deezer_cursor"


class TestDeezerCursor:
    def test_tidal_evaluated_when_deadline_cuts_deezer(
        self, pl_task, sync_session, monkeypatch
    ):
        # Deadline checks: t1 (ok), d1 (ok), d2 (hit).
        net = _Net(deezer={"1": "candidate", "2": "candidate", "3": "candidate"},
                   tidal={"t1": "candidate"})
        redis = _FakeRedis()
        stats = _run(pl_task, sync_session, monkeypatch, net, clock=_Clock(2),
                     deadline=50.0, redis_client=redis)

        assert stats["deadline_hit"] is True
        assert ("tidal", "t1") in _candidates(sync_session)
        assert _deezer_order(net) == ["1"]
        assert redis.store[CURSOR_KEY] == "1"

    def test_deadline_mid_deezer_then_next_run_resumes(
        self, pl_task, sync_session, monkeypatch
    ):
        deezer = {"1": "candidate", "2": "candidate", "3": "candidate"}
        redis = _FakeRedis()
        net = _Net(deezer=deezer)
        stats = _run(pl_task, sync_session, monkeypatch, net, clock=_Clock(1),
                     deadline=50.0, redis_client=redis)
        assert stats["deadline_hit"] is True
        assert stats["deezer_cursor_start"] == 0
        assert stats["deezer_cursor_end"] == 1
        assert redis.store[CURSOR_KEY] == "1"
        assert redis.ex is not None and redis.ex >= 30 * 24 * 3600

        net2 = _Net(deezer=deezer)
        stats2 = _run(pl_task, sync_session, monkeypatch, net2,
                      clock=_Clock(10**6), deadline=50.0, redis_client=redis)
        assert stats2["deadline_hit"] is False
        assert stats2["deezer_cursor_start"] == 1
        assert _deezer_order(net2) == ["2", "3", "1"]
        assert stats2["deezer_cursor_end"] == 0
        assert redis.store[CURSOR_KEY] == "0"

    def test_full_pass_resets_cursor(self, pl_task, sync_session, monkeypatch):
        redis = _FakeRedis({CURSOR_KEY: "2"})
        net = _Net(deezer={"1": "candidate", "2": "candidate", "3": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net, redis_client=redis)

        assert _deezer_order(net) == ["3", "1", "2"]
        assert stats["deezer_cursor_start"] == 2 and stats["deezer_cursor_end"] == 0
        assert redis.store[CURSOR_KEY] == "0"

    def test_out_of_range_cursor_starts_at_zero(
        self, pl_task, sync_session, monkeypatch
    ):
        redis = _FakeRedis({CURSOR_KEY: "42"})
        net = _Net(deezer={"1": "candidate", "2": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net, redis_client=redis)

        assert _deezer_order(net) == ["1", "2"]
        assert stats["deezer_cursor_start"] == 0

    def test_quota_writes_cursor(self, pl_task, sync_session, monkeypatch):
        from workers.source_clients import DeezerQuotaError

        redis = _FakeRedis()
        net = _Net(deezer={"1": "candidate", "2": DeezerQuotaError("2"),
                           "3": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net, redis_client=redis)

        assert stats["deezer_quota_stop"] is True
        # "2" was not processed: the next run starts with it.
        assert stats["deezer_cursor_end"] == 1
        assert redis.store[CURSOR_KEY] == "1"

    def test_no_redis_runs_from_zero(self, pl_task, sync_session, monkeypatch):
        net = _Net(deezer={"1": "candidate", "2": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net, redis_client=None)

        assert _deezer_order(net) == ["1", "2"]
        assert stats["deezer_cursor_start"] == 0 and stats["errors"] == 0

    def test_broken_redis_runs_from_zero_without_failing(
        self, pl_task, sync_session, monkeypatch
    ):
        net = _Net(deezer={"1": "candidate", "2": "candidate"})
        stats = _run(pl_task, sync_session, monkeypatch, net,
                     redis_client=_BrokenRedis())

        assert _deezer_order(net) == ["1", "2"]
        assert stats["deezer_cursor_start"] == 0
        assert stats["deezer_cursor_end"] == 0
        assert stats["errors"] == 0
        assert set(_candidates(sync_session)) == {("deezer", "1"), ("deezer", "2")}

    def test_wrapper_passes_lock_client(self, pl_task, lock_redis, lock_self,
                                        monkeypatch):
        run = MagicMock(return_value={})
        monkeypatch.setattr(pl_task, "_run_discover_playlists", run)
        pl_task.discover_playlists(lock_self)
        run.assert_called_once_with(lock_self, lock_redis)


# ── Run body: CrawlLogger stats + E3 degraded check ──────────────────────────


class TestRunBody:
    def test_degraded_when_mostly_errors(self, pl_task, monkeypatch):
        clog = MagicMock()
        crawl_mod = MagicMock()
        crawl_mod.CrawlLogger.return_value.__enter__.return_value = clog
        from workers import crawl_logger

        crawl_mod.silent_failure_reason = crawl_logger.silent_failure_reason
        db_mod = MagicMock()
        monkeypatch.setitem(sys.modules, "workers.crawl_logger", crawl_mod)
        monkeypatch.setitem(sys.modules, "workers.db", db_mod)
        session_mod = MagicMock()
        monkeypatch.setattr("sqlalchemy.orm.Session", session_mod)

        def _fake_discover(session, stats, **kw):
            stats["evaluated"] = 60
            stats["errors"] = 60
            return stats

        monkeypatch.setattr(pl_task, "_discover", _fake_discover)
        task_self = MagicMock()
        task_self.request.id = "t"

        stats = pl_task._run_discover_playlists(task_self)

        assert stats["errors"] == 60
        clog.set_stats.assert_called_once()
        clog.mark_degraded.assert_called_once()
        assert crawl_mod.CrawlLogger.call_args.kwargs["task_type"] == (
            "discover_playlists"
        )


def test_release_date_type_sanity():
    # Guard the helper: samples carry real dates (date, not datetime).
    s = _sample("deezer", "1", "candidate")
    assert isinstance(s.tracks[0].release_date, date)
