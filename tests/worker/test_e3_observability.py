"""E3 L3 — "dead in silence" observability.

- CrawlLogger.mark_degraded + the pure silent_failure_reason (real SQLite row);
- the shared Sentry Cron helper (workers/sentry_cron.py): config derivation,
  no-op without SENTRY_DSN, check-in around a lock-skipped run, and the
  schedules kept identical to the beat entries of celery_app.py;
- the refresh_beatport_token task (no credentials / nominal / failures).
"""
import ast
import os
import re
import sys
import types
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
_API_PATH = os.path.join(os.path.dirname(__file__), "../../server/api")
for _p in (_SERVER_PATH, _API_PATH):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Mock infra that isn't available outside Docker (same pattern as
# test_beatport_lock.py — setdefault keeps this idempotent across files).
_MOCK_MODULES = [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions",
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
from models import CrawlLog  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402


@pytest.fixture
def fake_sentry(monkeypatch):
    """A fake sentry_sdk (+ sentry_sdk.crons) installed in sys.modules."""
    sdk = MagicMock()
    crons = types.ModuleType("sentry_sdk.crons")
    crons.monitor = MagicMock()
    sdk.crons = crons
    monkeypatch.setitem(sys.modules, "sentry_sdk", sdk)
    monkeypatch.setitem(sys.modules, "sentry_sdk.crons", crons)
    return sdk


# ── CrawlLogger.mark_degraded ──────────────────────────────────────────────


@pytest.fixture
def log_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _crawl_logger_mod():
    import workers.crawl_logger as mod

    return mod


class TestMarkDegraded:
    def test_degraded_status_message_and_sentry(self, log_session, fake_sentry):
        mod = _crawl_logger_mod()
        with mod.CrawlLogger(log_session, task_type="enrich_beatport") as clog:
            clog.set_stats({"total": 550, "errors": 550})
            clog.mark_degraded("550/550 entries in error")

        row = log_session.query(CrawlLog).one()
        assert row.status == "degraded"
        assert row.error_message == "550/550 entries in error"
        assert row.finished_at is not None
        fake_sentry.capture_message.assert_called_once()
        call = fake_sentry.capture_message.call_args
        assert call.args[0] == "[enrich_beatport] degraded: 550/550 entries in error"
        assert call.kwargs["level"] == "warning"
        assert call.kwargs["fingerprint"] == ["crawl-degraded", "enrich_beatport"]

    def test_reason_truncated_to_2000(self, log_session, fake_sentry):
        mod = _crawl_logger_mod()
        with mod.CrawlLogger(log_session, task_type="t") as clog:
            clog.mark_degraded("x" * 5000)
        assert len(log_session.query(CrawlLog).one().error_message) == 2000

    def test_exception_wins_over_degraded(self, log_session, fake_sentry):
        mod = _crawl_logger_mod()
        with pytest.raises(RuntimeError):
            with mod.CrawlLogger(log_session, task_type="t") as clog:
                clog.mark_degraded("would be degraded")
                raise RuntimeError("boom")

        row = log_session.query(CrawlLog).one()
        assert row.status == "error"
        assert row.error_message == "RuntimeError: boom"
        fake_sentry.capture_message.assert_not_called()

    def test_plain_run_stays_success(self, log_session, fake_sentry):
        mod = _crawl_logger_mod()
        with mod.CrawlLogger(log_session, task_type="t") as clog:
            clog.set_stats({"enriched": 1})
        assert log_session.query(CrawlLog).one().status == "success"
        fake_sentry.capture_message.assert_not_called()

    def test_sentry_failure_never_costs_the_row(self, log_session, fake_sentry):
        mod = _crawl_logger_mod()
        fake_sentry.capture_message.side_effect = RuntimeError("sentry down")
        with mod.CrawlLogger(log_session, task_type="t") as clog:
            clog.mark_degraded("bad")
        assert log_session.query(CrawlLog).one().status == "degraded"


class TestSilentFailureReason:
    def test_all_errors_over_floor(self):
        mod = _crawl_logger_mod()
        reason = mod.silent_failure_reason(
            {"enriched": 0}, total=550, errors=550, ratio=0.9, min_total=50
        )
        assert reason is not None
        assert "550/550" in reason and "0 enriched" in reason

    def test_ratio_boundary_is_inclusive(self):
        mod = _crawl_logger_mod()
        assert mod.silent_failure_reason({}, total=100, errors=90, ratio=0.9,
                                         min_total=50)
        assert mod.silent_failure_reason({}, total=100, errors=89, ratio=0.9,
                                         min_total=50) is None

    def test_min_total_floor(self):
        mod = _crawl_logger_mod()
        assert mod.silent_failure_reason({}, total=49, errors=49, ratio=0.9,
                                         min_total=50) is None
        assert mod.silent_failure_reason({}, total=50, errors=50, ratio=0.9,
                                         min_total=50)

    def test_zero_total(self):
        mod = _crawl_logger_mod()
        assert mod.silent_failure_reason({}, total=0, errors=0, min_total=0) is None

    def test_env_thresholds(self, monkeypatch):
        mod = _crawl_logger_mod()
        monkeypatch.setenv("DRAIN_DEGRADED_ERROR_RATIO", "0.5")
        monkeypatch.setenv("DRAIN_DEGRADED_MIN_TOTAL", "10")
        assert mod.silent_failure_reason({}, total=10, errors=5)
        assert mod.silent_failure_reason({}, total=9, errors=9) is None

    def test_env_defaults(self, monkeypatch):
        mod = _crawl_logger_mod()
        monkeypatch.delenv("DRAIN_DEGRADED_ERROR_RATIO", raising=False)
        monkeypatch.delenv("DRAIN_DEGRADED_MIN_TOTAL", raising=False)
        assert mod.silent_failure_reason({}, total=50, errors=45)
        assert mod.silent_failure_reason({}, total=50, errors=44) is None
        assert mod.silent_failure_reason({}, total=49, errors=49) is None


# ── Sentry Cron helper ─────────────────────────────────────────────────────


def _sentry_cron():
    import workers.sentry_cron as mod

    return mod


class TestSentryCronHelper:
    def test_config_derived_from_time_limit(self):
        mod = _sentry_cron()
        cfg = mod.build_monitor_config("0 * * * *", 3300)
        assert cfg["schedule"] == {"type": "crontab", "value": "0 * * * *"}
        assert cfg["timezone"] == "Europe/Paris"
        assert cfg["checkin_margin"] == mod.DEFAULT_CHECKIN_MARGIN
        assert cfg["max_runtime"] == 56  # ceil(3300/60)=55, +1
        assert mod.build_monitor_config("0 5 * * *", 9000)["max_runtime"] == 151
        assert mod.build_monitor_config("x", 120)["max_runtime"] == 3

    def test_slug(self):
        mod = _sentry_cron()
        assert (
            mod.monitor_slug("workers.tasks.enrich_catalog_beatport")
            == "enrich-catalog-beatport"
        )

    def test_noop_without_dsn(self, monkeypatch, fake_sentry):
        mod = _sentry_cron()
        monkeypatch.delenv("SENTRY_DSN", raising=False)
        with mod.cron_monitor("workers.tasks.enrich_catalog", time_limit=9000):
            pass
        fake_sentry.crons.monitor.assert_not_called()

    def test_noop_for_unregistered_task(self, monkeypatch, fake_sentry):
        mod = _sentry_cron()
        monkeypatch.setenv("SENTRY_DSN", "https://k@o.ingest.sentry.io/1")
        with mod.cron_monitor("workers.tasks.unknown", time_limit=60):
            pass
        fake_sentry.crons.monitor.assert_not_called()

    def test_monitor_used_with_dsn(self, monkeypatch, fake_sentry):
        mod = _sentry_cron()
        monkeypatch.setenv("SENTRY_DSN", "https://k@o.ingest.sentry.io/1")
        with mod.cron_monitor("workers.tasks.enrich_catalog", time_limit=9000):
            pass
        fake_sentry.crons.monitor.assert_called_once()
        kwargs = fake_sentry.crons.monitor.call_args.kwargs
        assert kwargs["monitor_slug"] == "enrich-catalog"
        assert kwargs["monitor_config"]["schedule"]["value"] == "0 5 * * *"
        assert kwargs["monitor_config"]["max_runtime"] == 151

    def test_decorator_passes_args_and_result(self, monkeypatch, fake_sentry):
        mod = _sentry_cron()
        monkeypatch.setenv("SENTRY_DSN", "https://k@o.ingest.sentry.io/1")

        @mod.cron_monitored("workers.tasks.enrich_catalog", time_limit=9000)
        def task(self, a, *, b=0):
            return (self, a, b)

        assert task("s", 1, b=2) == ("s", 1, 2)
        assert task.__name__ == "task"
        cm = fake_sentry.crons.monitor.return_value
        cm.__enter__.assert_called_once()
        cm.__exit__.assert_called_once()

    def test_lock_skipped_run_still_checks_in(self, monkeypatch, fake_sentry):
        """A slot skipped because the lock is held is a served slot: the
        check-in wraps the lock check, so it still reports OK."""
        monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
        for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
            del sys.modules[m]
        import workers.tasks.catalog as catalog

        client = MagicMock()
        client.set.return_value = False  # lock held
        client.get.return_value = "task-other"
        redis_mod = MagicMock()
        redis_mod.from_url.return_value = client
        monkeypatch.setitem(sys.modules, "redis", redis_mod)
        monkeypatch.setenv("SENTRY_DSN", "https://k@o.ingest.sentry.io/1")
        task_self = MagicMock()
        task_self.request.id = "task-abc"

        result = catalog.enrich_catalog_beatport(task_self)

        assert result["skipped"] == "already_running"
        fake_sentry.crons.monitor.assert_called_once()
        assert (
            fake_sentry.crons.monitor.call_args.kwargs["monitor_slug"]
            == "enrich-catalog-beatport"
        )
        cm = fake_sentry.crons.monitor.return_value
        cm.__exit__.assert_called_once_with(None, None, None)


def _beat_crontabs() -> dict:
    """task name → 'm h dom mon dow' from the beat entries of celery_app.py
    (source-level: celery isn't importable outside Docker)."""
    path = os.path.join(_SERVER_PATH, "workers", "celery_app.py")
    with open(path, encoding="utf-8") as f:
        source = f.read()
    out = {}
    for m in re.finditer(
        r'"task":\s*"([^"]+)",\s*"schedule":\s*crontab\(([^)]*)\)', source
    ):
        call = ast.parse(f"crontab({m.group(2)})", mode="eval").body
        kw = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
        out[m.group(1)] = " ".join(
            str(kw.get(name, "*"))
            for name in (
                "minute", "hour", "day_of_month", "month_of_year", "day_of_week"
            )
        )
    return out


class TestCronSchedulesMatchBeat:
    def test_every_monitored_task_matches_its_beat_entry(self):
        mod = _sentry_cron()
        beat = _beat_crontabs()
        for task_name, schedule in mod.CRON_SCHEDULES.items():
            assert task_name in beat, f"{task_name} has no beat entry"
            assert schedule == beat[task_name], (
                f"{task_name}: Sentry {schedule!r} != beat {beat[task_name]!r}"
            )

    def test_expected_tasks_are_monitored(self):
        mod = _sentry_cron()
        assert set(mod.CRON_SCHEDULES) == {
            "workers.tasks.enrich_catalog_beatport",
            "workers.tasks.enrich_catalog",
            "workers.tasks.analyze_bpm_previews",
            "workers.tasks.backfill_trackid_sets",
            "workers.tasks.crawl_youtube_channels",
            "workers.tasks.fetch_youtube_tracklists",
            "workers.tasks.match_community_tracklists",
            "workers.tasks.check_followed_artists",
            "workers.tasks.refresh_beatport_token",
            "workers.tasks.discover_playlists",
            "workers.tasks.ingest_beatport_charts",
            "workers.tasks.classify_new_genres",
            "workers.tasks.recompute_genre_families",
        }

    def test_refresh_token_beat_entry_and_route(self):
        path = os.path.join(_SERVER_PATH, "workers", "celery_app.py")
        with open(path, encoding="utf-8") as f:
            source = f.read()
        assert _beat_crontabs()["workers.tasks.refresh_beatport_token"] == (
            "40 */6 * * *"
        )
        assert (
            '"workers.tasks.refresh_beatport_token": {"queue": "enrich"}'
            in source
        )


# ── refresh_beatport_token ─────────────────────────────────────────────────


class _FakeAuthError(Exception):
    pass


@pytest.fixture
def refresh_env(monkeypatch):
    """catalog module with celery mocked + every call-time import stubbed."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.tasks.catalog as catalog

    clog = MagicMock()
    crawl_mod = MagicMock()
    crawl_mod.CrawlLogger.return_value.__enter__.return_value = clog
    crawl_mod.CrawlLogger.return_value.__exit__.return_value = False
    monkeypatch.setitem(sys.modules, "workers.crawl_logger", crawl_mod)
    monkeypatch.setitem(sys.modules, "workers.db", MagicMock())

    auth = MagicMock()
    auth.has_credentials.return_value = True
    auth.refresh.return_value = {"action": "refresh", "expires_at": 0}
    auth.get_access_token.return_value = "tok-123"
    auth_mod = types.SimpleNamespace(
        API_BASE="https://api.beatport.com/v4",
        HTTP_TIMEOUT=30,
        USER_AGENT="Mozilla/5.0 test",
        BeatportAuthError=_FakeAuthError,
        get_auth=lambda: auth,
    )
    monkeypatch.setitem(sys.modules, "beatport.auth", auth_mod)

    requests_mod = MagicMock()
    requests_mod.get.return_value.status_code = 200
    monkeypatch.setitem(sys.modules, "requests", requests_mod)

    task_self = MagicMock()
    task_self.request.id = "task-refresh"
    return types.SimpleNamespace(
        catalog=catalog, clog=clog, auth=auth, requests=requests_mod,
        task_self=task_self, crawl_mod=crawl_mod,
    )


class TestRefreshBeatportToken:
    def test_routed_with_short_time_limit_and_no_autoretry(self, refresh_env):
        task = refresh_env.catalog.refresh_beatport_token
        assert task.name == "workers.tasks.refresh_beatport_token"
        assert task.time_limit <= 120
        assert task.autoretry_for == ()

    def test_no_credentials_is_a_skip(self, refresh_env):
        refresh_env.auth.has_credentials.return_value = False

        stats = refresh_env.catalog.refresh_beatport_token(refresh_env.task_self)

        assert stats == {"skipped": "no_credentials"}
        refresh_env.auth.refresh.assert_not_called()
        refresh_env.requests.get.assert_not_called()
        refresh_env.clog.set_stats.assert_called_once_with(stats)
        kwargs = refresh_env.crawl_mod.CrawlLogger.call_args.kwargs
        assert kwargs["task_type"] == "beatport_auth"
        assert kwargs["source"] == "beatport"

    def test_nominal_refresh_and_account_check(self, refresh_env, monkeypatch):
        catalog = refresh_env.catalog
        monkeypatch.setattr(catalog.time, "time", lambda: 1000.0)
        refresh_env.auth.refresh.return_value = {
            "action": "login", "expires_at": 4600.0,
        }

        stats = catalog.refresh_beatport_token(refresh_env.task_self)

        assert stats == {"action": "login", "expires_in_s": 3600, "account_ok": True}
        refresh_env.clog.set_stats.assert_called_once_with(stats)
        call = refresh_env.requests.get.call_args
        assert call.args[0] == "https://api.beatport.com/v4/my/account"
        assert call.kwargs["headers"]["Authorization"] == "Bearer tok-123"
        assert call.kwargs["headers"]["User-Agent"] == "Mozilla/5.0 test"
        # No secret in the stats.
        assert "tok-123" not in repr(stats)

    def test_refresh_failure_raises(self, refresh_env):
        refresh_env.auth.refresh.side_effect = _FakeAuthError("login refused")

        with pytest.raises(_FakeAuthError):
            refresh_env.catalog.refresh_beatport_token(refresh_env.task_self)
        refresh_env.requests.get.assert_not_called()

    def test_account_401_invalidates_and_raises(self, refresh_env):
        refresh_env.requests.get.return_value.status_code = 401

        with pytest.raises(_FakeAuthError, match="HTTP 401"):
            refresh_env.catalog.refresh_beatport_token(refresh_env.task_self)
        refresh_env.auth.invalidate.assert_called_once_with("tok-123")

    def test_account_5xx_raises_without_invalidating(self, refresh_env):
        refresh_env.requests.get.return_value.status_code = 503

        with pytest.raises(_FakeAuthError, match="HTTP 503"):
            refresh_env.catalog.refresh_beatport_token(refresh_env.task_self)
        refresh_env.auth.invalidate.assert_not_called()



class TestDailyCapRunStaysSuccess:
    """E3 L3 correction — real CrawlLogger on SQLite: a Beatport run stopped by
    the daily call cap is recorded "success", with no Sentry capture."""

    def test_capped_run_is_success_without_sentry(
        self, log_session, fake_sentry, monkeypatch
    ):
        from unittest.mock import AsyncMock

        monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
        for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
            del sys.modules[m]
        import workers.tasks.catalog as catalog

        real_logger = _crawl_logger_mod()
        crawl_mod = types.SimpleNamespace(
            CrawlLogger=lambda _s, **kw: real_logger.CrawlLogger(log_session, **kw),
            silent_failure_reason=real_logger.silent_failure_reason,
        )
        monkeypatch.setitem(sys.modules, "workers.crawl_logger", crawl_mod)
        monkeypatch.setitem(sys.modules, "workers.db", MagicMock())
        monkeypatch.setitem(sys.modules, "services.image_service", MagicMock())
        monkeypatch.setitem(sys.modules, "workers.rate_limiter", MagicMock())

        class _Pool:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setitem(
            sys.modules, "workers.async_http",
            MagicMock(HttpPool=lambda limiter, **kw: _Pool()),
        )
        enrichment = MagicMock()
        enrichment.select_enrich_candidates.return_value = [MagicMock()] * 60
        enrichment.enrich_beatport_batch = AsyncMock(
            return_value={"enriched": 0, "not_found": 0, "errors": 0,
                          "merged": 0, "skipped": 50, "aborted": "daily_cap"}
        )
        monkeypatch.setitem(sys.modules, "workers.enrichment", enrichment)

        stats = catalog._run_enrich_catalog_beatport(
            MagicMock(request=MagicMock(id="t")), 550
        )

        row = log_session.query(CrawlLog).one()
        assert row.status == "success"
        assert row.error_message is None
        assert row.stats["aborted_reason"] == "daily_cap"
        assert stats["aborted_reason"] == "daily_cap"
        fake_sentry.capture_message.assert_not_called()
