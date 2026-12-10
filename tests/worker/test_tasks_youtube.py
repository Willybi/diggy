"""Tests for the C14.b L5 nightly YouTube DJ-set watch task.

Two session types, same conventions as test_tasks_link_set_artists.py:

  * the single-instance Redis lock in the task WRAPPER (SET NX EX + conditional
    release) — driven with a celery/redis sys.modules mock harness (celery is not
    installed in the test env), ``_run_crawl_youtube_channels`` stubbed;
  * the async CORE ``_crawl_channels`` — driven end-to-end over an OWN in-memory
    aiosqlite engine (StaticPool) via ``asyncio.run``, with the L2 youtube client
    (feed + durations) MOCKED and the duration gate + ``upsert_youtube_set`` REAL,
    so we exercise set creation + last_checked_at stamping against a real DB.

The clock for the AV9 deadline test is faked by replacing the task module's
``time`` attribute (never the global ``time`` — asyncio's loop reads
``time.monotonic`` internally and would consume the fake sequence; the AV9 pitfall).
Parallel-safe: each test builds its own engine; no shared module state is mutated
beyond monkeypatch (auto-restored).
"""
import asyncio
import datetime
import os
import sys
from unittest.mock import MagicMock

import pytest

# Make the workers package importable (same pattern as test_tasks_link_set_artists).
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# celery is not installed in the test env → mock the modules the task imports.
for _mod in [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions", "requests", "curl_cffi",
]:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()


# _run_crawl_youtube_channels does `from celery.exceptions import
# SoftTimeLimitExceeded` and uses it in an `except` — needs a real Exception
# subclass, not a MagicMock attribute (same technique as test_deadline_exit).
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


