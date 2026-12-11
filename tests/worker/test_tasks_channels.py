"""Tests for the C14.b auto-link task (workers/tasks/channels).

Two session types, same conventions as test_tasks_youtube.py:

  * the single-instance Redis lock in the task WRAPPER (SET NX EX + conditional
    release) — driven with a celery/redis sys.modules mock harness (celery is not
    installed in the test env), ``_run_autolink_official_channels`` stubbed;
  * the async CORE ``_autolink_channels`` — driven end-to-end over an OWN in-memory
    aiosqlite engine (StaticPool) via ``asyncio.run``, with the Deezer-id resolver
    (:func:`workers.artist_channel_resolve.resolve_channel_by_deezer_id`) STUBBED
    and a dict-backed fake Redis, so we exercise cohort selection + idempotent
    channel upsert + the per-run cap + the Redis dedup against a real DB.

The clock for the AV9 deadline test is faked by replacing the task module's
``time`` attribute (never the global — asyncio's loop reads ``time.monotonic``
internally and would consume the fake sequence; the AV9 pitfall). Parallel-safe:
each test builds its own engine; no shared module state is mutated beyond
monkeypatch (auto-restored).
"""
import asyncio
import os
import sys
from unittest.mock import MagicMock

import pytest

# Make the workers package importable (same pattern as test_tasks_youtube).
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


