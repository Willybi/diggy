"""Tests for the C14.c L4 nightly YouTube tracklist reader.

Same conventions as test_tasks_youtube.py:

  * the Data-API client cores ``fetch_video_snippets`` / ``fetch_comment_threads``
    — driven with a tiny in-process fake ``httpx`` client (no network);
  * the PURE helpers (``is_tracklist_due``, ``line_to_columns``, ordering);
  * the task WRAPPER lock — celery/redis sys.modules mock harness;
  * the async CORE ``_fetch_tracklists`` — end-to-end over an OWN in-memory
    aiosqlite engine (StaticPool) with the two client cores MOCKED and the
    parser (``workers.yt_tracklist``) + ``materialize_parent`` REAL.

Parallel-safe: each test builds its own engine; module state only via monkeypatch.
"""
import asyncio
import datetime
import logging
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

from workers import youtube as yt  # noqa: E402
from workers.yt_tracklist import (  # noqa: E402
    KIND_CLEAN,
    KIND_ID,
    KIND_UNSPLIT,
    TracklistLine,
)

UTC = datetime.timezone.utc
D = datetime.date
SECRET = "SECRET-KEY-123"


@pytest.fixture
def task_mod(monkeypatch):
    """Import the real task module with celery mocked (fresh workers.tasks init)."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.tasks.yt_tracklists as task_mod

    return task_mod


# ── Client: fetch_video_snippets / fetch_comment_threads ──────────────────────


class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    async def get(self, url, params=None):
        self.calls.append((url, params or {}))
        return self._handler(url, params or {})


def _err(reason):
    return {"error": {"errors": [{"reason": reason}]}}


class TestFetchVideoSnippets:
    def test_batches_and_maps_snippets(self):
        def handler(url, params):
            assert url.endswith("/videos")
            assert params["part"] == "snippet"
            ids = params["id"].split(",")
            items = [
                {
                    "id": v,
                    "snippet": {
                        "publishedAt": "2026-01-01T00:00:00Z",
                        "channelId": "UCx",
                        "description": f"desc {v}",
                    },
                }
                for v in ids
                if v != "GONE"
            ]
            return _FakeResp(200, {"items": items})

        client = _FakeClient(handler)
        ids = [f"V{i}" for i in range(60)] + ["GONE"]
        out = asyncio.run(yt.fetch_video_snippets(client, ids, SECRET))
        assert len(client.calls) == 2  # 50 + 11
        assert "GONE" not in out
        assert out["V3"] == {
            "published_at": "2026-01-01T00:00:00Z",
            "channel_id": "UCx",
            "description": "desc V3",
        }

    def test_quota_raises_quota_error_without_key(self):
        client = _FakeClient(lambda u, p: _FakeResp(403, _err("quotaExceeded")))
        with pytest.raises(yt.YouTubeQuotaError) as exc:
            asyncio.run(yt.fetch_video_snippets(client, ["A"], SECRET))
        assert SECRET not in str(exc.value)
        assert "googleapis" not in str(exc.value)

    def test_other_error_raises_http_error(self):
        client = _FakeClient(lambda u, p: _FakeResp(500, {}))
        with pytest.raises(yt.YouTubeHTTPError) as exc:
            asyncio.run(yt.fetch_video_snippets(client, ["A"], SECRET))
        assert not isinstance(exc.value, yt.YouTubeQuotaError)
        assert SECRET not in str(exc.value)


class TestFetchCommentThreads:
    def test_returns_comments(self):
        payload = {
            "items": [
                {
                    "snippet": {
                        "topLevelComment": {
                            "snippet": {
                                "textOriginal": "00:00 A - B",
                                "publishedAt": "2026-01-02T00:00:00Z",
                            }
                        }
                    }
                }
            ]
        }
        client = _FakeClient(lambda u, p: _FakeResp(200, payload))
        comments, refusal = asyncio.run(
            yt.fetch_comment_threads(client, "VID", SECRET)
        )
        assert refusal is None
        assert comments == [
            {"text": "00:00 A - B", "published_at": "2026-01-02T00:00:00Z"}
        ]
        _url, params = client.calls[0]
        assert params["maxResults"] == 100
        assert params["order"] == "relevance"
        assert params["textFormat"] == "plainText"

    def test_per_video_refusal_is_returned(self):
        client = _FakeClient(
            lambda u, p: _FakeResp(403, _err("commentsDisabled"))
        )
        comments, refusal = asyncio.run(
            yt.fetch_comment_threads(client, "VID", SECRET)
        )
        assert comments is None
        assert refusal == "403:commentsDisabled"
        assert SECRET not in refusal

    def test_not_found_without_body(self):
        client = _FakeClient(lambda u, p: _FakeResp(404, {}))
        comments, refusal = asyncio.run(
            yt.fetch_comment_threads(client, "VID", SECRET)
        )
        assert comments is None
        assert refusal == "404:unknown"

    @pytest.mark.parametrize(
        "status,reason",
        [
            (403, "quotaExceeded"),
            (403, "dailyLimitExceeded"),
            (400, "keyInvalid"),
            (401, ""),
            (429, ""),
        ],
    )
    def test_key_level_refusal_raises(self, status, reason):
        body = _err(reason) if reason else {}
        client = _FakeClient(lambda u, p: _FakeResp(status, body))
        with pytest.raises(yt.YouTubeQuotaError) as exc:
            asyncio.run(yt.fetch_comment_threads(client, "VID", SECRET))
        assert exc.value.status_code == status
        assert SECRET not in str(exc.value)
        assert "key=" not in str(exc.value)


# ── Pure helpers ─────────────────────────────────────────────────────────────

NOW = datetime.datetime(2026, 6, 20, 2, 30, tzinfo=UTC)


def _at(day, hour=2, minute=30):
    return datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


class TestIsTracklistDue:
    def test_never_read_is_due(self, task_mod):
        assert task_mod.is_tracklist_due(D(2026, 6, 19), None, NOW)

    def test_read_before_plus2_and_now_past_plus2(self, task_mod):
        anchor = D(2026, 6, 10)
        checked = _at(anchor)  # read on day 0
        assert task_mod.is_tracklist_due(anchor, checked, _at(D(2026, 6, 12)))
        # Day +1: the +2 deadline is not reached yet.
        assert not task_mod.is_tracklist_due(anchor, checked, _at(D(2026, 6, 11)))

    def test_plus7_and_plus90_reads(self, task_mod):
        anchor = D(2026, 1, 1)
        checked_plus2 = _at(D(2026, 1, 3))
        assert task_mod.is_tracklist_due(anchor, checked_plus2, _at(D(2026, 1, 8)))
        checked_plus7 = _at(D(2026, 1, 8))
        assert not task_mod.is_tracklist_due(
            anchor, checked_plus7, _at(D(2026, 3, 1))
        )
        assert task_mod.is_tracklist_due(anchor, checked_plus7, _at(D(2026, 4, 1)))

    def test_read_after_plus90_is_never_due(self, task_mod):
        anchor = D(2026, 1, 1)
        checked = _at(D(2026, 4, 2))  # past +90 (2026-04-01)
        for later in (D(2026, 4, 3), D(2026, 12, 31), D(2030, 1, 1)):
            assert not task_mod.is_tracklist_due(anchor, checked, _at(later))

    def test_old_video_read_once(self, task_mod):
        anchor = D(2019, 5, 5)
        assert task_mod.is_tracklist_due(anchor, None, NOW)
        assert not task_mod.is_tracklist_due(anchor, NOW, NOW)
        assert not task_mod.is_tracklist_due(
            anchor, NOW, NOW + datetime.timedelta(days=400)
        )

    def test_cadence_slack(self, task_mod):
        anchor = D(2026, 6, 10)
        checked = _at(anchor)
        # A run starting at 23:00 the day before the +2 deadline still counts it.
        early_run = datetime.datetime(2026, 6, 11, 23, 0, tzinfo=UTC)
        assert task_mod.is_tracklist_due(anchor, checked, early_run)
        # ... and that read covers the deadline: no second read the next night.
        assert not task_mod.is_tracklist_due(anchor, early_run, _at(D(2026, 6, 12)))
        # Outside the slack, a run 10 h early does not count it.
        too_early = datetime.datetime(2026, 6, 11, 14, 0, tzinfo=UTC)
        assert not task_mod.is_tracklist_due(anchor, checked, too_early)

    def test_naive_datetimes_are_utc(self, task_mod):
        anchor = D(2026, 6, 10)
        naive_checked = datetime.datetime(2026, 6, 10, 2, 30)
        assert task_mod.is_tracklist_due(anchor, naive_checked, _at(D(2026, 6, 12)))

    def test_anchor_falls_back_to_created_at(self, task_mod):
        created = datetime.datetime(2026, 3, 4, 23, 0, tzinfo=UTC)
        assert task_mod.anchor_date(None, created) == D(2026, 3, 4)
        assert task_mod.anchor_date(D(2026, 1, 1), created) == D(2026, 1, 1)
        assert task_mod.anchor_date(None, None) is None


class TestLineToColumns:
    def _line(self, kind, left, right, raw="raw text", tc=1000):
        return TracklistLine(
            position=1, timecode_ms=tc, left=left, right=right, raw=raw, kind=kind
        )

    def test_clean(self, task_mod):
        cols = task_mod.line_to_columns(self._line(KIND_CLEAN, "Artist", "Title"))
        assert cols == {
            "raw_artist": "Artist",
            "raw_title": "Title",
            "is_id": False,
            "timecode_ms": 1000,
        }

    def test_id_with_sides(self, task_mod):
        cols = task_mod.line_to_columns(self._line(KIND_ID, "Artist", "ID"))
        assert cols["is_id"] is True
        assert (cols["raw_artist"], cols["raw_title"]) == ("Artist", "ID")

    def test_id_without_sides(self, task_mod):
        cols = task_mod.line_to_columns(self._line(KIND_ID, None, None, raw="???"))
        assert cols["is_id"] is True
        assert (cols["raw_artist"], cols["raw_title"]) == (None, "???")

    def test_unsplit(self, task_mod):
        cols = task_mod.line_to_columns(
            self._line(KIND_UNSPLIT, None, None, raw="Intro", tc=None)
        )
        assert cols == {
            "raw_artist": None,
            "raw_title": "Intro",
            "is_id": False,
            "timecode_ms": None,
        }

    def test_long_text_is_cut(self, task_mod):
        cols = task_mod.line_to_columns(self._line(KIND_CLEAN, "A" * 900, "B"))
        assert len(cols["raw_artist"]) == 500


# ── Task wrapper: single-instance Redis lock ──────────────────────────────────


@pytest.fixture
def lock_redis(monkeypatch):
    client = MagicMock()
    client.set.return_value = True
    client.get.return_value = "task-ytl"
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def lock_self():
    task_self = MagicMock()
    task_self.request.id = "task-ytl"
    return task_self


class TestLock:
    def test_skips_when_lock_held(self, task_mod, lock_redis, lock_self, monkeypatch):
        run = MagicMock()
        monkeypatch.setattr(task_mod, "_run_fetch_youtube_tracklists", run)
        lock_redis.set.return_value = False
        lock_redis.get.return_value = "task-other"

        result = task_mod.fetch_youtube_tracklists(lock_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()
        lock_redis.delete.assert_not_called()

    def test_acquires_runs_and_releases(
        self, task_mod, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock(return_value={"checked": 3})
        monkeypatch.setattr(task_mod, "_run_fetch_youtube_tracklists", run)

        assert task_mod.fetch_youtube_tracklists(lock_self) == {"checked": 3}
        _, kwargs = lock_redis.set.call_args
        assert kwargs.get("nx") is True
        assert kwargs.get("ex") == task_mod.YT_TRACKLIST_LOCK_TTL
        lock_redis.delete.assert_called_once_with("lock:fetch_youtube_tracklists")

    def test_limits_and_no_autoretry(self, task_mod):
        assert task_mod.YT_TRACKLIST_LOCK_TTL > task_mod.YT_TRACKLIST_TIME_LIMIT
        t = task_mod.fetch_youtube_tracklists
        assert t.soft_time_limit == task_mod.YT_TRACKLIST_SOFT_TIME_LIMIT
        assert t.time_limit == task_mod.YT_TRACKLIST_TIME_LIMIT
        assert t.autoretry_for == ()
        assert (
            0
            < task_mod.YT_TRACKLIST_DEADLINE_MARGIN
            < task_mod.YT_TRACKLIST_SOFT_TIME_LIMIT
        )


# ── Async core over an in-memory aiosqlite engine ─────────────────────────────


class _FakeAsyncCM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeLimiter:
    def acquire(self, name):
        assert name == "youtube"
        return _FakeAsyncCM()


def _desc(n_clean, prefix="Artist"):
    """A description holding a timed tracklist with ``n_clean`` clean lines."""
    return "Tracklist:\n" + "\n".join(
        f"{i:02d}:00 {prefix} {i} - Title {i}" for i in range(n_clean)
    )


def _install_client(monkeypatch, *, snippets=None, comments=None, calls=None):
    """Mock the two client cores. ``snippets``: {vid: description} (absent = video
    unavailable) or an exception instance; ``comments``: {vid: list | (None,
    reason) | exception}."""
    snippets = snippets or {}
    comments = comments or {}
    calls = calls if calls is not None else {"snippets": [], "comments": []}

    async def _snip(client, video_ids, api_key):
        calls["snippets"].append(list(video_ids))
        if isinstance(snippets, Exception):
            raise snippets
        return {
            v: {"published_at": None, "channel_id": "UC", "description": d}
            for v, d in snippets.items()
            if v in video_ids
        }

    async def _comm(client, video_id, api_key):
        calls["comments"].append(video_id)
        value = comments.get(video_id, [])
        if isinstance(value, Exception):
            raise value
        if isinstance(value, tuple):
            return value
        return value, None

    monkeypatch.setattr(yt, "fetch_video_snippets", _snip)
    monkeypatch.setattr(yt, "fetch_comment_threads", _comm)
    return calls


def _run_core(seed_fn, read_fn, *, api_key="KEY", deadline=float("inf"),
              max_videos=2000, now=NOW):
    import workers.tasks.yt_tracklists as task_mod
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
        stats = await task_mod._fetch_tracklists(
            factory,
            object(),
            _FakeLimiter(),
            api_key=api_key,
            deadline=deadline,
            max_videos=max_videos,
            now=now,
        )
        async with factory() as db:
            snapshot = await db.run_sync(read_fn)
        await engine.dispose()
        return stats, snapshot

    return asyncio.run(_go())


def _add_set(session, set_id, *, source="youtube", external_id=None,
             played_date=D(2026, 6, 19), checked_at=None, parent_set_id=None,
             is_virtual=False, tracklist_source=None, title=None):
    from models import DJSet

    session.add(
        DJSet(
            id=set_id,
            source=source,
            external_id=external_id if external_id is not None else (
                f"VID{set_id}" if source == "youtube" else str(set_id)
            ),
            title=title or f"Set {set_id}",
            played_date=played_date,
            created_at=datetime.datetime(2026, 6, 19, tzinfo=UTC),
            tracklist_checked_at=checked_at,
            parent_set_id=parent_set_id,
            is_virtual=is_virtual,
            tracklist_source=tracklist_source,
        )
    )
    session.flush()


def _add_track(session, set_id, position, *, artist="A", title="T", is_id=False,
               catalog_id=None):
    from models import SetTrack

    session.add(
        SetTrack(
            set_id=set_id,
            position=position,
            raw_artist=artist,
            raw_title=title,
            is_id=is_id,
            catalog_id=catalog_id,
        )
    )


def _read_sets(session):
    from models import DJSet, SetTrack

    out = {}
    for s in session.query(DJSet).order_by(DJSet.id):
        tracks = (
            session.query(SetTrack)
            .filter(SetTrack.set_id == s.id)
            .order_by(SetTrack.position)
            .all()
        )
        out[s.id] = {
            "checked": s.tracklist_checked_at,
            "source": s.tracklist_source,
            "completion": s.completion_pct,
            "tracks": [
                (t.position, t.raw_artist, t.raw_title, t.is_id, t.timecode_ms,
                 t.catalog_id, t.match_attempted_at)
                for t in tracks
            ],
        }
    return out


class TestEligibility:
    def test_root_youtube_eligible_trackid_sibling_and_virtual_not(
        self, task_mod, monkeypatch
    ):
        calls = _install_client(monkeypatch, snippets={})

        def seed(s):
            _add_set(s, 1)  # YouTube root → eligible
            _add_set(s, 10, source="virtual", is_virtual=True)  # virtual parent
            _add_set(s, 11, parent_set_id=10)  # YT child, TrackID sibling → no
            _add_set(s, 12, source="trackid", parent_set_id=10)
            _add_set(s, 20, source="virtual", is_virtual=True)
            _add_set(s, 21, parent_set_id=20)  # YT child, no TrackID sibling → yes
            _add_set(s, 30, is_virtual=True)  # virtual youtube row → no
            _add_set(s, 40, source="trackid")  # not youtube → no
            _add_set(s, 50, source="trackid")
            _add_set(s, 51, parent_set_id=50)  # YT child of a REAL set → no

        stats, _ = _run_core(seed, lambda s: None)
        assert sorted(sum(calls["snippets"], [])) == ["VID1", "VID21"]
        assert stats["due"] == 2


class TestCore:
    def test_writes_lines_with_convention_and_stamps(self, task_mod, monkeypatch):
        desc = (
            "00:00 Intro\n"
            "03:00 Artist A - Title A\n"
            "06:00 Artist B - ID\n"
            "09:00 Artist C - Title C\n"
            "12:00 Artist D - Title D\n"
            "15:00 Artist E - Title E\n"
        )
        _install_client(monkeypatch, snippets={"VID1": desc})
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)

        assert stats["checked"] == 1
        assert stats["with_tracklist"] == 1
        assert stats["written"] == 1
        assert stats["replaced"] == 0
        row = snap[1]
        assert row["checked"] is not None
        assert row["source"] == "community"
        assert row["completion"] == 0.0
        tracks = row["tracks"]
        assert [t[0] for t in tracks] == list(range(1, len(tracks) + 1))
        assert tracks[0][1:5] == (None, "Intro", False, 0)
        assert tracks[1][1:5] == ("Artist A", "Title A", False, 180_000)
        assert tracks[2][1:4] == ("Artist B", "ID", True)
        assert all(t[5] is None and t[6] is None for t in tracks)

    def test_comment_tracklist_used_when_description_has_none(
        self, task_mod, monkeypatch
    ):
        _install_client(
            monkeypatch,
            snippets={"VID1": "great set"},
            comments={"VID1": [{"text": _desc(6), "published_at": None}]},
        )
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)
        assert stats["written"] == 1
        assert len(snap[1]["tracks"]) == 6

    def test_no_tracklist_still_stamped(self, task_mod, monkeypatch):
        _install_client(
            monkeypatch,
            snippets={"VID1": "no list here"},
            comments={"VID1": (None, "403:commentsDisabled")},
        )
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)
        assert stats["checked"] == 1
        assert stats["comments_unavailable"] == 1
        assert stats["with_tracklist"] == 0
        assert stats["errors"] == 0
        assert snap[1]["checked"] is not None
        assert snap[1]["tracks"] == []
        assert snap[1]["source"] is None

    def test_unavailable_video_stamped_without_comment_call(
        self, task_mod, monkeypatch
    ):
        calls = _install_client(monkeypatch, snippets={})
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)
        assert stats["videos_unavailable"] == 1
        assert calls["comments"] == []
        assert snap[1]["checked"] is not None

    def test_equal_list_does_not_replace(self, task_mod, monkeypatch):
        _install_client(monkeypatch, snippets={"VID1": _desc(5, prefix="New")})

        def seed(s):
            # Read at +1, the +2 deadline (06-19) is due now.
            _add_set(s, 1, tracklist_source="community",
                     checked_at=datetime.datetime(2026, 6, 18, 2, 30, tzinfo=UTC),
                     played_date=D(2026, 6, 17))
            for i in range(1, 6):
                _add_track(s, 1, i, artist=f"Old {i}", title="T")

        stats, snap = _run_core(seed, _read_sets)
        assert stats["checked"] == 1
        assert stats["unchanged"] == 1
        assert stats["written"] == 0
        assert snap[1]["tracks"][0][1] == "Old 1"
        assert snap[1]["checked"] is not None

    def test_better_list_replaces_community_one(self, task_mod, monkeypatch):
        _install_client(monkeypatch, snippets={"VID1": _desc(7, prefix="New")})

        def seed(s):
            _add_set(s, 1, tracklist_source="community",
                     checked_at=datetime.datetime(2026, 6, 17, 2, 30, tzinfo=UTC),
                     played_date=D(2026, 6, 17))
            for i in range(1, 6):
                _add_track(s, 1, i, artist=f"Old {i}")

        stats, snap = _run_core(seed, _read_sets)
        assert stats["written"] == 1
        assert stats["replaced"] == 1
        assert len(snap[1]["tracks"]) == 7
        assert snap[1]["tracks"][0][1] == "New 0"

    def test_non_community_lines_are_protected(self, task_mod, monkeypatch):
        _install_client(monkeypatch, snippets={"VID1": _desc(10)})

        def seed(s):
            _add_set(s, 1)  # tracklist_source NULL
            _add_track(s, 1, 1, artist="Kept", title="Kept")

        stats, snap = _run_core(seed, _read_sets)
        assert stats["protected"] == 1
        assert stats["written"] == 0
        assert snap[1]["tracks"] == [(1, "Kept", "Kept", False, None, None, None)]
        assert snap[1]["source"] is None
        assert snap[1]["checked"] is not None

    def test_quota_stop_keeps_processed_and_leaves_rest_unstamped(
        self, task_mod, monkeypatch
    ):
        _install_client(
            monkeypatch,
            snippets={"VID1": "x", "VID2": "x", "VID3": "x"},
            comments={"VID2": yt.YouTubeQuotaError(403, "quotaExceeded", "c")},
        )

        def seed(s):
            # Played dates order the reading: 1 (newest), 2, 3.
            _add_set(s, 1, played_date=D(2026, 6, 19))
            _add_set(s, 2, played_date=D(2026, 6, 18))
            _add_set(s, 3, played_date=D(2026, 6, 17))

        stats, snap = _run_core(seed, _read_sets)
        assert stats["quota_stop"] is True
        assert stats["checked"] == 1
        assert snap[1]["checked"] is not None
        assert snap[2]["checked"] is None
        assert snap[3]["checked"] is None

    def test_quota_stop_on_snippets_stamps_nothing(self, task_mod, monkeypatch):
        _install_client(
            monkeypatch,
            snippets=yt.YouTubeQuotaError(403, "quotaExceeded", "videos.list"),
        )
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)
        assert stats["quota_stop"] is True
        assert stats["checked"] == 0
        assert snap[1]["checked"] is None

    def test_snippets_outage_skips_batch_unstamped(self, task_mod, monkeypatch):
        _install_client(monkeypatch, snippets=yt.YouTubeHTTPError(500, "videos.list"))
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)
        assert stats["errors"] == 1
        assert stats["quota_stop"] is False
        assert snap[1]["checked"] is None

    def test_rebuilds_virtual_parent(self, task_mod, monkeypatch):
        _install_client(monkeypatch, snippets={"VID21": _desc(6)})

        def seed(s):
            _add_set(s, 20, source="virtual", is_virtual=True)
            _add_set(s, 21, parent_set_id=20)

        stats, snap = _run_core(seed, _read_sets)
        assert stats["written"] == 1
        assert len(snap[21]["tracks"]) == 6
        assert len(snap[20]["tracks"]) == 6
        assert snap[20]["source"] == "community"

    def test_no_key_is_noop(self, task_mod, monkeypatch):
        calls = _install_client(monkeypatch, snippets={"VID1": _desc(6)})
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets, api_key="")
        assert calls == {"snippets": [], "comments": []}
        assert stats["checked"] == 0
        assert snap[1]["checked"] is None

    def test_cap_and_order(self, task_mod, monkeypatch):
        calls = _install_client(monkeypatch, snippets={})

        def seed(s):
            _add_set(s, 1, played_date=D(2026, 6, 1))
            _add_set(s, 2, played_date=D(2026, 6, 19),
                     checked_at=datetime.datetime(2026, 6, 19, 2, 30, tzinfo=UTC))
            _add_set(s, 3, played_date=D(2026, 6, 10))
            _add_set(s, 4, played_date=D(2026, 6, 18),
                     checked_at=datetime.datetime(2026, 6, 18, 2, 30, tzinfo=UTC))

        stats, _ = _run_core(seed, lambda s: None, max_videos=3)
        # Set 2 (read at +0, +2 not reached) is not due; never-read first.
        assert stats["due"] == 3
        assert calls["snippets"] == [["VID3", "VID1", "VID4"]]

    def test_deadline_stops_before_batch(self, task_mod, monkeypatch):
        calls = _install_client(monkeypatch, snippets={})
        stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets, deadline=0.0)
        assert stats["deadline_hit"] is True
        assert calls["snippets"] == []
        assert snap[1]["checked"] is None

    def test_errors_never_log_the_key(self, task_mod, monkeypatch, caplog):
        _install_client(
            monkeypatch,
            snippets={"VID1": "x"},
            comments={"VID1": RuntimeError(f"boom key={SECRET}")},
        )
        with caplog.at_level(logging.DEBUG):
            stats, snap = _run_core(lambda s: _add_set(s, 1), _read_sets)
        assert stats["errors"] == 1
        assert snap[1]["checked"] is None
        assert SECRET not in caplog.text
        assert all(r.exc_info is None for r in caplog.records)


class TestChannelExternalId:
    """C14.d / L1: the snippet's channel id is recorded, without extra calls."""

    @staticmethod
    def _read(session):
        from models import DJSet

        return {
            s.id: s.channel_external_id
            for s in session.query(DJSet).order_by(DJSet.id)
        }

    def test_filled_from_snippet_when_missing(self, task_mod, monkeypatch):
        calls = _install_client(monkeypatch, snippets={"VID1": "no list here"})
        _stats, snap = _run_core(lambda s: _add_set(s, 1), self._read)
        assert snap[1] == "UC"  # the mocked snippet's channel_id
        assert len(calls["snippets"]) == 1  # no extra API call

    def test_existing_value_not_overwritten(self, task_mod, monkeypatch):
        from models import DJSet

        _install_client(monkeypatch, snippets={"VID1": "no list here"})

        def seed(s):
            _add_set(s, 1)
            s.get(DJSet, 1).channel_external_id = "UCkeep"

        _stats, snap = _run_core(seed, self._read)
        assert snap[1] == "UCkeep"

    def test_unavailable_video_leaves_it_null(self, task_mod, monkeypatch):
        _install_client(monkeypatch, snippets={})
        _stats, snap = _run_core(lambda s: _add_set(s, 1), self._read)
        assert snap[1] is None