@pytest.fixture
def youtube_task(monkeypatch):
    """Import the real task module with celery mocked (fresh workers.tasks init)."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.tasks.youtube as youtube_task

    return youtube_task


# ── Task wrapper: single-instance Redis lock ──────────────────────────────────


@pytest.fixture
def lock_redis(monkeypatch):
    """Controllable redis client; defaults acquire + cleanly release the lock."""
    client = MagicMock()
    client.set.return_value = True
    client.get.return_value = "task-yt"
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def lock_self():
    task_self = MagicMock()
    task_self.request.id = "task-yt"
    return task_self


class TestCrawlYoutubeChannelsLock:
    """Same SET NX EX + conditional-release pattern as the other crawl tasks."""

    def test_skips_when_lock_held(
        self, youtube_task, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock()
        monkeypatch.setattr(youtube_task, "_run_crawl_youtube_channels", run)
        lock_redis.set.return_value = False  # nx=True: lock already held
        lock_redis.get.return_value = "task-other"

        result = youtube_task.crawl_youtube_channels(lock_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()
        lock_redis.delete.assert_not_called()

    def test_acquires_runs_and_releases(
        self, youtube_task, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock(return_value={"channels": 1, "sets_created": 2})
        monkeypatch.setattr(youtube_task, "_run_crawl_youtube_channels", run)
        lock_redis.set.return_value = True
        lock_redis.get.return_value = "task-yt"  # still owns the lock

        result = youtube_task.crawl_youtube_channels(lock_self)

        assert result == {"channels": 1, "sets_created": 2}
        run.assert_called_once_with(lock_self)
        _, kwargs = lock_redis.set.call_args
        assert kwargs.get("nx") is True
        assert kwargs.get("ex") == youtube_task.YOUTUBE_CRAWL_LOCK_TTL
        lock_redis.delete.assert_called_once_with("lock:crawl_youtube_channels")

    def test_does_not_release_lock_it_no_longer_owns(
        self, youtube_task, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock(return_value={})
        monkeypatch.setattr(youtube_task, "_run_crawl_youtube_channels", run)
        lock_redis.set.return_value = True
        lock_redis.get.return_value = "task-newer"  # someone else owns it now

        youtube_task.crawl_youtube_channels(lock_self)

        lock_redis.delete.assert_not_called()

    def test_lock_ttl_strictly_covers_time_limit(self, youtube_task):
        # The TTL must exceed the hard time_limit so the lock can't expire mid-run;
        # both must reference the shared module constants (one source of truth).
        assert (
            youtube_task.YOUTUBE_CRAWL_LOCK_TTL
            > youtube_task.YOUTUBE_CRAWL_TIME_LIMIT
        )
        assert (
            youtube_task.crawl_youtube_channels.soft_time_limit
            == youtube_task.YOUTUBE_CRAWL_SOFT_TIME_LIMIT
        )
        assert (
            youtube_task.crawl_youtube_channels.time_limit
            == youtube_task.YOUTUBE_CRAWL_TIME_LIMIT
        )
        # No autoretry (SoftTimeLimitExceeded IS an Exception).
        assert youtube_task.crawl_youtube_channels.autoretry_for == ()
        # Margin leaves an actual working window.
        assert (
            0
            < youtube_task.YOUTUBE_CRAWL_DEADLINE_MARGIN
            < youtube_task.YOUTUBE_CRAWL_SOFT_TIME_LIMIT
        )


# ── Async core: _crawl_channels over an in-memory aiosqlite engine ────────────

D = datetime.date
_PUB = datetime.datetime(2020, 2, 1, 12, 0, tzinfo=datetime.timezone.utc)


class _FakeAsyncCM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeLimiter:
    """RateLimiter() stand-in: acquire(name) is an async CM; records the source."""

    def __init__(self):
        self.acquired = []

    def acquire(self, name):
        self.acquired.append(name)
        return _FakeAsyncCM()


class _FakeClock:
    """Deterministic time.monotonic stand-in (same shape as test_deadline_exit):
    pops the sequence one call at a time, then keeps returning the last value."""

    def __init__(self, values):
        self._values = list(values)

    def monotonic(self):
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]


def _video(video_id, title, *, published=_PUB, thumbnail_url=None):
    # Shape emitted by workers.youtube.parse_channel_feed (no duration_ms — the
    # task injects it from the durations map before calling upsert_youtube_set).
    return {
        "video_id": video_id,
        "title": title,
        "published": published,
        "thumbnail_url": thumbnail_url,
    }


def _install_youtube_client_mocks(monkeypatch, feed_by_channel, durations):
    """Mock the L2 client's network cores (feed + durations); the gate +
    upsert_youtube_set stay REAL. Returns a call recorder."""
    from workers import youtube as yt

    calls = {"feed": [], "durations": []}

    async def _fetch_channel_feed(client, channel_id):
        calls["feed"].append(channel_id)
        return list(feed_by_channel.get(channel_id, []))

    async def _fetch_video_durations(client, video_ids, api_key):
        calls["durations"].append(list(video_ids))
        if not api_key:
            return {}
        return {v: durations[v] for v in video_ids if v in durations}

    monkeypatch.setattr(yt, "fetch_channel_feed", _fetch_channel_feed)
    monkeypatch.setattr(yt, "fetch_video_durations", _fetch_video_durations)
    return calls


def _run_core(seed_fn, read_fn, *, api_key, deadline):
    """Own in-memory aiosqlite engine (StaticPool → one shared conn), schema
    created, ``seed_fn(session)`` seeded, then ``_crawl_channels`` run against it,
    then ``read_fn(session)`` snapshotted — ALL under a SINGLE event loop (the
    StaticPool aiosqlite connection is bound to its creating loop, so reads must
    stay in it). Returns ``{"stats", "snapshot"}``. Mirrors test_youtube.py /
    test_import_trackid_clean's self-contained pattern."""
    import workers.tasks.youtube as youtube_task
    from database import Base
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    async def _go():
        engine = create_async_engine(
            "sqlite+aiosqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async with factory() as db:
            await db.run_sync(seed_fn)
            await db.commit()

        stats = await youtube_task._crawl_channels(
            factory, object(), _FakeLimiter(), api_key=api_key, deadline=deadline
        )

        async with factory() as db:
            snapshot = await db.run_sync(read_fn)

        await engine.dispose()
        return {"stats": stats, "snapshot": snapshot}

    return asyncio.run(_go())


def _seed_channel(session, *, external_id, name="Boiler Room", watched=True,
                  excluded=False, last_checked_at=None):
    from models import Channel

    session.add(
        Channel(
            platform="youtube",
            external_id=external_id,
            name=name,
            watched=watched,
            excluded=excluded,
            last_checked_at=last_checked_at,
        )
    )


class TestCrawlChannelsCore:
    def test_creates_set_and_stamps_last_checked_at(self, youtube_task, monkeypatch):
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={
                "UC_boiler": [
                    _video("VID_LONG", "Peggy Gou live set"),
                    _video("VID_SHORT", "Teaser clip"),
                ]
            },
            durations={"VID_LONG": 3600, "VID_SHORT": 600},
        )

        def _read(session):
            from models import Channel, DJSet

            sets = session.query(DJSet).all()
            chan = session.query(Channel).one()
            return {
                "n_sets": len(sets),
                "ext": sets[0].external_id if sets else None,
                "source": sets[0].source if sets else None,
                "dur_ms": sets[0].duration_ms if sets else None,
                "last_checked": chan.last_checked_at,
            }

        out = _run_core(
            lambda s: _seed_channel(s, external_id="UC_boiler"),
            _read,
            api_key="KEY",
            deadline=float("inf"),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["channels"] == 1
        assert stats["videos_seen"] == 2
        assert stats["sets_created"] == 1  # only the long video clears the gate
        assert stats["deadline_hit"] is False

        assert snap["n_sets"] == 1
        assert snap["ext"] == "VID_LONG"
        assert snap["source"] == "youtube"
        assert snap["dur_ms"] == 3600 * 1000  # seconds → ms, from the durations map
        assert snap["last_checked"] is not None

    def test_no_api_key_is_graceful_noop(self, youtube_task, monkeypatch):
        calls = _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={"UC_boiler": [_video("VID_LONG", "Long set")]},
            durations={"VID_LONG": 3600},
        )

        def _read(session):
            from models import Channel, DJSet

            return {
                "n_sets": session.query(DJSet).count(),
                "last_checked": session.query(Channel).one().last_checked_at,
            }

        out = _run_core(
            lambda s: _seed_channel(s, external_id="UC_boiler"),
            _read,
            api_key="",  # no Data-API key
            deadline=float("inf"),
        )
        stats, snap = out["stats"], out["snapshot"]

        # No crash; nothing created; the channel is NOT stamped (stays due).
        assert stats == {
            "channels": 0,
            "channels_total": 0,
            "feed_errors": 0,
            "duration_errors": 0,
            "videos_seen": 0,
            "sets_created": 0,
            "deadline_hit": False,
        }
        assert calls["feed"] == []  # early no-op, no feed fetched
        assert snap["n_sets"] == 0
        assert snap["last_checked"] is None

    def test_deadline_stops_before_next_channel(self, youtube_task, monkeypatch):
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={
                "UC_a": [_video("VID_A", "Set A")],
                "UC_b": [_video("VID_B", "Set B")],
            },
            durations={"VID_A": 3600, "VID_B": 3600},
        )
        # Clock: deadline is passed by the CALLER (100.0). The first channel's
        # check reads 0.0 (< 100 → processed); the second reads 1e9 (>= 100 →
        # break). Fake ONLY the module's `time` (never the global — the event loop
        # reads time.monotonic internally; AV9 pitfall).
        monkeypatch.setattr(youtube_task, "time", _FakeClock([0.0, 10**9]))

        def _seed(session):
            _seed_channel(session, external_id="UC_a", name="A")
            _seed_channel(session, external_id="UC_b", name="B")

        def _read(session):
            from models import Channel, DJSet

            stamped = (
                session.query(Channel)
                .filter(Channel.last_checked_at.isnot(None))
                .count()
            )
            return {"n_sets": session.query(DJSet).count(), "stamped": stamped}

        out = _run_core(_seed, _read, api_key="KEY", deadline=100.0)
        stats, snap = out["stats"], out["snapshot"]

        # Exactly one channel processed; the loop broke cleanly before the second.
        assert stats["channels"] == 1
        assert stats["sets_created"] == 1
        assert stats["deadline_hit"] is True
        assert snap["n_sets"] == 1
        assert snap["stamped"] == 1  # only the processed channel was stamped

    def test_already_known_video_is_skipped(self, youtube_task, monkeypatch):
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={"UC_boiler": [_video("VID_LONG", "Long set")]},
            durations={"VID_LONG": 3600},
        )

        def _seed(session):
            from models import DJSet

            _seed_channel(session, external_id="UC_boiler")
            # A youtube set already exists for this video → filtered out.
            session.add(
                DJSet(
                    external_id="VID_LONG",
                    source="youtube",
                    title="Long set",
                    created_at=_PUB,
                )
            )

        def _read(session):
            from models import DJSet

            return session.query(DJSet).filter_by(source="youtube").count()

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))
        stats, snap = out["stats"], out["snapshot"]

        assert stats["channels"] == 1
        assert stats["videos_seen"] == 1
        assert stats["sets_created"] == 0  # the only video was already known
        assert snap == 1  # still just the pre-existing one

    def test_feed_http_error_skips_channel_without_stamping(
        self, youtube_task, monkeypatch
    ):
        from workers import youtube as yt

        async def _boom_feed(client, channel_id):
            if channel_id == "UC_bad":
                raise yt.YouTubeHTTPError(503, f"feed:{channel_id}")
            return [_video("VID_OK", "Good set")]

        async def _durations(client, video_ids, api_key):
            return {v: 3600 for v in video_ids}

        monkeypatch.setattr(yt, "fetch_channel_feed", _boom_feed)
        monkeypatch.setattr(yt, "fetch_video_durations", _durations)

        def _seed(session):
            # Both watched; the outage channel must not fail the other one.
            _seed_channel(session, external_id="UC_bad", name="Bad")
            _seed_channel(session, external_id="UC_good", name="Good")

        def _read(session):
            from models import Channel

            bad = session.query(Channel).filter_by(external_id="UC_bad").one()
            good = session.query(Channel).filter_by(external_id="UC_good").one()
            return {
                "bad_stamped": bad.last_checked_at is not None,
                "good_stamped": good.last_checked_at is not None,
            }

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))
        stats, snap = out["stats"], out["snapshot"]

        # The outage channel is skipped (not counted, not stamped); the other runs.
        assert stats["channels"] == 1
        assert stats["sets_created"] == 1
        assert snap["bad_stamped"] is False  # outage → NOT stamped, retried later
        assert snap["good_stamped"] is True
        # The miss stays visible although the run itself succeeds.
        assert stats["channels_total"] == 2
        assert stats["feed_errors"] == 1
        assert stats["feed_error_codes"] == "503:1"

    def test_feed_error_stats_group_codes_and_exception_types(
        self, youtube_task, monkeypatch
    ):
        from workers import youtube as yt

        failures = {
            "UC_a": yt.YouTubeHTTPError(404, "feed:UC_a"),
            "UC_b": yt.YouTubeHTTPError(404, "feed:UC_b"),
            "UC_c": yt.YouTubeHTTPError(500, "feed:UC_c"),
            "UC_d": TimeoutError("slow"),
        }

        async def _feed(client, channel_id):
            raise failures[channel_id]

        monkeypatch.setattr(yt, "fetch_channel_feed", _feed)

        def _seed(session):
            for ext in failures:
                _seed_channel(session, external_id=ext, name=ext)

        out = _run_core(
            _seed, lambda session: None, api_key="KEY", deadline=float("inf")
        )
        stats = out["stats"]

        assert stats["channels"] == 0
        assert stats["channels_total"] == 4
        assert stats["feed_errors"] == 4
        assert stats["feed_error_codes"] == "404:2, 500:1, TimeoutError:1"

    def test_feed_network_timeout_is_a_warning_not_an_error(
        self, youtube_task, monkeypatch, caplog
    ):
        # DIGGY-APP-27: an httpx ReadTimeout on one feed is transient — skipped,
        # not stamped, counted, but logged as a WARNING (no Sentry error event).
        import logging

        import httpx
        from workers import youtube as yt

        async def _feed(client, channel_id):
            if channel_id == "UC_slow":
                raise httpx.ReadTimeout("read timed out")
            return [_video("VID_OK", "Good set")]

        async def _durations(client, video_ids, api_key):
            return {v: 3600 for v in video_ids}

        monkeypatch.setattr(yt, "fetch_channel_feed", _feed)
        monkeypatch.setattr(yt, "fetch_video_durations", _durations)

        def _seed(session):
            _seed_channel(session, external_id="UC_slow", name="Slow")
            _seed_channel(session, external_id="UC_good", name="Good")

        def _read(session):
            from models import Channel

            slow = session.query(Channel).filter_by(external_id="UC_slow").one()
            return slow.last_checked_at is not None

        with caplog.at_level(logging.WARNING, logger="workers.tasks.youtube"):
            out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))
        stats = out["stats"]

        assert stats["channels"] == 1
        assert stats["feed_errors"] == 1
        assert stats["feed_error_codes"] == "ReadTimeout:1"
        assert out["snapshot"] is False  # not stamped → retried next run
        yt_records = [r for r in caplog.records if r.name == "workers.tasks.youtube"]
        assert any(r.levelno == logging.WARNING for r in yt_records)
        assert not any(r.levelno >= logging.ERROR for r in yt_records)

    def test_duration_error_is_counted_separately(self, youtube_task, monkeypatch):
        from workers import youtube as yt

        async def _feed(client, channel_id):
            return [_video("VID_1", "Some set")]

        async def _durations(client, video_ids, api_key):
            raise yt.YouTubeHTTPError(403, "videos.list")

        monkeypatch.setattr(yt, "fetch_channel_feed", _feed)
        monkeypatch.setattr(yt, "fetch_video_durations", _durations)

        def _seed(session):
            _seed_channel(session, external_id="UC_x", name="X")

        out = _run_core(
            _seed, lambda session: None, api_key="KEY", deadline=float("inf")
        )
        stats = out["stats"]

        assert stats["channels"] == 1  # the feed itself was read
        assert stats["duration_errors"] == 1
        assert stats["feed_errors"] == 0
        assert "feed_error_codes" not in stats

    def test_excluded_and_unwatched_channels_are_ignored(
        self, youtube_task, monkeypatch
    ):
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={"UC_ok": [_video("VID_OK", "Set")]},
            durations={"VID_OK": 3600},
        )

        def _seed(session):
            _seed_channel(session, external_id="UC_ok", name="Watched")
            _seed_channel(
                session, external_id="UC_excl", name="Excluded", excluded=True
            )
            _seed_channel(
                session, external_id="UC_off", name="Unwatched", watched=False
            )
            # A watched channel with no resolved external_id must be skipped too.
            _seed_channel(session, external_id=None, name="Unresolved")

        out = _run_core(
            _seed, lambda s: None, api_key="KEY", deadline=float("inf")
        )
        stats = out["stats"]

        assert stats["channels"] == 1  # only the single watched, resolved channel
        assert stats["sets_created"] == 1