# _run_autolink_official_channels does `from celery.exceptions import
# SoftTimeLimitExceeded` and uses it in an `except` — needs a real Exception
# subclass, not a MagicMock attribute (same technique as test_tasks_youtube).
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
def channels_task(monkeypatch):
    """Import the real task module with celery mocked (fresh workers.tasks init)."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.tasks.channels as channels_task

    return channels_task


# ── Task wrapper: single-instance Redis lock ──────────────────────────────────


@pytest.fixture
def lock_redis(monkeypatch):
    """Controllable redis client; defaults acquire + cleanly release the lock."""
    client = MagicMock()
    client.set.return_value = True
    client.get.return_value = "task-al"
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def lock_self():
    task_self = MagicMock()
    task_self.request.id = "task-al"
    return task_self


class TestAutolinkChannelsLock:
    """Same SET NX EX + conditional-release pattern as the other crawl tasks."""

    def test_skips_when_lock_held(
        self, channels_task, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock()
        monkeypatch.setattr(channels_task, "_run_autolink_official_channels", run)
        lock_redis.set.return_value = False  # nx=True: lock already held
        lock_redis.get.return_value = "task-other"

        result = channels_task.autolink_official_channels(lock_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()
        lock_redis.delete.assert_not_called()

    def test_acquires_runs_and_releases(
        self, channels_task, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock(return_value={"created": 3})
        monkeypatch.setattr(channels_task, "_run_autolink_official_channels", run)
        lock_redis.set.return_value = True
        lock_redis.get.return_value = "task-al"  # still owns the lock

        result = channels_task.autolink_official_channels(lock_self)

        assert result == {"created": 3}
        run.assert_called_once_with(lock_self)
        _, kwargs = lock_redis.set.call_args
        assert kwargs.get("nx") is True
        assert kwargs.get("ex") == channels_task.CHANNEL_AUTOLINK_LOCK_TTL
        lock_redis.delete.assert_called_once_with("lock:autolink_official_channels")

    def test_does_not_release_lock_it_no_longer_owns(
        self, channels_task, lock_redis, lock_self, monkeypatch
    ):
        run = MagicMock(return_value={})
        monkeypatch.setattr(channels_task, "_run_autolink_official_channels", run)
        lock_redis.set.return_value = True
        lock_redis.get.return_value = "task-newer"  # someone else owns it now

        channels_task.autolink_official_channels(lock_self)

        lock_redis.delete.assert_not_called()

    def test_lock_ttl_strictly_covers_time_limit(self, channels_task):
        # The TTL must exceed the hard time_limit so the lock can't expire mid-run;
        # both must reference the shared module constants (one source of truth).
        assert (
            channels_task.CHANNEL_AUTOLINK_LOCK_TTL
            > channels_task.CHANNEL_AUTOLINK_TIME_LIMIT
        )
        assert (
            channels_task.autolink_official_channels.soft_time_limit
            == channels_task.CHANNEL_AUTOLINK_SOFT_TIME_LIMIT
        )
        assert (
            channels_task.autolink_official_channels.time_limit
            == channels_task.CHANNEL_AUTOLINK_TIME_LIMIT
        )
        # No autoretry (SoftTimeLimitExceeded IS an Exception).
        assert channels_task.autolink_official_channels.autoretry_for == ()
        # Margin leaves an actual working window.
        assert (
            0
            < channels_task.CHANNEL_AUTOLINK_DEADLINE_MARGIN
            < channels_task.CHANNEL_AUTOLINK_SOFT_TIME_LIMIT
        )


# ── Async core: _autolink_channels over an in-memory aiosqlite engine ─────────


class _FakeRedis:
    """Dict-backed sync Redis stand-in (decode_responses semantics: str values)."""

    def __init__(self, preset=None):
        self.store = dict(preset or {})
        self.set_calls = []

    def mget(self, keys):
        return [self.store.get(k) for k in keys]

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        self.set_calls.append((key, value, ex))
        return True


class _FakeClock:
    """Deterministic time.monotonic stand-in (same shape as test_tasks_youtube):
    pops the sequence one call at a time, then keeps returning the last value."""

    def __init__(self, values):
        self._values = list(values)

    def monotonic(self):
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]


class _Sources:
    """Simulated link sources (C14.d L6), installed on their modules.

    ``wd`` = {deezer_id: wikidata entry or [channel ids]}; ``mb`` = {deezer_id or
    mbid: [youtube urls]}; ``discogs`` = {discogs_id: [youtube urls]}; ``info`` =
    {channel_id: {"title", "subscribers"}}; ``refs`` = {(kind, ref): channel_id}
    for the paid handle lookups. ``*_error`` = an exception raised by that source.
    Every call is recorded in ``calls``.
    """

    def __init__(
        self, *, wd=None, mb=None, discogs=None, info=None, refs=None,
        wd_error=None, mb_error=None, info_error=None, refs_error=None,
        wd_calls=None, fill_units=0,
    ):
        self.wd = wd or {}
        self.mb = mb or {}
        self.discogs = discogs or {}
        self.info = info or {}
        self.refs = refs or {}
        self.wd_error = wd_error
        self.mb_error = mb_error
        self.info_error = info_error
        self.refs_error = refs_error
        self.fill_units = fill_units
        self.wd_calls = wd_calls if wd_calls is not None else []
        self.calls = {"mb": [], "discogs": [], "info": [], "refs": [], "fill": []}

    def install(self, monkeypatch):
        import workers.artist_channel_resolve as acr
        import workers.channel_set_evidence as cse
        import workers.youtube as yt

        src = self

        async def _wd(ids, *, client, **_):
            src.wd_calls.append(list(ids))
            if src.wd_error:
                raise src.wd_error
            out = {}
            for d in ids:
                entry = src.wd.get(d)
                if entry is None:
                    continue
                if isinstance(entry, list):
                    entry = {"youtube_ids": entry}
                out[d] = {
                    "youtube_ids": list(entry.get("youtube_ids") or []),
                    "mbid": entry.get("mbid"),
                    "discogs_id": entry.get("discogs_id"),
                    "soundcloud": None,
                }
            return out

        def _mb_result(key):
            if src.mb_error:
                raise src.mb_error
            urls = src.mb.get(key)
            if urls is None:
                return None
            return {
                "mbid": key, "youtube_urls": list(urls), "discogs_ids": [],
                "soundcloud_urls": [],
            }

        async def _mb_by_deezer(deezer_id, *, client, **_):
            src.calls["mb"].append(("deezer", deezer_id))
            return _mb_result(deezer_id)

        async def _mb_by_mbid(mbid, *, client, **_):
            src.calls["mb"].append(("mbid", mbid))
            return _mb_result(mbid)

        async def _discogs(discogs_id, *, client, token, **_):
            src.calls["discogs"].append(discogs_id)
            return src.discogs.get(discogs_id)

        async def _info(client, ids, api_key):
            src.calls["info"].append(list(ids))
            if src.info_error:
                raise src.info_error
            return {i: dict(src.info[i]) for i in ids if i in src.info}

        async def _refs(client, refs, api_key):
            src.calls["refs"].append(list(refs))
            if src.refs_error:
                raise src.refs_error
            mapping, units = {}, 0
            for kind, ref in refs:
                if kind == "channel_id":
                    mapping[(kind, ref)] = ref
                    continue
                units += 1
                if (kind, ref) in src.refs:
                    mapping[(kind, ref)] = src.refs[(kind, ref)]
            return mapping, units

        async def _fill(session_factory, client, api_key, *, max_units, deadline, **_):
            src.calls["fill"].append(max_units)
            units = min(src.fill_units, max_units)
            return {
                "units": units, "filled": 0, "missing": 0, "quota_stopped": False,
                "errors": 0, "deadline_hit": False,
            }

        monkeypatch.setattr(acr, "wikidata_links_by_deezer_ids", _wd)
        monkeypatch.setattr(acr, "musicbrainz_links_by_deezer_id", _mb_by_deezer)
        monkeypatch.setattr(acr, "musicbrainz_links_by_mbid", _mb_by_mbid)
        monkeypatch.setattr(acr, "discogs_links", _discogs)
        monkeypatch.setattr(yt, "fetch_channels_info", _info)
        monkeypatch.setattr(yt, "resolve_channel_refs", _refs)
        monkeypatch.setattr(cse, "fill_set_channel_ids", _fill)


def _make_resolve(hit_map, *, calls=None):
    """Wikidata-only sources: every deezer id of ``hit_map`` ({deezer_id:
    (channel_id, title)}) carries ONE P2397, whose channel is known to
    channels.list (title, 1000 subscribers) — the official, uncontested case."""
    return _Sources(
        wd={d: [cid] for d, (cid, _t) in hit_map.items()},
        info={
            cid: {"title": t, "subscribers": 1000, "video_count": 10}
            for cid, t in hit_map.values()
        },
        wd_calls=calls,
    )


def _seed_artist(session, *, aid, name, deezer_id):
    from models import Artist

    session.add(
        Artist(id=aid, name=name, normalized_name=name.lower(), deezer_id=deezer_id)
    )


def _seed_cohort(session, *, aid, tier=1, excluded=False):
    from models import ArtistCohort

    session.add(ArtistCohort(artist_id=aid, tier=tier, excluded=excluded))


def _seed_channel(
    session, *, external_id, name="Existing", artist_id=None, watched=True,
    excluded=False, signals=None, cid=None,
):
    from models import Channel

    session.add(
        Channel(
            id=cid,
            platform="youtube",
            external_id=external_id,
            name=name,
            artist_id=artist_id,
            watched=watched,
            excluded=excluded,
            signals=signals,
        )
    )


def _run_core(
    monkeypatch,
    *,
    seed_fn,
    read_fn,
    resolve_stub,
    fake_redis,
    api_key="KEY",
    deadline=float("inf"),
    max_per_run=200,
    max_watched_per_run=100,
    fake_clock=None,
    mode="live",
    yt_units_per_run=500,
    fill_max_units=200,
    discogs_token="",
):
    """Own in-memory aiosqlite engine (StaticPool → one shared conn), schema
    created, ``seed_fn(session)`` seeded, ``_autolink_channels`` run against it with
    the resolver stubbed + a fake Redis, then ``read_fn(session)`` snapshotted — ALL
    under a SINGLE event loop (the StaticPool aiosqlite connection is bound to its
    creating loop). Returns ``{"stats", "snapshot"}`` (mirrors test_tasks_youtube)."""
    import workers.tasks.channels as channels_task
    from database import Base
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    resolve_stub.install(monkeypatch)
    if fake_clock is not None:
        monkeypatch.setattr(channels_task, "time", fake_clock)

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

        stats = await channels_task._autolink_channels(
            factory,
            fake_redis,
            object(),
            object(),
            api_key=api_key,
            deadline=deadline,
            max_per_run=max_per_run,
            max_watched_per_run=max_watched_per_run,
            mode=mode,
            yt_units_per_run=yt_units_per_run,
            fill_max_units=fill_max_units,
            discogs_token=discogs_token,
        )

        async with factory() as db:
            snapshot = await db.run_sync(read_fn)

        await engine.dispose()
        return {"stats": stats, "snapshot": snapshot}

    return asyncio.run(_go())


def _dedup_key(artist_id):
    return f"yt:chanlink:v1:{artist_id}"


class TestAutolinkChannelsCore:
    def test_creates_channels_for_hits(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="Peggy Gou", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_artist(session, aid=2, name="Adam Beyer", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=2)

        def _read(session):
            from models import Channel

            rows = session.query(Channel).order_by(Channel.artist_id).all()
            return [
                {
                    "external_id": r.external_id,
                    "artist_id": r.artist_id,
                    "watched": r.watched,
                    "channel_type": r.channel_type,
                    "name": r.name,
                    "signals": r.signals,
                }
                for r in rows
            ]

        fake_redis = _FakeRedis()
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve(
                {"d1": ("UC1", "Peggy Gou"), "d2": ("UC2", "Adam Beyer")}
            ),
            fake_redis=fake_redis,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["candidates"] == 2
        assert stats["skipped_dedup"] == 0
        assert stats["processed"] == 2
        assert stats["decisions"] == {"official": 2}
        assert stats["links_created"] == 2
        assert {r["external_id"] for r in snap} == {"UC1", "UC2"}
        for r in snap:
            assert r["channel_type"] == "artist"
            # C14.d L6: signals.method = the decision reason.
            assert r["signals"]["method"] == "official"
            assert r["signals"]["auto_managed"] is True
        # C14.d: linking != watching — only the T1 artist's channel is watched.
        by_ext = {r["external_id"]: r for r in snap}
        assert by_ext["UC1"]["watched"] is True
        assert by_ext["UC2"]["watched"] is False
        assert stats["created_watched"] == 1
        # Both decisions were cached for dedup (per ARTIST, value = reason).
        assert fake_redis.get(_dedup_key(1)) == "official"
        assert fake_redis.get(_dedup_key(2)) == "official"

    def test_filters_ineligible_candidates(self, channels_task, monkeypatch):
        # C14.d L6 worklist: excluded cohort rows and outsiders without a set are
        # filtered; an artist without a usable deezer_id stays (sets evidence
        # only, never queried against Wikidata); an already-linked artist stays
        # (a replacement may be proposed).
        resolve_calls = []

        def _seed(session):
            # Eligible.
            _seed_artist(session, aid=10, name="Ok", deezer_id="ok")
            _seed_cohort(session, aid=10, tier=1)
            # Excluded cohort row → filtered.
            _seed_artist(session, aid=11, name="Excl", deezer_id="ex")
            _seed_cohort(session, aid=11, tier=1, excluded=True)
            # No deezer_id → candidate, but not sent to Wikidata.
            _seed_artist(session, aid=12, name="NoDz", deezer_id=None)
            _seed_cohort(session, aid=12, tier=1)
            # NOT_FOUND sentinel → same.
            _seed_artist(session, aid=13, name="NF", deezer_id="NOT_FOUND")
            _seed_cohort(session, aid=13, tier=1)
            # Already linked to a channel no source knows → replacement proposed.
            _seed_artist(session, aid=14, name="Cur", deezer_id="cur")
            _seed_cohort(session, aid=14, tier=1)
            _seed_channel(session, external_id="UCcur", artist_id=14)
            # Not in the cohort and no DJ set → filtered.
            _seed_artist(session, aid=15, name="Outsider", deezer_id="out")

        def _read(session):
            from models import Channel, ChannelLinkProposal

            new = (
                session.query(Channel)
                .filter(Channel.external_id != "UCcur")
                .all()
            )
            props = session.query(ChannelLinkProposal).all()
            return {
                "new_ext": sorted(r.external_id for r in new),
                "props": [
                    (p.subject_key, p.proposal_kind, p.proposed_external_id,
                     p.decision, p.reason)
                    for p in props
                ],
            }

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve(
                {
                    "ok": ("UCok", "Ok"),
                    "ex": ("UCex", "Excl"),
                    "cur": ("UCcur2", "Cur"),
                    "out": ("UCout", "Outsider"),
                },
                calls=resolve_calls,
            ),
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["candidates"] == 4  # 10, 12, 13, 14
        assert stats["links_created"] == 1
        assert snap["new_ext"] == ["UCok"]
        # Only the usable deezer ids were sent to Wikidata (one grouped call).
        assert resolve_calls == [["ok", "cur"]]
        assert stats["decisions"] == {
            "official": 1, "no_evidence": 2, "existing_disagrees": 1,
        }
        assert snap["props"] == [
            ("artist:14", "replace", "UCcur2", "review", "existing_disagrees")
        ]

    def test_cap_limits_created_and_leaves_overflow_untried(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_artist(session, aid=2, name="A2", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=1)

        def _read(session):
            from models import Channel

            return sorted(r.external_id for r in session.query(Channel).all())

        fake_redis = _FakeRedis()
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve(
                {"d1": ("UC1", "A1"), "d2": ("UC2", "A2")}
            ),
            fake_redis=fake_redis,
            max_per_run=1,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["links_created"] == 1
        assert stats["cap_deferred"] == 1
        assert snap == ["UC1"]  # the first (lower-id) artist wins the single slot
        # The overflow decision is left un-marked so a later run links it.
        assert fake_redis.get(_dedup_key(1)) is not None
        assert fake_redis.get(_dedup_key(2)) is None

    def test_max_per_run_zero_is_noop(self, channels_task, monkeypatch):
        resolve_calls = []

        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        def _read(session):
            from models import Channel

            return session.query(Channel).count()

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}, calls=resolve_calls),
            fake_redis=_FakeRedis(),
            max_per_run=0,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["candidates"] == 0
        assert stats["processed"] == 0
        assert stats["links_created"] == 0
        assert stats["proposals_created"] == 0
        assert stats["yt_units"] == 0
        assert stats["deadline_hit"] is False
        assert snap == 0
        assert resolve_calls == []  # early no-op: nothing even loaded/resolved

    def test_dedup_skips_already_tried(self, channels_task, monkeypatch):
        resolve_calls = []

        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        def _read(session):
            from models import Channel

            return session.query(Channel).count()

        # d1 already has a dedup key (a prior miss) → skipped before any query.
        fake_redis = _FakeRedis(preset={_dedup_key(1): "no_evidence"})
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}, calls=resolve_calls),
            fake_redis=fake_redis,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["candidates"] == 1
        assert stats["skipped_dedup"] == 1
        assert stats["links_created"] == 0
        assert snap == 0
        assert resolve_calls == []  # the already-decided artist is never re-queried

    def test_miss_is_cached(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        def _read(session):
            from models import Channel

            return session.query(Channel).count()

        fake_redis = _FakeRedis()
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve({}),  # a miss (no hit returned)
            fake_redis=fake_redis,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["decisions"] == {"no_evidence": 1}
        assert stats["links_created"] == 0
        assert snap == 0
        # The definitive miss is cached so the sources are not re-queried nightly.
        assert fake_redis.get(_dedup_key(1)) == "no_evidence"

    def test_idempotent_existing_channel_links_artist(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            # A channel row for the resolved id already exists, unlinked + unwatched.
            _seed_channel(
                session, external_id="UC1", name="Pre", artist_id=None,
                watched=False,
            )

        def _read(session):
            from models import Channel

            rows = session.query(Channel).all()
            r = rows[0]
            return {
                "count": len(rows),
                "artist_id": r.artist_id,
                "watched": r.watched,
                "name": r.name,
            }

        fake_redis = _FakeRedis()
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}),
            fake_redis=fake_redis,
        )
        stats, snap = out["stats"], out["snapshot"]

        # No NEW row (created stays 0), the existing row gets the artist backlink.
        # C14.d: a NON-auto-managed row (no signals) is no longer force-watched.
        assert stats["decisions"] == {"official": 1}
        assert stats["links_created"] == 0
        assert snap["count"] == 1
        assert snap["artist_id"] == 1
        assert snap["watched"] is False
        assert snap["name"] == "Pre"  # existing name untouched
        assert fake_redis.get(_dedup_key(1)) == "official"

    def test_deadline_stops_before_first_batch(self, channels_task, monkeypatch):
        resolve_calls = []

        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        def _read(session):
            from models import Channel

            return session.query(Channel).count()

        # Deadline passed by the caller (100.0); the loop's first check reads 1e9
        # (>= 100 → break). Fake ONLY the module's `time` (never the global — the
        # event loop reads time.monotonic internally; AV9 pitfall).
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}, calls=resolve_calls),
            fake_redis=_FakeRedis(),
            deadline=100.0,
            fake_clock=_FakeClock([10**9]),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["deadline_hit"] is True
        assert stats["links_created"] == 0
        assert snap == 0
        assert resolve_calls == []  # broke before issuing any query


class TestAutolinkBackfillDispatch:
    """A created channel must also get its historical backfill (RSS = ~15 uploads)."""

    @staticmethod
    def _seed_two(session):
        _seed_artist(session, aid=1, name="A1", deezer_id="d1")
        _seed_cohort(session, aid=1)
        _seed_artist(session, aid=2, name="A2", deezer_id="d2")
        _seed_cohort(session, aid=2)

    @staticmethod
    def _read_ids(session):
        from models import Channel

        return sorted(r.id for r in session.query(Channel).all())

    def test_created_channels_get_a_staggered_backfill(
        self, channels_task, monkeypatch
    ):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)
        monkeypatch.setattr(channels_task, "CHANNEL_AUTOLINK_BACKFILL_STAGGER", 30)

        out = _run_core(
            monkeypatch,
            seed_fn=self._seed_two,
            read_fn=self._read_ids,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1"), "d2": ("UC2", "A2")}),
            fake_redis=_FakeRedis(),
        )
        stats, ids = out["stats"], out["snapshot"]

        assert stats["backfills_dispatched"] == 2
        calls = celery.send_task.call_args_list
        assert [c.args[0] for c in calls] == [
            "workers.tasks.backfill_youtube_channel"
        ] * 2
        assert [c.kwargs["args"] for c in calls] == [[ids[0]], [ids[1]]]
        assert [c.kwargs["countdown"] for c in calls] == [0, 30]

    def test_stagger_continues_across_batches(self, channels_task, monkeypatch):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)
        monkeypatch.setattr(channels_task, "CHANNEL_AUTOLINK_BATCH", 1)
        monkeypatch.setattr(channels_task, "CHANNEL_AUTOLINK_BACKFILL_STAGGER", 30)

        _run_core(
            monkeypatch,
            seed_fn=self._seed_two,
            read_fn=self._read_ids,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1"), "d2": ("UC2", "A2")}),
            fake_redis=_FakeRedis(),
        )

        countdowns = [c.kwargs["countdown"] for c in celery.send_task.call_args_list]
        assert countdowns == [0, 30]

    def test_existing_channel_is_not_backfilled(self, channels_task, monkeypatch):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1)
            _seed_channel(session, external_id="UC1", artist_id=None)

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=self._read_ids,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}),
            fake_redis=_FakeRedis(),
        )

        assert out["stats"]["decisions"] == {"official": 1}
        assert out["stats"]["backfills_dispatched"] == 0
        celery.send_task.assert_not_called()

    def test_dispatch_failure_does_not_fail_the_run(self, channels_task, monkeypatch):
        celery = MagicMock()
        celery.send_task.side_effect = ConnectionError("broker down")
        monkeypatch.setattr(channels_task, "celery_app", celery)

        out = _run_core(
            monkeypatch,
            seed_fn=self._seed_two,
            read_fn=self._read_ids,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1"), "d2": ("UC2", "A2")}),
            fake_redis=_FakeRedis(),
        )

        assert out["stats"]["links_created"] == 2  # committed anyway
        assert len(out["snapshot"]) == 2
        assert out["stats"]["backfills_dispatched"] == 0


# ── C14.d L2: linking ≠ watching ─────────────────────────────────────────────


def _read_channels(session):
    from models import Channel

    return {
        r.external_id: {
            "id": r.id,
            "watched": r.watched,
            "excluded": r.excluded,
            "artist_id": r.artist_id,
            "signals": dict(r.signals or {}),
        }
        for r in session.query(Channel).all()
    }


class TestAutolinkWatchPolicy:
    def test_t1_watched_with_backfill_t2_linked_only(
        self, channels_task, monkeypatch
    ):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            _seed_artist(session, aid=1, name="T1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_artist(session, aid=2, name="T2", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=2)

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve({"d1": ("UC1", "T1"), "d2": ("UC2", "T2")}),
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["links_created"] == 2
        assert stats["created_watched"] == 1
        assert stats["backfills_dispatched"] == 1
        assert snap["UC1"]["watched"] is True
        assert snap["UC1"]["signals"].get("backfill_dispatched_at")
        assert snap["UC2"]["watched"] is False
        assert "backfill_dispatched_at" not in snap["UC2"]["signals"]
        assert snap["UC2"]["signals"]["auto_managed"] is True
        assert [c.kwargs["args"] for c in celery.send_task.call_args_list] == [
            [snap["UC1"]["id"]]
        ]

    def test_watched_cap_creates_unwatched_without_backfill(
        self, channels_task, monkeypatch
    ):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            for aid in (1, 2, 3):
                _seed_artist(session, aid=aid, name=f"A{aid}", deezer_id=f"d{aid}")
                _seed_cohort(session, aid=aid, tier=1)

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve(
                {"d1": ("UC1", "A1"), "d2": ("UC2", "A2"), "d3": ("UC3", "A3")}
            ),
            fake_redis=_FakeRedis(),
            max_watched_per_run=1,
        )
        stats, snap = out["stats"], out["snapshot"]

        # All three are LINKED (the link cap is not the watched cap)...
        assert stats["links_created"] == 3
        # ...but only one is watched + backfilled; the others wait for the sync.
        assert stats["created_watched"] == 1
        assert stats["backfills_dispatched"] == 1
        assert stats["watch_deferred"] == 2
        assert snap["UC1"]["watched"] is True
        assert snap["UC2"]["watched"] is False
        assert snap["UC3"]["watched"] is False
        assert "backfill_dispatched_at" not in snap["UC2"]["signals"]
        assert celery.send_task.call_count == 1

    def test_sync_promotes_with_backfill_and_demotes(
        self, channels_task, monkeypatch
    ):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            # Promoted: T1 now, auto-managed, unwatched, never backfilled.
            _seed_artist(session, aid=1, name="Up", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_channel(
                session, cid=11, external_id="UCup", artist_id=1, watched=False,
                signals={"method": "wikidata_deezer", "auto_managed": True},
            )
            # Demoted: T2 now, auto-managed, watched.
            _seed_artist(session, aid=2, name="Down", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=2)
            _seed_channel(
                session, cid=12, external_id="UCdown", artist_id=2, watched=True,
                signals={"auto_managed": True},
            )
            # Demoted: out of the cohort, LEGACY row (method tag only).
            _seed_artist(session, aid=3, name="Gone", deezer_id="d3")
            _seed_channel(
                session, cid=13, external_id="UCgone", artist_id=3, watched=True,
                signals={"method": "wikidata_deezer", "confidence": "high"},
            )
            # Promoted WITHOUT a new backfill (already dispatched once).
            _seed_artist(session, aid=4, name="Back", deezer_id="d4")
            _seed_cohort(session, aid=4, tier=1)
            _seed_channel(
                session, cid=14, external_id="UCback", artist_id=4, watched=False,
                signals={
                    "auto_managed": True,
                    "backfill_dispatched_at": "2026-01-01T00:00:00+00:00",
                },
            )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve({}),
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["watch_promoted"] == 2
        assert stats["watch_demoted"] == 2
        assert stats["backfills_dispatched"] == 1
        assert snap["UCup"]["watched"] is True
        assert snap["UCup"]["signals"].get("backfill_dispatched_at")
        assert snap["UCdown"]["watched"] is False
        assert snap["UCgone"]["watched"] is False
        assert snap["UCback"]["watched"] is True
        assert (
            snap["UCback"]["signals"]["backfill_dispatched_at"]
            == "2026-01-01T00:00:00+00:00"
        )
        assert [c.kwargs["args"] for c in celery.send_task.call_args_list] == [[11]]

    def test_sync_promotion_deferred_when_watched_cap_spent(
        self, channels_task, monkeypatch
    ):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            for aid in (1, 2):
                _seed_artist(session, aid=aid, name=f"A{aid}", deezer_id=f"d{aid}")
                _seed_cohort(session, aid=aid, tier=1)
                _seed_channel(
                    session, cid=10 + aid, external_id=f"UC{aid}", artist_id=aid,
                    watched=False, signals={"auto_managed": True},
                )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve({}),
            fake_redis=_FakeRedis(),
            max_watched_per_run=1,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["watch_promoted"] == 1
        assert stats["watch_deferred"] == 1
        assert snap["UC1"]["watched"] is True
        assert snap["UC2"]["watched"] is False  # a later night promotes it
        assert celery.send_task.call_count == 1

    def test_sync_leaves_manual_excluded_and_unmanaged_rows_alone(
        self, channels_task, monkeypatch
    ):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            _seed_artist(session, aid=1, name="Manual", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=2)
            # Admin toggled watched → frozen even though the tier says no.
            _seed_channel(
                session, external_id="UCmanual", artist_id=1, watched=True,
                signals={"auto_managed": True, "watch_manual": True},
            )
            _seed_artist(session, aid=2, name="Excl", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=1)
            # Excluded → never touched (stays unwatched despite T1).
            _seed_channel(
                session, external_id="UCexcl", artist_id=2, watched=False,
                excluded=True, signals={"auto_managed": True},
            )
            _seed_artist(session, aid=3, name="Admin", deezer_id="d3")
            _seed_cohort(session, aid=3, tier=2)
            # Admin-added (not auto-managed) → watched kept as is.
            _seed_channel(
                session, external_id="UCadmin", artist_id=3, watched=True,
                signals=None,
            )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve({}),
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["watch_promoted"] == 0
        assert stats["watch_demoted"] == 0
        assert snap["UCmanual"]["watched"] is True
        assert snap["UCexcl"]["watched"] is False
        assert snap["UCexcl"]["excluded"] is True
        assert snap["UCadmin"]["watched"] is True
        celery.send_task.assert_not_called()

    def test_existing_excluded_row_untouched_on_hit(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            # The resolved channel exists, unlinked, excluded by an operator.
            _seed_channel(
                session, external_id="UC1", artist_id=None, watched=False,
                excluded=True, signals={"auto_managed": True},
            )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}),
            fake_redis=_FakeRedis(),
        )
        snap = out["snapshot"]

        assert snap["UC1"]["watched"] is False
        assert snap["UC1"]["artist_id"] is None
        assert out["stats"]["backfills_dispatched"] == 0

    def test_kill_switch_skips_the_sync_too(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=2)
            _seed_channel(
                session, external_id="UC1", artist_id=1, watched=True,
                signals={"auto_managed": True},
            )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_channels,
            resolve_stub=_make_resolve({}),
            fake_redis=_FakeRedis(),
            max_per_run=0,
        )

        assert out["stats"]["watch_demoted"] == 0
        assert out["snapshot"]["UC1"]["watched"] is True


# ── C14.d L6: multi-source pipeline (shadow / live, proposals, budgets) ──────


def _seed_set(session, *, sid, artist_id, channel_external_id, channel, video):
    """A reliable YouTube video set credited DJ to ``artist_id``."""
    from models import DJSet, SetArtist

    session.add(
        DJSet(
            id=sid,
            source="youtube",
            external_id=video,
            source_url=f"https://www.youtube.com/watch?v={video}",
            title=f"Set {sid}",
            channel=channel,
            channel_external_id=channel_external_id,
        )
    )
    session.add(SetArtist(set_id=sid, artist_id=artist_id, role="dj"))


def _seed_proposal(session, *, artist_id, external_id, state, decision="review"):
    from models import ChannelLinkProposal

    session.add(
        ChannelLinkProposal(
            subject_kind="artist",
            subject_key=f"artist:{artist_id}",
            artist_id=artist_id,
            proposal_kind="link",
            proposed_external_id=external_id,
            decision=decision,
            reason="old",
            state=state,
        )
    )


def _read_all(session):
    from models import Channel, ChannelLinkProposal

    return {
        "channels": {
            r.external_id: {
                "artist_id": r.artist_id,
                "watched": r.watched,
                "signals": dict(r.signals or {}),
            }
            for r in session.query(Channel).filter(Channel.external_id.isnot(None))
        },
        "proposals": [
            {
                "subject_key": p.subject_key,
                "subject_kind": p.subject_kind,
                "org_name": p.org_name,
                "kind": p.proposal_kind,
                "ext": p.proposed_external_id,
                "name": p.proposed_name,
                "current": p.current_channel_id,
                "decision": p.decision,
                "reason": p.reason,
                "state": p.state,
                "sources": p.sources,
            }
            for p in session.query(ChannelLinkProposal)
            .order_by(ChannelLinkProposal.id)
            .all()
        ],
    }


def _info(*pairs, subs=1000):
    return {
        cid: {"title": t, "subscribers": subs, "video_count": 5} for cid, t in pairs
    }


class TestAutolinkMultiSource:
    def test_shadow_writes_only_proposals(self, channels_task, monkeypatch):
        celery = MagicMock()
        monkeypatch.setattr(channels_task, "celery_app", celery)

        def _seed(session):
            _seed_artist(session, aid=1, name="Peggy Gou", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            # An auto-managed T2 row is still demoted by the sync in shadow.
            _seed_artist(session, aid=2, name="Down", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=2)
            _seed_channel(
                session, external_id="UCdown", artist_id=2, watched=True,
                signals={"auto_managed": True},
            )

        fake_redis = _FakeRedis()
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_make_resolve({"d1": ("UC1", "Peggy Gou")}),
            fake_redis=fake_redis,
            mode="shadow",
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["mode"] == "shadow"
        assert stats["links_created"] == 0
        assert "UC1" not in snap["channels"]  # no channel created
        assert snap["channels"]["UCdown"]["watched"] is False  # the sync ran
        assert stats["watch_demoted"] == 1
        [prop] = snap["proposals"]
        assert prop["subject_key"] == "artist:1"
        assert prop["decision"] == "auto"
        assert prop["reason"] == "official"
        assert prop["state"] == "pending"
        assert prop["ext"] == "UC1"
        assert prop["name"] == "Peggy Gou"
        assert prop["sources"]["wikidata"] == ["UC1"]
        assert prop["sources"]["channels"]["UC1"]["subscribers"] == 1000
        assert stats["proposals_created"] == 1
        assert stats["auto_proposals"] == 1
        # Shadow AUTO: no dedup, so the first live run still links the artist.
        assert fake_redis.get(_dedup_key(1)) is None
        celery.send_task.assert_not_called()

    def test_live_auto_when_wikidata_and_musicbrainz_agree(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=2)

        sources = _Sources(
            wd={"d1": {"youtube_ids": ["UCmain"], "mbid": "mb-1"}},
            mb={"mb-1": ["https://www.youtube.com/@a1music"]},
            refs={("handle", "@a1music"): "UCmain"},
            info=_info(("UCmain", "A1")),
        )
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        # MB read through the Wikidata mbid (no Deezer-URL lookup).
        assert sources.calls["mb"] == [("mbid", "mb-1")]
        assert stats["mb_calls"] == 1
        assert stats["links_created"] == 1
        assert snap["channels"]["UCmain"]["artist_id"] == 1
        assert snap["channels"]["UCmain"]["signals"]["method"] == "official"
        assert snap["proposals"] == []
        # 1 handle lookup + 1 channels.list call.
        assert stats["yt_units"] == 2

    def test_disagreement_becomes_a_review_proposal(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        mb_id = "UCmb000000000000000000x"
        sources = _Sources(
            wd={"d1": ["UCwd"]},
            mb={"d1": [f"https://www.youtube.com/channel/{mb_id}"]},
            info=_info(("UCwd", "A1"), (mb_id, "A1 other")),
        )
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert sources.calls["mb"] == [("deezer", "d1")]
        assert stats["links_created"] == 0
        assert snap["channels"] == {}
        [prop] = snap["proposals"]
        assert (prop["decision"], prop["reason"], prop["kind"]) == (
            "review", "sources_disagree", "link",
        )
        assert prop["sources"]["musicbrainz"] == [mb_id]

    def test_replace_proposed_for_an_existing_vevo_channel(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="Star", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_channel(
                session, cid=50, external_id="UCvevo", name="StarVEVO",
                artist_id=1, watched=False,
            )

        sources = _Sources(
            wd={"d1": ["UCmain"]},
            info=_info(("UCmain", "Star"), ("UCvevo", "StarVEVO")),
        )
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        # The current link is never replaced automatically, even in live.
        assert set(snap["channels"]) == {"UCvevo"}
        assert stats["links_created"] == 0
        [prop] = snap["proposals"]
        assert prop["kind"] == "replace"
        assert prop["decision"] == "review"
        assert prop["reason"] == "existing_topic_vevo"
        assert prop["ext"] == "UCmain"
        assert prop["current"] == 50
        # The existing id was sent to channels.list to read its title.
        assert "UCvevo" in sources.calls["info"][0]

    def test_rejected_never_resurrected_accepted_never_overwritten(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_proposal(session, artist_id=1, external_id="UCx", state="rejected")
            _seed_artist(session, aid=2, name="A2", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=1)
            _seed_proposal(
                session, artist_id=2, external_id="UCy", state="accepted",
                decision="auto",
            )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_make_resolve({"d1": ("UCx", "A1"), "d2": ("UCy", "A2")}),
            fake_redis=_FakeRedis(),
            mode="shadow",
        )
        stats, snap = out["stats"], out["snapshot"]

        by_ext = {p["ext"]: p for p in snap["proposals"]}
        assert len(snap["proposals"]) == 2
        assert by_ext["UCx"]["state"] == "rejected"
        assert by_ext["UCx"]["reason"] == "old"
        assert by_ext["UCy"]["state"] == "accepted"
        assert by_ext["UCy"]["reason"] == "old"
        assert stats["proposals_kept"] == 2
        assert stats["proposals_created"] == 0

    def test_pending_proposal_is_refreshed(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_proposal(session, artist_id=1, external_id="UCx", state="pending")

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_make_resolve({"d1": ("UCx", "A1")}),
            fake_redis=_FakeRedis(),
            mode="shadow",
        )
        [prop] = out["snapshot"]["proposals"]
        assert (prop["state"], prop["decision"], prop["reason"]) == (
            "pending", "auto", "official",
        )
        assert out["stats"]["proposals_updated"] == 1

    def test_source_outage_records_no_dedup(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_artist(session, aid=2, name="A2", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=1)

        fake_redis = _FakeRedis()
        sources = _make_resolve({"d1": ("UC1", "A1"), "d2": ("UC2", "A2")})
        sources.mb_error = RuntimeError("MB down")
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=fake_redis,
        )
        stats, snap = out["stats"], out["snapshot"]

        assert stats["processed"] == 2
        assert stats["source_errors"] == 2
        assert stats["source_failures"] == {"musicbrainz": 2}
        assert stats["decisions"] == {}
        assert snap["channels"] == {} and snap["proposals"] == []
        assert fake_redis.get(_dedup_key(1)) is None
        assert fake_redis.get(_dedup_key(2)) is None

    def test_wikidata_outage_records_no_dedup(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        fake_redis = _FakeRedis()
        sources = _make_resolve({"d1": ("UC1", "A1")})
        sources.wd_error = RuntimeError("SPARQL 503")
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=fake_redis,
        )
        assert out["stats"]["source_failures"] == {"wikidata": 1}
        assert sources.calls["mb"] == []  # a failed artist skips the other sources
        assert fake_redis.get(_dedup_key(1)) is None

    def test_youtube_budget_reached_stops_cleanly(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        fake_redis = _FakeRedis()
        sources = _make_resolve({"d1": ("UC1", "A1")})
        sources.fill_units = 5
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=fake_redis,
            yt_units_per_run=5,
        )
        stats, snap = out["stats"], out["snapshot"]

        # The fill took the whole budget → channels.list cannot be afforded.
        assert sources.calls["fill"] == [5]
        assert stats["yt_units"] == 5
        assert stats["yt_budget_exhausted"] is True
        assert sources.calls["info"] == []
        assert stats["processed"] == 0
        assert snap["channels"] == {} and snap["proposals"] == []
        assert fake_redis.get(_dedup_key(1)) is None

    def test_quota_error_stops_cleanly(self, channels_task, monkeypatch):
        import workers.youtube as yt

        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        fake_redis = _FakeRedis()
        sources = _make_resolve({"d1": ("UC1", "A1")})
        sources.info_error = yt.YouTubeQuotaError(
            403, "quotaExceeded", "channels.list"
        )
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=fake_redis,
        )
        assert out["stats"]["quota_stopped"] is True
        assert out["stats"]["processed"] == 0
        assert fake_redis.get(_dedup_key(1)) is None

    def test_order_t1_then_t2_then_rest(self, channels_task, monkeypatch):
        monkeypatch.setattr(channels_task, "CHANNEL_AUTOLINK_BATCH", 1)
        wd_calls = []

        def _seed(session):
            from models import Artist

            _seed_artist(session, aid=1, name="Two", deezer_id="d-t2")
            _seed_cohort(session, aid=1, tier=2)
            _seed_artist(session, aid=2, name="Rest", deezer_id="d-rest")
            _seed_set(
                session, sid=100, artist_id=2, channel_external_id="UCvenue",
                channel="Venue", video="vid00000001",
            )
            _seed_artist(session, aid=3, name="One", deezer_id="d-t1")
            _seed_cohort(session, aid=3, tier=1)
            # Out of the cohort without a set → never a candidate.
            _seed_artist(session, aid=4, name="Nobody", deezer_id="d-no")
            # Out of the cohort, masked → never a candidate.
            session.add(
                Artist(
                    id=5, name="Masked", normalized_name="masked",
                    deezer_id="d-mask", hidden_reason="farm_fort",
                )
            )
            _seed_set(
                session, sid=101, artist_id=5, channel_external_id="UCvenue",
                channel="Venue", video="vid00000002",
            )

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_Sources(wd_calls=wd_calls),
            fake_redis=_FakeRedis(),
        )
        assert out["stats"]["candidates"] == 3
        assert wd_calls == [["d-t1"], ["d-t2"], ["d-rest"]]

    def test_sets_exact_auto_links_an_artist_without_deezer_id(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="Ben Klock", deezer_id=None)
            _seed_set(
                session, sid=100, artist_id=1, channel_external_id="UCbk",
                channel="Ben Klock", video="vid00000001",
            )

        sources = _Sources(info=_info(("UCbk", "Ben Klock")))
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert sources.wd_calls == []  # no deezer_id → no official source
        assert stats["decisions"] == {"sets_exact": 1}
        chan = snap["channels"]["UCbk"]
        assert chan["artist_id"] == 1
        assert chan["watched"] is False  # « rest » artist: not tier 1
        assert chan["signals"]["method"] == "sets_exact"

    def test_discogs_only_without_official_pick(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_artist(session, aid=2, name="A2", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=1)

        dg_id = "UCdg0000000000000000000"
        sources = _Sources(
            wd={
                "d1": {"youtube_ids": [], "discogs_id": "111"},
                "d2": {"youtube_ids": ["UCoff"], "discogs_id": "222"},
            },
            discogs={"111": [f"https://www.youtube.com/channel/{dg_id}"]},
            info=_info(("UCoff", "A2"), (dg_id, "A1")),
        )
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
            discogs_token="tok",
        )
        stats, snap = out["stats"], out["snapshot"]

        # Discogs only for the artist without an official pick.
        assert sources.calls["discogs"] == ["111"]
        assert stats["discogs_calls"] == 1
        # Discogs alone links automatically in live (operator decision 2026-12-11).
        assert stats["decisions"] == {"discogs_only": 1, "official": 1}
        assert snap["proposals"] == []
        assert "UCoff" in snap["channels"]
        assert dg_id in snap["channels"]

    def test_discogs_skipped_without_token(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        sources = _Sources(wd={"d1": {"youtube_ids": [], "discogs_id": "111"}})
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
        )
        assert sources.calls["discogs"] == []
        assert out["stats"]["decisions"] == {"no_evidence": 1}

    def test_organizer_above_threshold_becomes_a_proposal(
        self, channels_task, monkeypatch
    ):
        import workers.channel_link_rules as rules
        import workers.channel_set_evidence as cse

        seen = {}

        async def _orgs(db, *, min_artists):
            seen["min_artists"] = min_artists
            return [
                {"external_id": "UCbr", "name": "Boiler Room", "n_artists": 40,
                 "n_videos": 90, "dominant_share": 0.9},
                {"external_id": "UCmix", "name": "Mixed", "n_artists": 30,
                 "n_videos": 30, "dominant_share": 0.3},
            ]

        monkeypatch.setattr(cse, "load_organizer_candidates", _orgs)
        out = _run_core(
            monkeypatch,
            seed_fn=lambda session: None,
            read_fn=_read_all,
            resolve_stub=_Sources(),
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert seen["min_artists"] == rules.ORG_MIN_ARTISTS
        assert stats["org_candidates"] == 2
        assert stats["org_proposals"] == 1
        [prop] = snap["proposals"]
        assert prop["subject_kind"] == "organizer"
        assert prop["subject_key"] == "org:boiler room"
        assert prop["org_name"] == "Boiler Room"
        assert (prop["decision"], prop["ext"]) == ("review", "UCbr")
        assert snap["channels"] == {}

    def test_organizers_run_even_when_artist_loop_hits_deadline(
        self, channels_task, monkeypatch
    ):
        """Prod 2026-12-11: the MusicBrainz-paced artist loop always ran to the
        deadline, so an organizer step placed AFTER it never ran. It now runs first."""
        import workers.channel_set_evidence as cse
        import workers.tasks.channels as channels_mod

        order = []

        async def _orgs(db, *, min_artists):
            order.append("organizers")
            return [
                {"external_id": "UCbr", "name": "Boiler Room", "n_artists": 40,
                 "n_videos": 90, "dominant_share": 0.9},
            ]

        async def _artists_eat_the_window(pending, *, stats, **kwargs):
            order.append("artists")
            stats["deadline_hit"] = True

        monkeypatch.setattr(cse, "load_organizer_candidates", _orgs)
        monkeypatch.setattr(channels_mod, "_link_artists", _artists_eat_the_window)
        out = _run_core(
            monkeypatch,
            seed_fn=lambda session: None,
            read_fn=_read_all,
            resolve_stub=_Sources(),
            fake_redis=_FakeRedis(),
        )
        stats, snap = out["stats"], out["snapshot"]

        assert order == ["organizers", "artists"]
        assert stats["deadline_hit"] is True
        assert stats["org_proposals"] == 1
        [prop] = snap["proposals"]
        assert prop["subject_key"] == "org:boiler room"

    def test_no_api_key_skips_decisions_without_dedup(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        fake_redis = _FakeRedis()
        sources = _make_resolve({"d1": ("UC1", "A1")})
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=fake_redis,
            api_key="",
        )
        assert out["stats"]["no_api_key"] is True
        assert sources.wd_calls == []
        assert sources.calls["fill"] == []
        assert fake_redis.get(_dedup_key(1)) is None

    def test_kill_switch_calls_no_source(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        sources = _make_resolve({"d1": ("UC1", "A1")})
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
            max_per_run=0,
            mode="shadow",
        )
        assert sources.wd_calls == [] and sources.calls["fill"] == []
        assert out["snapshot"]["proposals"] == []
        assert out["stats"]["org_candidates"] == 0

    def test_dismissed_artist_is_skipped(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            # « Pas de chaîne » marker (external_id NULL, excluded).
            _seed_channel(
                session, external_id=None, artist_id=1, watched=False,
                excluded=True, signals={"dismiss_kind": "no_channel"},
            )

        sources = _make_resolve({"d1": ("UC1", "A1")})
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=_FakeRedis(),
        )
        assert out["stats"]["candidates"] == 0
        assert sources.wd_calls == []


class TestAutolinkMode:
    def test_mode_defaults_to_shadow(self, channels_task, monkeypatch):
        monkeypatch.delenv("CHANNEL_AUTOLINK_MODE", raising=False)
        assert channels_task._read_mode() == "shadow"
        monkeypatch.setenv("CHANNEL_AUTOLINK_MODE", "LIVE")
        assert channels_task._read_mode() == "live"
        monkeypatch.setenv("CHANNEL_AUTOLINK_MODE", "yes")
        assert channels_task._read_mode() == "shadow"


def _run_core_seq(
    monkeypatch, *, seed_fn, read_fn, resolve_stub, fake_redis, modes, between_fn=None
):
    """Like ``_run_core`` but runs ``_autolink_channels`` once per mode of
    ``modes``, in order, against the SAME database and Redis; ``between_fn(session)``
    (optional, committed) runs between two runs — e.g. an admin decision. Returns
    the list of per-run stats and the final snapshot."""
    import workers.tasks.channels as channels_task
    from database import Base
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    resolve_stub.install(monkeypatch)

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
        all_stats = []
        for i, mode in enumerate(modes):
            if i and between_fn is not None:
                async with factory() as db:
                    await db.run_sync(between_fn)
                    await db.commit()
            all_stats.append(
                await channels_task._autolink_channels(
                    factory,
                    fake_redis,
                    object(),
                    object(),
                    api_key="KEY",
                    deadline=float("inf"),
                    max_per_run=200,
                    max_watched_per_run=100,
                    mode=mode,
                    yt_units_per_run=500,
                    fill_max_units=200,
                    discogs_token="",
                )
            )
        async with factory() as db:
            snapshot = await db.run_sync(read_fn)
        await engine.dispose()
        return all_stats, snapshot

    return asyncio.run(_go())


def _read_proposal_states(session):
    from models import ChannelLinkProposal

    out = _read_all(session)
    out["decided_at"] = {
        (p.subject_key, p.proposed_external_id): p.decided_at
        for p in session.query(ChannelLinkProposal)
    }
    return out


class TestAutolinkShadowToLive:
    def test_shadow_then_live_links_and_accepts_the_proposal(
        self, channels_task, monkeypatch
    ):
        monkeypatch.setattr(channels_task, "celery_app", MagicMock())

        def _seed(session):
            _seed_artist(session, aid=1, name="Peggy Gou", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=2)

        fake_redis = _FakeRedis()
        (shadow, live), snap = _run_core_seq(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_proposal_states,
            resolve_stub=_make_resolve({"d1": ("UC1", "Peggy Gou")}),
            fake_redis=fake_redis,
            modes=["shadow", "live"],
        )

        assert shadow["proposals_created"] == 1
        assert shadow["links_created"] == 0
        # Not skipped by the dedup: the live run creates the link.
        assert live["skipped_dedup"] == 0
        assert live["links_created"] == 1
        assert snap["channels"]["UC1"]["artist_id"] == 1
        [prop] = snap["proposals"]
        assert (prop["ext"], prop["state"]) == ("UC1", "accepted")
        assert snap["decided_at"][("artist:1", "UC1")] is not None
        # The live decision is deduped as usual.
        assert fake_redis.get(_dedup_key(1)) == "official"

    def test_shadow_dedups_review_but_not_auto(self, channels_task, monkeypatch):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)
            _seed_artist(session, aid=2, name="A2", deezer_id="d2")
            _seed_cohort(session, aid=2, tier=1)

        mb_id = "UCmb000000000000000000x"
        sources = _Sources(
            wd={"d1": ["UCauto"], "d2": ["UCwd"]},
            mb={"d2": [f"https://www.youtube.com/channel/{mb_id}"]},
            info=_info(("UCauto", "A1"), ("UCwd", "A2"), (mb_id, "A2 other")),
        )
        fake_redis = _FakeRedis()
        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=sources,
            fake_redis=fake_redis,
            mode="shadow",
        )
        decisions = {p["subject_key"]: p["decision"] for p in out["snapshot"]["proposals"]}
        assert decisions == {"artist:1": "auto", "artist:2": "review"}
        assert fake_redis.get(_dedup_key(1)) is None
        assert fake_redis.get(_dedup_key(2)) == "sources_disagree"

    def test_live_link_leaves_other_channel_proposal_pending(
        self, channels_task, monkeypatch
    ):
        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=2)
            _seed_proposal(
                session, artist_id=1, external_id="UC1", state="pending",
                decision="auto",
            )
            _seed_proposal(session, artist_id=1, external_id="UCother", state="pending")

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}),
            fake_redis=_FakeRedis(),
        )
        assert out["stats"]["links_created"] == 1
        states = {p["ext"]: p["state"] for p in out["snapshot"]["proposals"]}
        assert states == {"UC1": "accepted", "UCother": "pending"}


def _reject_proposal(session):
    """Admin rejects every pending proposal (stand-in for the admin action)."""
    from models import ChannelLinkProposal

    for p in session.query(ChannelLinkProposal).filter_by(state="pending"):
        p.state = "rejected"


class TestAutolinkRejectedBlocksLive:
    def test_shadow_reject_then_live_creates_no_link(
        self, channels_task, monkeypatch
    ):
        monkeypatch.setattr(channels_task, "celery_app", MagicMock())

        def _seed(session):
            _seed_artist(session, aid=1, name="Peggy Gou", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=1)

        fake_redis = _FakeRedis()
        (shadow, live), snap = _run_core_seq(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_make_resolve({"d1": ("UC1", "Peggy Gou")}),
            fake_redis=fake_redis,
            modes=["shadow", "live"],
            between_fn=_reject_proposal,
        )

        assert shadow["proposals_created"] == 1
        assert live["skipped_dedup"] == 0  # re-decided AUTO in live…
        assert live["auto_blocked_rejected"] == 1  # …but blocked by the rejection
        assert live["links_created"] == 0
        assert snap["channels"] == {}
        [prop] = snap["proposals"]
        assert (prop["ext"], prop["state"]) == ("UC1", "rejected")
        assert fake_redis.get(_dedup_key(1)) == "official"

    def test_rejection_of_another_channel_does_not_block(
        self, channels_task, monkeypatch
    ):
        monkeypatch.setattr(channels_task, "celery_app", MagicMock())

        def _seed(session):
            _seed_artist(session, aid=1, name="A1", deezer_id="d1")
            _seed_cohort(session, aid=1, tier=2)
            _seed_proposal(session, artist_id=1, external_id="UCold", state="rejected")

        out = _run_core(
            monkeypatch,
            seed_fn=_seed,
            read_fn=_read_all,
            resolve_stub=_make_resolve({"d1": ("UC1", "A1")}),
            fake_redis=_FakeRedis(),
        )
        assert out["stats"]["auto_blocked_rejected"] == 0
        assert out["stats"]["links_created"] == 1
        assert out["snapshot"]["channels"]["UC1"]["artist_id"] == 1
        states = {p["ext"]: p["state"] for p in out["snapshot"]["proposals"]}
        assert states == {"UCold": "rejected"}
