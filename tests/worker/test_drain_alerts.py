"""E3 L3 — silent drain failure detections run by snapshot_backlogs.

(a) consecutive empty runs, (b) Beatport match-rate drift, (c) Beatport
never-tried backlog rising while the drain runs — each with its Sentry
fingerprint and the 6 h Redis anti-spam (fail-open). Real task module (celery
mocked, same harness as test_snapshot_backlogs.py) on an in-memory SQLite.
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
_API_PATH = os.path.join(os.path.dirname(__file__), "../../server/api")
for _p in (_SERVER_PATH, _API_PATH):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_MOCK_MODULES = [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions",
    "curl_cffi", "curl_cffi.requests",
    "requests",
    "workers.celery_app",
]
for _mod in _MOCK_MODULES:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

_celery_mock = MagicMock()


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


_celery_mock.task.side_effect = _task_decorator
_celery_app_mod = MagicMock(celery_app=_celery_mock)

from database import Base  # noqa: E402
from models import CrawlLog, MetricSnapshot  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 30, tzinfo=timezone.utc)


class _DictRedis:
    """SET NX EX stand-in for the anti-spam keys."""

    def __init__(self):
        self.store = {}
        self.ttls = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttls[key] = ex
        return True


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite:///:memory:", isolation_level="AUTOCOMMIT")
    Base.metadata.create_all(engine)
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.db as workers_db

    monkeypatch.setattr(workers_db, "get_engine", lambda: engine)
    import workers.tasks.monitoring as mod

    sentry = MagicMock()
    monkeypatch.setitem(sys.modules, "sentry_sdk", sentry)
    monkeypatch.setattr(mod, "SENTRY_DSN", "fake-dsn")
    redis = _DictRedis()
    monkeypatch.setattr(mod, "_alert_redis", lambda: redis)
    yield SimpleNamespace(mod=mod, engine=engine, sentry=sentry, redis=redis)
    engine.dispose()


def _log(engine, task_type, stats, *, started_at, status="success"):
    with Session(engine) as s:
        s.add(
            CrawlLog(
                task_type=task_type,
                source="x",
                status=status,
                started_at=started_at,
                finished_at=started_at + timedelta(minutes=1),
                duration_ms=60000,
                stats=stats,
            )
        )
        s.commit()


def _snap(engine, captured_at, never_tried):
    with Session(engine) as s:
        s.add(
            MetricSnapshot(
                captured_at=captured_at,
                payload={"enrich": {"beatport": {"never_tried": never_tried}}},
            )
        )
        s.commit()


def _fingerprints(sentry):
    return [c.kwargs.get("fingerprint") for c in sentry.capture_message.call_args_list]


# ── (a) consecutive empty runs ─────────────────────────────────────────────


class TestEmptyRuns:
    def _three(self, env, task_type, stats, status="success"):
        for h in (3, 2, 1):
            _log(env.engine, task_type, stats,
                 started_at=NOW - timedelta(hours=h), status=status)

    def test_beatport_three_empty_runs_alert(self, env):
        self._three(env, "enrich_beatport",
                    {"total": 550, "enriched": 0, "not_found": 0, "merged": 0,
                     "errors": 550})
        with Session(env.engine) as s:
            alerted = env.mod._check_empty_runs(s)
        assert alerted == ["enrich_beatport"]
        call = env.sentry.capture_message.call_args
        assert call.kwargs["level"] == "error"
        assert call.kwargs["fingerprint"] == ["drain-empty-runs", "enrich_beatport"]

    def test_daily_cap_runs_are_ignored(self, env):
        # Runs paused by the daily call cap: total > 0, 0 useful — expected,
        # never an "empty runs" alert.
        self._three(env, "enrich_beatport",
                    {"total": 550, "enriched": 0, "not_found": 0, "merged": 0,
                     "skipped": 550, "aborted_reason": "daily_cap"})
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == []
        env.sentry.capture_message.assert_not_called()

    def test_daily_cap_runs_are_skipped_not_streak_breakers(self, env):
        # Capped runs are skipped: the 3 uncapped empty runs around them still
        # form a streak.
        empty = {"total": 550, "enriched": 0, "errors": 550}
        capped = {"total": 550, "enriched": 0, "skipped": 550,
                  "aborted_reason": "daily_cap"}
        for h, st in ((6, empty), (5, capped), (4, empty), (3, capped),
                      (2, capped), (1, empty)):
            _log(env.engine, "enrich_beatport", st,
                 started_at=NOW - timedelta(hours=h))
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == ["enrich_beatport"]

    def test_degraded_runs_count(self, env):
        self._three(env, "analyze_bpm",
                    {"total": 100, "estimated": 0, "low_conf": 0,
                     "no_preview": 0, "errors": 100}, status="degraded")
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == ["analyze_bpm"]

    def test_one_useful_run_breaks_the_streak(self, env):
        empty = {"total": 550, "enriched": 0, "not_found": 0, "merged": 0}
        _log(env.engine, "enrich_beatport", empty, started_at=NOW - timedelta(hours=3))
        _log(env.engine, "enrich_beatport", {**empty, "not_found": 4},
             started_at=NOW - timedelta(hours=2))
        _log(env.engine, "enrich_beatport", empty, started_at=NOW - timedelta(hours=1))
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == []
        env.sentry.capture_message.assert_not_called()

    def test_idle_runs_are_not_empty_failures(self, env):
        # total 0 = nothing to do (backlog drained), not a failure.
        self._three(env, "enrich_beatport", {"total": 0, "enriched": 0})
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == []

    def test_fewer_than_three_runs(self, env):
        for h in (2, 1):
            _log(env.engine, "enrich_catalog",
                 {"total": 100, "enriched": 0, "errors": 100},
                 started_at=NOW - timedelta(hours=h))
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == []

    def test_error_and_running_rows_are_ignored(self, env):
        empty = {"total": 550, "enriched": 0}
        self._three(env, "enrich_beatport", empty)
        # A newer error/running row does not count as a finished run.
        _log(env.engine, "enrich_beatport", None, started_at=NOW, status="running")
        _log(env.engine, "enrich_beatport", None,
             started_at=NOW - timedelta(minutes=10), status="error")
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == ["enrich_beatport"]

    def test_legacy_deezer_rows_without_total(self, env):
        # Pre-E3 Deezer stats: no total, no not_found → total = counter sum.
        self._three(env, "enrich_catalog", {"enriched": 0, "errors": 80, "merged": 0})
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == ["enrich_catalog"]

    def test_deezer_not_found_is_useful(self, env):
        self._three(env, "enrich_catalog",
                    {"total": 100, "enriched": 0, "merged": 0, "not_found": 100,
                     "errors": 0})
        with Session(env.engine) as s:
            assert env.mod._check_empty_runs(s) == []


# ── (b) Beatport match-rate drift ──────────────────────────────────────────


class TestMatchDrift:
    def _prior_week(self, env, enriched, total):
        for d in range(2, 8):
            _log(env.engine, "enrich_beatport",
                 {"total": total, "enriched": enriched},
                 started_at=NOW - timedelta(days=d))

    def test_drift_alerts(self, env):
        self._prior_week(env, enriched=300, total=550)  # ~54.5 %
        for h in (1, 2):
            _log(env.engine, "enrich_beatport", {"total": 550, "enriched": 50},
                 started_at=NOW - timedelta(hours=h))  # ~9 %
        with Session(env.engine) as s:
            assert env.mod._check_beatport_match_drift(s, NOW) is True
        call = env.sentry.capture_message.call_args
        assert call.kwargs["level"] == "warning"
        assert call.kwargs["fingerprint"] == ["beatport-match-drift"]

    def test_no_drift_when_rate_holds(self, env):
        self._prior_week(env, enriched=300, total=550)
        _log(env.engine, "enrich_beatport", {"total": 550, "enriched": 200},
             started_at=NOW - timedelta(hours=1))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_match_drift(s, NOW) is False

    def test_below_min_volume_is_ignored(self, env):
        self._prior_week(env, enriched=300, total=550)
        _log(env.engine, "enrich_beatport", {"total": 499, "enriched": 0},
             started_at=NOW - timedelta(hours=1))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_match_drift(s, NOW) is False

    def test_no_history_no_alert(self, env):
        _log(env.engine, "enrich_beatport", {"total": 550, "enriched": 0},
             started_at=NOW - timedelta(hours=1))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_match_drift(s, NOW) is False


# ── (c) Beatport backlog rising ────────────────────────────────────────────


class TestBacklogRising:
    def _snaps(self, env, values, jitter=timedelta(0)):
        for days, value in zip((3, 2, 1), values):
            _snap(env.engine, NOW - timedelta(days=days) + jitter, value)

    def test_rising_with_active_drain_alerts(self, env):
        self._snaps(env, (100, 200, 300), jitter=timedelta(minutes=40))
        _log(env.engine, "enrich_beatport", {"total": 550, "enriched": 10},
             started_at=NOW - timedelta(hours=2))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_backlog_rising(s, NOW, 400) is True
        call = env.sentry.capture_message.call_args
        assert call.kwargs["fingerprint"] == ["beatport-backlog-rising"]
        assert "100 → 200 → 300 → 400" in call.args[0]

    def test_not_strictly_rising(self, env):
        self._snaps(env, (100, 200, 200))
        _log(env.engine, "enrich_beatport", {"total": 550},
             started_at=NOW - timedelta(hours=2))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_backlog_rising(s, NOW, 400) is False

    def test_no_drain_run_no_alert(self, env):
        # Rising because the drain is OFF is a different problem (missed
        # check-ins / empty runs cover it).
        self._snaps(env, (100, 200, 300))
        _log(env.engine, "enrich_beatport", {"total": 0},
             started_at=NOW - timedelta(hours=2))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_backlog_rising(s, NOW, 400) is False

    def test_missing_snapshot_outside_tolerance(self, env):
        _snap(env.engine, NOW - timedelta(days=3), 100)
        _snap(env.engine, NOW - timedelta(days=2, hours=2), 200)  # > ±1 h
        _snap(env.engine, NOW - timedelta(days=1), 300)
        _log(env.engine, "enrich_beatport", {"total": 550},
             started_at=NOW - timedelta(hours=2))
        with Session(env.engine) as s:
            assert env.mod._check_beatport_backlog_rising(s, NOW, 400) is False


# ── anti-spam + isolation ──────────────────────────────────────────────────


class TestAntiSpam:
    def test_second_alert_within_window_is_suppressed(self, env):
        assert env.mod._send_alert("m", level="error", fingerprint=["a", "b"])
        assert not env.mod._send_alert("m", level="error", fingerprint=["a", "b"])
        assert env.sentry.capture_message.call_count == 1
        assert env.redis.ttls["alert:sent:a:b"] == 21600

    def test_distinct_fingerprints_both_sent(self, env):
        env.mod._send_alert("m", level="error", fingerprint=["a"])
        env.mod._send_alert("m", level="error", fingerprint=["b"])
        assert env.sentry.capture_message.call_count == 2

    def test_fail_open_when_redis_down(self, env, monkeypatch):
        def _boom():
            raise ConnectionError("redis down")

        monkeypatch.setattr(env.mod, "_alert_redis", _boom)
        assert env.mod._send_alert("m", level="error", fingerprint=["a"])
        assert env.mod._send_alert("m", level="error", fingerprint=["a"])
        assert env.sentry.capture_message.call_count == 2

    def test_noop_without_dsn(self, env, monkeypatch):
        monkeypatch.setattr(env.mod, "SENTRY_DSN", "")
        assert not env.mod._send_alert("m", level="error", fingerprint=["a"])
        env.sentry.capture_message.assert_not_called()


class TestWiredIntoSnapshot:
    def test_snapshot_run_raises_empty_run_alert(self, env):
        now = datetime.now(timezone.utc)
        for h in (3, 2, 1):
            _log(env.engine, "enrich_beatport",
                 {"total": 550, "enriched": 0, "errors": 550},
                 started_at=now - timedelta(hours=h))

        payload = env.mod._run_snapshot_backlogs()

        assert "enrich" in payload
        assert ["drain-empty-runs", "enrich_beatport"] in _fingerprints(env.sentry)

    def test_failing_check_never_costs_the_snapshot(self, env, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("check bug")

        monkeypatch.setattr(env.mod, "_check_empty_runs", _boom)
        monkeypatch.setattr(env.mod, "_check_beatport_match_drift", _boom)
        monkeypatch.setattr(env.mod, "_check_beatport_backlog_rising", _boom)

        env.mod._run_snapshot_backlogs()

        with Session(env.engine) as s:
            assert s.query(MetricSnapshot).count() == 1