class TestCrawlRecordsChannelExternalId:
    def test_set_carries_the_crawled_channel_id(self, youtube_task, monkeypatch):
        """C14.d / L1: the crawled channel's « UC… » id lands on the set."""
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={"UC_boiler": [_video("VID_LONG", "Peggy Gou live set")]},
            durations={"VID_LONG": 3600},
        )

        def _read(session):
            from models import DJSet

            return [s.channel_external_id for s in session.query(DJSet).all()]

        out = _run_core(
            lambda s: _seed_channel(s, external_id="UC_boiler"),
            _read,
            api_key="KEY",
            deadline=float("inf"),
        )
        assert out["snapshot"] == ["UC_boiler"]


# ── C14.d L3: per-tier cadence ────────────────────────────────────────────────

_NOW = datetime.datetime(2026, 12, 10, 1, 30, tzinfo=datetime.timezone.utc)


def _days_ago(days):
    return _NOW - datetime.timedelta(days=days)


class TestChannelCadencePure:
    def test_never_checked_is_always_due(self, youtube_task):
        assert youtube_task._is_channel_due(_NOW, None, None) is True
        assert youtube_task._is_channel_due(_NOW, None, _days_ago(1)) is True

    def test_active_channel_is_daily_with_slack(self, youtube_task):
        last_set = _days_ago(10)  # < 60 d → daily
        # Stamped ~23h ago by the previous nightly run → due thanks to the slack.
        assert youtube_task._is_channel_due(
            _NOW, _NOW - datetime.timedelta(hours=23), last_set
        ) is True
        # Below 1 - 0.25 day → not due.
        assert youtube_task._is_channel_due(
            _NOW, _NOW - datetime.timedelta(hours=17), last_set
        ) is False

    def test_warm_channel_every_three_days(self, youtube_task):
        last_set = _days_ago(100)  # 60-180 d → every 3 days
        assert youtube_task._is_channel_due(_NOW, _days_ago(1), last_set) is False
        assert youtube_task._is_channel_due(_NOW, _days_ago(2), last_set) is False
        # 3 days minus the slack: the run fired ~2.8 days after the stamp.
        assert youtube_task._is_channel_due(_NOW, _days_ago(2.8), last_set) is True

    def test_cold_channel_every_seven_days(self, youtube_task):
        last_set = _days_ago(400)  # >= 180 d → every 7 days
        assert youtube_task._is_channel_due(_NOW, _days_ago(6), last_set) is False
        assert youtube_task._is_channel_due(_NOW, _days_ago(6.8), last_set) is True

    def test_no_known_set_is_cold(self, youtube_task):
        assert youtube_task._is_channel_due(_NOW, _days_ago(6), None) is False
        assert youtube_task._is_channel_due(_NOW, _days_ago(7), None) is True

    def test_naive_datetimes_are_read_as_utc(self, youtube_task):
        naive = (_NOW - datetime.timedelta(hours=23)).replace(tzinfo=None)
        assert youtube_task._is_channel_due(_NOW, naive, _days_ago(5)) is True

    def test_malformed_last_set_at_is_ignored(self, youtube_task):
        assert youtube_task._parse_last_set_at({"last_set_at": "nope"}) is None
        assert youtube_task._parse_last_set_at(None) is None
        parsed = youtube_task._parse_last_set_at(
            {"last_set_at": "2026-12-01T00:00:00+00:00"}
        )
        assert parsed == datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)


def _recent(hours):
    return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=hours
    )


class TestCrawlCadence:
    def test_not_due_channel_is_skipped_and_not_stamped(
        self, youtube_task, monkeypatch
    ):
        calls = _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={
                "UC_fresh": [_video("VID_F", "Fresh set")],
                "UC_due": [_video("VID_D", "Due set")],
            },
            durations={"VID_F": 3600, "VID_D": 3600},
        )
        checked = _recent(2)  # 2h ago: not due on any tier

        def _seed(session):
            from models import Channel

            session.add(
                Channel(
                    platform="youtube",
                    external_id="UC_fresh",
                    name="Fresh",
                    watched=True,
                    last_checked_at=checked,
                    signals={"last_set_at": _recent(24).isoformat()},
                )
            )
            _seed_channel(session, external_id="UC_due", name="Due")

        def _read(session):
            from models import Channel

            fresh = session.query(Channel).filter_by(external_id="UC_fresh").one()
            return fresh.last_checked_at

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))
        stats = out["stats"]

        assert calls["feed"] == ["UC_due"]  # the not-due channel is never read
        assert stats["channels_total"] == 2
        assert stats["due_total"] == 1
        assert stats["skipped_not_due"] == 1
        assert stats["channels"] == 1
        assert youtube_task._as_utc(out["snapshot"]) == checked  # untouched

    def _run_stamp(self, monkeypatch, *, published, signals=None):
        """One channel, one long video published at ``published``; returns
        (stats, stored signals)."""
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={
                "UC_boiler": [_video("VID_LONG", "Long set", published=published)]
            },
            durations={"VID_LONG": 3600},
        )

        def _seed(session):
            from models import Channel

            session.add(
                Channel(
                    platform="youtube",
                    external_id="UC_boiler",
                    name="Boiler Room",
                    watched=True,
                    signals=signals,
                )
            )

        def _read(session):
            from models import Channel

            return session.query(Channel).one().signals

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))
        return out["stats"], out["snapshot"]

    def test_last_set_at_is_the_publication_date(self, youtube_task, monkeypatch):
        stats, signals = self._run_stamp(
            monkeypatch, published=_PUB, signals={"auto_watch": True}
        )

        assert stats["sets_created"] == 1
        assert signals["auto_watch"] is True  # other keys survive
        stamped = datetime.datetime.fromisoformat(signals["last_set_at"])
        assert youtube_task._as_utc(stamped) == _PUB  # not the run time

    def test_old_video_seen_first_time_keeps_channel_cold(
        self, youtube_task, monkeypatch
    ):
        published = _recent(24 * 300)
        stats, signals = self._run_stamp(monkeypatch, published=published)

        assert stats["sets_created"] == 1
        stamped = youtube_task._parse_last_set_at(signals)
        assert stamped == published
        now = datetime.datetime.now(datetime.timezone.utc)
        assert (
            youtube_task._channel_cadence_days(now, stamped)
            == youtube_task.YOUTUBE_CADENCE_COLD_EVERY
        )
        # Next night (checked ~23h ago): a cold channel is NOT due.
        assert youtube_task._is_channel_due(
            now, now - datetime.timedelta(hours=23), stamped
        ) is False

    def test_no_publication_date_falls_back_to_run_time(
        self, youtube_task, monkeypatch
    ):
        before = datetime.datetime.now(datetime.timezone.utc)
        _stats, signals = self._run_stamp(monkeypatch, published=None)

        assert datetime.datetime.fromisoformat(signals["last_set_at"]) >= before

    def test_stamp_never_moves_last_set_at_backwards(
        self, youtube_task, monkeypatch
    ):
        recent = _recent(24 * 5)
        stats, signals = self._run_stamp(
            monkeypatch,
            published=_recent(24 * 300),  # older than what is stored
            signals={"last_set_at": recent.isoformat()},
        )

        assert stats["sets_created"] == 1
        assert youtube_task._parse_last_set_at(signals) == recent

    def test_no_set_created_leaves_signals_alone(self, youtube_task, monkeypatch):
        _install_youtube_client_mocks(
            monkeypatch,
            feed_by_channel={"UC_x": [_video("VID_SHORT", "Teaser")]},
            durations={"VID_SHORT": 600},  # below the set gate
        )

        def _read(session):
            from models import Channel

            chan = session.query(Channel).one()
            return {"signals": chan.signals, "checked": chan.last_checked_at}

        out = _run_core(
            lambda s: _seed_channel(s, external_id="UC_x", name="X"),
            _read,
            api_key="KEY",
            deadline=float("inf"),
        )
        assert out["snapshot"]["signals"] is None
        assert out["snapshot"]["checked"] is not None

    def test_last_set_at_initialised_from_played_date(
        self, youtube_task, monkeypatch
    ):
        _install_youtube_client_mocks(monkeypatch, feed_by_channel={}, durations={})
        today = datetime.datetime.now(datetime.timezone.utc).date()
        by_id_date = today - datetime.timedelta(days=10)
        # Checked 2 days ago: the id-matched channel (active → daily) is due and
        # gets the initialised value written; the name-matched one (warm → every
        # 3 days) is NOT due, so it stays unwritten.
        checked = _recent(48)

        def _seed(session):
            from models import Channel, DJSet

            for ext, name in (("UC_id", "By Id"), ("UC_name", "By Name")):
                session.add(
                    Channel(
                        platform="youtube",
                        external_id=ext,
                        name=name,
                        watched=True,
                        last_checked_at=checked,
                    )
                )
            session.add_all(
                [
                    DJSet(
                        external_id="V1", source="youtube", title="a",
                        channel="By Id", channel_external_id="UC_id",
                        played_date=by_id_date, created_at=_recent(24 * 50),
                    ),
                    DJSet(
                        external_id="V2", source="youtube", title="b",
                        channel="By Id", channel_external_id="UC_id",
                        played_date=today - datetime.timedelta(days=300),
                        created_at=_recent(1),
                    ),
                    # An undated set is ignored even though it was created today.
                    DJSet(
                        external_id="V0", source="youtube", title="z",
                        channel="By Name", created_at=_recent(1),
                    ),
                    # Legacy set without an id → attributed by channel name.
                    DJSet(
                        external_id="V3", source="youtube", title="c",
                        channel="By Name",
                        played_date=today - datetime.timedelta(days=100),
                        created_at=_recent(1),
                    ),
                    # A non-youtube set never counts (would make it « active »).
                    DJSet(
                        external_id="T1", source="trackid", title="d",
                        channel="By Name", played_date=today,
                        created_at=_recent(1),
                    ),
                ]
            )

        def _read(session):
            from models import Channel

            return {c.external_id: c.signals for c in session.query(Channel).all()}

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))
        stats, snap = out["stats"], out["snapshot"]

        assert stats["due_total"] == 1
        assert stats["skipped_not_due"] == 1
        written = youtube_task._parse_last_set_at(snap["UC_id"])
        # played_date (a Date) → midnight UTC.
        assert written == datetime.datetime(
            by_id_date.year, by_id_date.month, by_id_date.day,
            tzinfo=datetime.timezone.utc,
        )
        assert snap["UC_name"] is None  # not due → not stamped

    def test_backfilled_old_sets_do_not_make_a_channel_active(
        self, youtube_task, monkeypatch
    ):
        """Old videos created TODAY by a backfill: the tier follows played_date."""
        _install_youtube_client_mocks(monkeypatch, feed_by_channel={}, durations={})
        today = datetime.datetime.now(datetime.timezone.utc).date()

        def _seed(session):
            from models import Channel, DJSet

            session.add(
                Channel(
                    platform="youtube",
                    external_id="UC_back",
                    name="Backfilled",
                    watched=True,
                    last_checked_at=_recent(23),  # due only if « active »
                )
            )
            session.add(
                DJSet(
                    external_id="V", source="youtube", title="t",
                    channel="Backfilled", channel_external_id="UC_back",
                    played_date=today - datetime.timedelta(days=400),
                    created_at=_recent(1),
                )
            )

        def _read(session):
            from models import Channel

            return session.query(Channel).one().signals

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))

        assert out["stats"]["due_total"] == 0
        assert out["stats"]["skipped_not_due"] == 1
        assert out["snapshot"] is None  # not due → nothing written

    def test_init_by_name_makes_a_legacy_channel_active(
        self, youtube_task, monkeypatch
    ):
        _install_youtube_client_mocks(monkeypatch, feed_by_channel={}, durations={})
        played = datetime.datetime.now(datetime.timezone.utc).date() - (
            datetime.timedelta(days=5)
        )

        def _seed(session):
            from models import Channel, DJSet

            session.add(
                Channel(
                    platform="youtube",
                    external_id="UC_legacy",
                    name="Legacy",
                    watched=True,
                    last_checked_at=_recent(23),  # due only if « active »
                )
            )
            session.add(
                DJSet(
                    external_id="V", source="youtube", title="t",
                    channel="Legacy", played_date=played,
                    created_at=_recent(24 * 200),
                )
            )

        def _read(session):
            from models import Channel

            return session.query(Channel).one().signals

        out = _run_core(_seed, _read, api_key="KEY", deadline=float("inf"))

        assert out["stats"]["due_total"] == 1
        written = youtube_task._parse_last_set_at(out["snapshot"])
        assert written.date() == played

