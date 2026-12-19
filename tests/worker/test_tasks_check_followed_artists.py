"""
C6.c — tests for the check_followed_artists daily worker.

Runs the real task function (celery ecosystem mocked, same pattern as
test_tasks_observability.py) against an in-memory SQLite engine. The Deezer
side is exercised through a FakePool that stands in for HttpPool (no network):
the task's own release-filtering / idempotence logic runs for real.

Two volets are covered:
  - releases: since C14.a L2 the releases volet draws from the DERIVED cohort
    (``artist_cohort``, budget-capped + tier/staleness-ordered), NOT the raw
    follows — so these tests seed a cohort row per artist (``_cohort``, standing
    in for the L1 recompute). Deezer albums within the 30-day horizon become
    artist_activity rows; old ones are ignored; a second run creates no
    duplicate; artists with a NULL / NOT_FOUND deezer_id are skipped without any
    Deezer call; an HTTP error on one artist is counted and the run continues.
    L2 also adds a budget-cap, an AV9 internal deadline and a per-member
    ``last_checked_at`` stamp — covered by TestCohortWatch below.
  - sets: UNCHANGED — a recently imported set featuring a FOLLOWED artist
    becomes an activity; sets outside the 48h window or featuring an unfollowed
    artist do not; plus the Redis single-instance lock (SET NX EX, conditional
    release).
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Path so workers package is importable in tests
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
_API_PATH = os.path.join(os.path.dirname(__file__), "../../server/api")
for _p in (_SERVER_PATH, _API_PATH):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Mock infra that isn't available outside Docker (same pattern as
# test_tasks_observability.py). curl_cffi + redis are imported at
# workers.async_http / lock load time but not installed in the test env.
_MOCK_MODULES = [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions",
    "requests",
    "curl_cffi",
    "workers.celery_app",
]
for _mod in _MOCK_MODULES:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

_celery_mock = MagicMock()


# Same attributes as test_task_refactor.py's decorator: several files overwrite
# the shared workers.celery_app mock, so tasks decorated by either mock must
# satisfy every test file's assertions.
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
sys.modules["workers.celery_app"] = _celery_app_mod

from database import Base
from models import (
    Artist,
    ArtistActivity,
    ArtistCohort,
    CrawlLog,
    DJSet,
    FollowedArtist,
    SetArtist,
)
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session


@pytest.fixture
def task_engine():
    """In-memory SQLite for the real task.

    AUTOCOMMIT for the same reason as test_tasks_observability.py: the
    CrawlLogger session holds a flushed crawl_logs row while work sessions
    (including the one driven from asyncio.run) open and write on the same DB.
    """
    engine = create_engine("sqlite:///:memory:", isolation_level="AUTOCOMMIT")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def fake_redis(monkeypatch):
    """Controllable `redis` module. Defaults let the lock be acquired and
    released cleanly; lock tests override set/get."""
    client = MagicMock()
    client.set.return_value = True  # nx acquired
    client.get.return_value = "task-cfa"  # still owned → clean release
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    return client


@pytest.fixture
def tasks_env(task_engine, monkeypatch):
    """Import the real artists task module with celery mocked + engine redirected."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.db as workers_db
    monkeypatch.setattr(workers_db, "get_engine", lambda: task_engine)
    import workers.tasks.artists as artists_mod
    return SimpleNamespace(artists=artists_mod)


class FakePool:
    """Stand-in for workers.async_http.HttpPool.

    Serves three Deezer endpoints the releases volet now uses:
      - ``/artist/{id}/albums`` -> ``albums[deezer_id]``
      - ``/album/{id}``         -> ``{tracks:{data: album_tracks[str(id)]}}``
      - ``/track/{id}``         -> ``tracks[str(id)]`` (raw track hit)

    ``errors`` / ``album_errors`` / ``track_errors`` make the matching endpoint
    raise like a Deezer outage. ``calls`` records every requested path so tests
    can assert that skipped artists / out-of-horizon albums trigger no call.
    """

    def __init__(self):
        self.albums = {}
        self.album_tracks = {}
        self.tracks = {}
        # C16 L4: album id -> genre names served under ``genres.data`` (absent
        # key = payload without ``genres``, like the legacy fake).
        self.album_genres = {}
        self.errors = set()
        self.album_errors = set()
        self.track_errors = set()
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def deezer_get(self, path, params=None):
        from workers.async_http import DeezerHTTPError

        self.calls.append(path)
        parts = path.strip("/").split("/")
        if parts[0] == "artist" and parts[-1] == "albums":
            deezer_id = parts[1]
            if deezer_id in self.errors:
                raise DeezerHTTPError(500, path)
            return {"data": self.albums.get(deezer_id, [])}
        if parts[0] == "album":
            album_id = parts[1]
            if album_id in self.album_errors:
                raise DeezerHTTPError(500, path)
            payload = {
                "id": int(album_id),
                "tracks": {"data": self.album_tracks.get(album_id, [])},
            }
            if album_id in self.album_genres:
                payload["genres"] = {
                    "data": [{"name": n} for n in self.album_genres[album_id]]
                }
            return payload
        if parts[0] == "track":
            track_id = parts[1]
            if track_id in self.track_errors:
                raise DeezerHTTPError(500, path)
            return self.tracks.get(
                track_id, {"error": {"code": 800, "message": "not found"}}
            )
        return {}


@pytest.fixture
def fake_pool(monkeypatch):
    """Patch HttpPool so _check_releases never hits the network."""
    import workers.async_http as async_http

    pool = FakePool()
    monkeypatch.setattr(async_http, "HttpPool", lambda limiter=None: pool)
    return pool


@pytest.fixture
def fake_self():
    task_self = MagicMock()
    task_self.request.id = "task-cfa"
    return task_self


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_artist(session, name, deezer_id=None):
    a = Artist(name=name, normalized_name=name.lower(), deezer_id=deezer_id)
    session.add(a)
    session.flush()
    return a


def _follow(session, artist_id, user_id=1):
    session.add(FollowedArtist(user_id=user_id, artist_id=artist_id))


def _cohort(session, artist_id, *, tier=1, last_checked_at=None):
    """Seed an artist_cohort row so the releases volet (C14.a L2) draws the
    artist. The volet reads the DERIVED cohort, not the raw follows — the L1
    recompute is what puts artists there; these unit tests stand in for it by
    seeding the row directly. ``last_checked_at=None`` → always due."""
    session.add(
        ArtistCohort(
            artist_id=artist_id, tier=tier, last_checked_at=last_checked_at
        )
    )
    session.flush()


class _FakeClock:
    """Deterministic time.monotonic stand-in (same technique as
    test_deadline_exit.py). The runner reads the task module's ``time`` attribute
    for the AV9 deadline; the fake is injected there, never on the global time
    module (asyncio's event loop reads time.monotonic internally and would
    consume the sequence). 1st value = deadline computation; the rest = the
    per-artist checks. Once one value remains it is returned forever."""

    def __init__(self, values):
        self._values = list(values)

    def monotonic(self):
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]


# 1st = deadline base, following = per-artist loop checks. NEVER keeps the clock
# at 0 so the deadline is never reached; the *_AFTER_* sequences trip it.
_NEVER = [0.0]
_HIT_BEFORE_FIRST = [0.0, 10**9]
_HIT_AFTER_FIRST = [0.0, 0.0, 10**9]


def _make_set(
    session,
    ext_id,
    title,
    *,
    hours_ago=1.0,
    source="trackid",
    source_url="https://trackid/x",
    event_date=None,
    played_days_ago=2,
):
    # By default the set's OWN date (played_date) is recent so it qualifies as a
    # nouveauté; tests override event_date / played_days_ago to exercise the age
    # floor. played_days_ago=None leaves played_date unset. source defaults to
    # 'trackid'; C14.b sets pass 'youtube' to exercise source-aware activity.
    now = datetime.now(timezone.utc)
    played_date = (
        None
        if played_days_ago is None
        else (now - timedelta(days=played_days_ago)).date()
    )
    dj = DJSet(
        source=source,
        title=title,
        external_id=ext_id,
        source_url=source_url,
        created_at=now - timedelta(hours=hours_ago),
        event_date=event_date,
        played_date=played_date,
    )
    session.add(dj)
    session.flush()
    return dj


def _album(album_id, *, days_ago, title="New EP", record_type="ep"):
    d = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()
    return {
        "id": album_id,
        "title": title,
        "link": f"https://www.deezer.com/album/{album_id}",
        "release_date": d,
        "record_type": record_type,
        # a real Deezer payload carries cover_* URLs — they must NOT be stored
        "cover_xl": "https://e-cdn/cover.jpg",
    }


def _track_summary(track_id, title="Track"):
    """A Deezer album-tracklist entry (id + title + link)."""
    return {
        "id": track_id,
        "title": title,
        "link": f"https://www.deezer.com/track/{track_id}",
    }


def _track_hit(track_id, title, artist_name, artist_dz, *, days_ago=5, isrc=None):
    """A raw Deezer /track/{id} payload. No album cover on purpose so the crawl's
    enrich step never reaches the (network) artwork upload in tests."""
    d = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()
    return {
        "id": track_id,
        "title": title,
        "link": f"https://www.deezer.com/track/{track_id}",
        "isrc": isrc,
        "duration": 180,
        "preview": "https://e-cdn/preview.mp3",
        "release_date": d,
        "artist": {"id": artist_dz, "name": artist_name},
        "contributors": [{"id": artist_dz, "name": artist_name, "role": "Main"}],
    }


def _catalog_entries(engine):
    from models import CatalogEntry

    with Session(engine) as s:
        return s.execute(select(CatalogEntry)).scalars().all()


def _activities(engine, **filters):
    with Session(engine) as s:
        q = select(ArtistActivity)
        for k, v in filters.items():
            q = q.where(getattr(ArtistActivity, k) == v)
        return s.execute(q).scalars().all()


def _crawl_log(engine):
    with Session(engine) as s:
        return s.execute(
            select(CrawlLog).where(CrawlLog.task_type == "check_followed_artists")
        ).scalar_one()


# ── Releases volet ───────────────────────────────────────────────────────────


class TestReleasesVolet:
    def test_recent_release_crawls_each_track(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """A recent release is expanded into its tracklist; every track is
        crawled into the catalog and gets its own activity linked by catalog_id."""
        with Session(task_engine) as s:
            a = _make_artist(s, "Boris Brejcha", deezer_id="10")
            _cohort(s, a.id)  # releases volet draws from the cohort (L2)
            s.commit()
            artist_id = a.id
        fake_pool.albums["10"] = [_album(555, days_ago=5)]
        fake_pool.album_tracks["555"] = [
            _track_summary(5551, "Song A"),
            _track_summary(5552, "Song B"),
        ]
        fake_pool.tracks["5551"] = _track_hit(5551, "Song A", "Boris Brejcha", "10")
        fake_pool.tracks["5552"] = _track_hit(5552, "Song B", "Boris Brejcha", "10")

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["artists_checked"] == 1
        assert result["releases_found"] == 2  # one activity per track
        assert result["catalog_created"] == 2
        assert result["crawl_errors"] == 0
        assert result["errors"] == 0

        acts = _activities(task_engine, activity_type="release")
        assert len(acts) == 2
        assert {a.external_id for a in acts} == {"5551", "5552"}
        assert all(a.artist_id == artist_id and a.source == "deezer" for a in acts)
        # Each activity is linked to a real catalog entry
        cat_ids = {a.catalog_id for a in acts}
        assert None not in cat_ids
        # payload carries the album context, never an image URL
        act = next(a for a in acts if a.external_id == "5551")
        assert set(act.payload.keys()) == {
            "release_date",
            "record_type",
            "album_id",
            "album_title",
        }
        assert act.payload["album_id"] == "555"

        # The crawled catalog entries look like any other track
        entries = {e.title: e for e in _catalog_entries(task_engine)}
        assert set(entries) == {"Song A", "Song B"}
        song_a = entries["Song A"]
        assert song_a.deezer_id == "5551"
        assert song_a.has_preview is True
        assert song_a.release_date is not None
        assert song_a.scope == "shared"  # visible to everyone, like radar tracks

        log = _crawl_log(task_engine)
        assert log.status == "success"
        assert log.stats == result

    def test_release_outside_horizon_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Old Timer", deezer_id="11")
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["11"] = [_album(999, days_ago=60)]

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["artists_checked"] == 1
        assert result["releases_found"] == 0
        assert _activities(task_engine, activity_type="release") == []
        # horizon gate is applied BEFORE any album/track fetch
        assert fake_pool.calls == ["/artist/11/albums"]

    def test_second_run_is_idempotent(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Repeat", deezer_id="12")
            _cohort(s, a.id)
            s.commit()
            artist_id = a.id
        fake_pool.albums["12"] = [_album(777, days_ago=3)]
        fake_pool.album_tracks["777"] = [_track_summary(7771, "Only Track")]
        fake_pool.tracks["7771"] = _track_hit(7771, "Only Track", "Repeat", "12")

        first = tasks_env.artists.check_followed_artists(fake_self)
        # The daily cadence would skip this artist on an immediate re-run (its
        # last_checked_at was just stamped); simulate the next night by clearing
        # it so the member is drawn again and the crawl's OWN idempotence (track
        # already recorded → no dup) is what's exercised here.
        with Session(task_engine) as s:
            row = s.get(ArtistCohort, artist_id)
            row.last_checked_at = None
            s.commit()
        second = tasks_env.artists.check_followed_artists(fake_self)

        assert first["releases_found"] == 1
        assert first["catalog_created"] == 1
        assert second["releases_found"] == 0  # track already recorded
        assert second["catalog_created"] == 0  # catalog entry reused, not duplicated
        assert len(_activities(task_engine, activity_type="release")) == 1
        assert len(_catalog_entries(task_engine)) == 1

    def test_album_genres_captured_without_extra_call(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """C16 L4: the genres of the already-read /album/{id} payload land on the
        Album row created by the crawl — and no extra Deezer call is made."""
        from models import Album

        with Session(task_engine) as s:
            a = _make_artist(s, "Genre Guy", deezer_id="20")
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["20"] = [_album(880, days_ago=4)]
        fake_pool.album_tracks["880"] = [_track_summary(8801, "Cut")]
        fake_pool.album_genres["880"] = ["Dance", "Electro", "Dance"]
        hit = _track_hit(8801, "Cut", "Genre Guy", "20")
        hit["album"] = {"id": 880, "title": "New EP"}  # no cover → no upload
        fake_pool.tracks["8801"] = hit

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["album_genres_set"] == 1
        assert fake_pool.calls == ["/artist/20/albums", "/album/880", "/track/8801"]
        with Session(task_engine) as s:
            album = s.execute(
                select(Album).where(Album.deezer_album_id == "880")
            ).scalar_one()
            assert album.deezer_genres == ["Dance", "Electro"]

    def test_album_without_genres_key_left_untouched(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """A payload without ``genres`` never writes (NULL = never read stays)."""
        from models import Album

        with Session(task_engine) as s:
            a = _make_artist(s, "No Genre", deezer_id="21")
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["21"] = [_album(881, days_ago=4)]
        fake_pool.album_tracks["881"] = [_track_summary(8811, "Cut")]
        hit = _track_hit(8811, "Cut", "No Genre", "21")
        hit["album"] = {"id": 881, "title": "New EP"}
        fake_pool.tracks["8811"] = hit

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["album_genres_set"] == 0
        with Session(task_engine) as s:
            album = s.execute(
                select(Album).where(Album.deezer_album_id == "881")
            ).scalar_one()
            assert album.deezer_genres is None

    def test_null_and_not_found_deezer_id_skipped_without_call(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a1 = _make_artist(s, "No Deezer", deezer_id=None)
            a2 = _make_artist(s, "Confirmed Absent", deezer_id="NOT_FOUND")
            _cohort(s, a1.id)
            _cohort(s, a2.id)
            s.commit()
            a1_id, a2_id = a1.id, a2.id

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["artists_checked"] == 0
        assert result["artists_skipped_no_deezer"] == 2
        assert result["cohort_checked"] == 2  # both drawn from the cohort
        assert result["releases_found"] == 0
        # No Deezer call whatsoever for skipped artists
        assert fake_pool.calls == []
        assert _activities(task_engine, activity_type="release") == []
        # A no-Deezer skip is still a check → last_checked_at is stamped.
        with Session(task_engine) as s:
            assert s.get(ArtistCohort, a1_id).last_checked_at is not None
            assert s.get(ArtistCohort, a2_id).last_checked_at is not None

    def test_http_error_on_one_artist_continues(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self, caplog
    ):
        import logging

        with Session(task_engine) as s:
            failing = _make_artist(s, "Flaky", deezer_id="20")
            ok = _make_artist(s, "Fine", deezer_id="21")
            _cohort(s, failing.id)
            _cohort(s, ok.id)
            s.commit()
            failing_id, ok_id = failing.id, ok.id
        fake_pool.errors.add("20")
        fake_pool.albums["21"] = [_album(321, days_ago=2)]
        fake_pool.album_tracks["321"] = [_track_summary(3211, "Healthy Track")]
        fake_pool.tracks["3211"] = _track_hit(3211, "Healthy Track", "Fine", "21")

        with caplog.at_level(logging.WARNING, logger="workers.tasks.artists"):
            result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["artists_checked"] == 2
        assert result["cohort_checked"] == 2
        assert result["errors"] == 1
        assert result["releases_found"] == 1  # the healthy artist still recorded
        acts = _activities(task_engine, activity_type="release")
        assert {a.external_id for a in acts} == {"3211"}
        assert any("albums fetch failed" in r.getMessage() for r in caplog.records)
        # A per-artist failure never aborts the run
        assert _crawl_log(task_engine).status == "success"
        # Outage on the albums fetch → NOT stamped (still due, retry next run);
        # the healthy artist IS stamped (an outage is not a check, E1).
        with Session(task_engine) as s:
            assert s.get(ArtistCohort, failing_id).last_checked_at is None
            assert s.get(ArtistCohort, ok_id).last_checked_at is not None

    def test_track_fetch_failure_records_link_only_card(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """A track whose detail fetch fails still gets a link-only activity
        (external Deezer URL, no catalog_id) so the release is never lost."""
        with Session(task_engine) as s:
            a = _make_artist(s, "Half Down", deezer_id="50")
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["50"] = [_album(5000, days_ago=2)]
        fake_pool.album_tracks["5000"] = [_track_summary(50001, "Ghost Track")]
        fake_pool.track_errors.add("50001")  # /track/50001 → Deezer outage

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["releases_found"] == 1
        assert result["catalog_created"] == 0
        assert result["errors"] == 1  # the track fetch failure is counted
        acts = _activities(task_engine, activity_type="release")
        assert len(acts) == 1
        act = acts[0]
        assert act.catalog_id is None
        assert act.title == "Ghost Track"
        assert act.external_url == "https://www.deezer.com/track/50001"
        assert _catalog_entries(task_engine) == []

    def test_shared_follow_is_processed_once(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """One artist → one Deezer check. The cohort is one row per artist (PK
        artist_id), so the releases volet inherently checks it once regardless of
        how many users follow it — the follows here just mirror a real member."""
        with Session(task_engine) as s:
            a = _make_artist(s, "Popular", deezer_id="30")
            _follow(s, a.id, user_id=1)
            _follow(s, a.id, user_id=2)
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["30"] = [_album(30001, days_ago=1)]
        fake_pool.album_tracks["30001"] = [_track_summary(300011, "Hit")]
        fake_pool.tracks["300011"] = _track_hit(300011, "Hit", "Popular", "30")

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["artists_checked"] == 1
        assert fake_pool.calls.count("/artist/30/albums") == 1
        assert len(_activities(task_engine, activity_type="release")) == 1

    def test_legacy_album_card_is_superseded(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """A pre-crawl album-level release row (external_id = album id) is deleted
        when the album is reprocessed into per-track cards."""
        from models import ArtistActivity

        with Session(task_engine) as s:
            a = _make_artist(s, "Legacy", deezer_id="60")
            _cohort(s, a.id)
            # simulate the old behaviour: one activity keyed on the ALBUM id
            s.add(
                ArtistActivity(
                    artist_id=a.id,
                    activity_type="release",
                    source="deezer",
                    external_id="6000",
                    title="Old Album Card",
                    external_url="https://www.deezer.com/album/6000",
                )
            )
            s.commit()
        fake_pool.albums["60"] = [_album(6000, days_ago=4)]
        fake_pool.album_tracks["6000"] = [_track_summary(60001, "Fresh Track")]
        fake_pool.tracks["60001"] = _track_hit(60001, "Fresh Track", "Legacy", "60")

        result = tasks_env.artists.check_followed_artists(fake_self)

        acts = _activities(task_engine, activity_type="release")
        assert result["releases_found"] == 1
        # the album-level card is gone, replaced by the per-track card
        assert {a.external_id for a in acts} == {"60001"}


# ── Cohort watch: budget-cap, AV9 deadline, last_checked_at stamp (L2) ─────────


class TestCohortWatch:
    """C14.a L2 — the releases volet draws from the cohort, budget-capped, with an
    AV9 internal deadline and a per-member last_checked_at stamp."""

    def test_last_checked_at_stamped_after_successful_check(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Stamped", deezer_id="70")
            _cohort(s, a.id)  # last_checked_at NULL → due
            s.commit()
            artist_id = a.id
        fake_pool.albums["70"] = [_album(7000, days_ago=2)]
        fake_pool.album_tracks["7000"] = [_track_summary(70001, "T")]
        fake_pool.tracks["70001"] = _track_hit(70001, "T", "Stamped", "70")

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["cohort_checked"] == 1
        assert result["deadline_hit"] is False
        with Session(task_engine) as s:
            assert s.get(ArtistCohort, artist_id).last_checked_at is not None

    def test_non_due_member_not_drawn(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """A T1 member checked earlier today is below its 1-day cadence → not
        drawn, no Deezer traffic."""
        recent = datetime.now(timezone.utc) - timedelta(hours=2)
        with Session(task_engine) as s:
            a = _make_artist(s, "Fresh", deezer_id="71")
            _cohort(s, a.id, tier=1, last_checked_at=recent)
            s.commit()
        fake_pool.albums["71"] = [_album(7100, days_ago=1)]

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["cohort_checked"] == 0
        assert result["releases_found"] == 0
        assert fake_pool.calls == []

    def test_excluded_member_never_drawn(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Banned", deezer_id="72")
            _cohort(s, a.id)
            s.get(ArtistCohort, a.id).excluded = True
            s.commit()
        fake_pool.albums["72"] = [_album(7200, days_ago=1)]

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["cohort_checked"] == 0
        assert fake_pool.calls == []

    def test_budget_reports_configured_cap(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Budgeted", deezer_id="73")
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["73"] = []

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["budget"] == tasks_env.artists.COHORT_WATCH_NIGHTLY_BUDGET

    def test_deadline_stops_before_first_artist(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self, monkeypatch
    ):
        """The internal AV9 deadline, crossed before the first artist, exits the
        loop cleanly: no member checked, none stamped, no Deezer traffic, and the
        crawl_log is still a success (not a crash)."""
        with Session(task_engine) as s:
            a1 = _make_artist(s, "A1", deezer_id="80")
            a2 = _make_artist(s, "A2", deezer_id="81")
            _cohort(s, a1.id)
            _cohort(s, a2.id)
            s.commit()
            a1_id, a2_id = a1.id, a2.id
        fake_pool.albums["80"] = [_album(8000, days_ago=1)]
        fake_pool.albums["81"] = [_album(8100, days_ago=1)]
        # Fake clock (module `time` attr, never global — asyncio reads monotonic).
        monkeypatch.setattr(
            tasks_env.artists, "time", _FakeClock(_HIT_BEFORE_FIRST)
        )

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["deadline_hit"] is True
        assert result["cohort_checked"] == 0
        assert result["releases_found"] == 0
        assert fake_pool.calls == []  # loop broke before any fetch
        # Neither member was stamped → both stay due for the next run.
        with Session(task_engine) as s:
            assert s.get(ArtistCohort, a1_id).last_checked_at is None
            assert s.get(ArtistCohort, a2_id).last_checked_at is None
        assert _crawl_log(task_engine).status == "success"

    def test_deadline_stops_after_first_artist(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self, monkeypatch
    ):
        """The deadline fires between artists: the first (higher priority, older
        check) is processed and stamped, the second is not — proving the worklist
        order is preserved (Artist.id.in_ would lose it)."""
        older = datetime.now(timezone.utc) - timedelta(days=10)
        newer = datetime.now(timezone.utc) - timedelta(days=3)
        with Session(task_engine) as s:
            first = _make_artist(s, "Older", deezer_id="90")
            second = _make_artist(s, "Newer", deezer_id="91")
            # Both due (T1, >1 day), but `first` was checked longer ago → drawn
            # first by the tier/staleness order.
            _cohort(s, first.id, tier=1, last_checked_at=older)
            _cohort(s, second.id, tier=1, last_checked_at=newer)
            s.commit()
            first_id, second_id = first.id, second.id
        fake_pool.albums["90"] = []  # no release, but a real check
        fake_pool.albums["91"] = [_album(9100, days_ago=1)]
        monkeypatch.setattr(
            tasks_env.artists, "time", _FakeClock(_HIT_AFTER_FIRST)
        )

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["deadline_hit"] is True
        assert result["cohort_checked"] == 1  # only the first artist
        assert fake_pool.calls == ["/artist/90/albums"]
        with Session(task_engine) as s:
            # First checked → stamped fresh (≈now); second never reached → still
            # its old seeded value. (Compare the two DB rows: SQLite returns
            # naive datetimes, so don't compare against the tz-aware locals.)
            first_checked = s.get(ArtistCohort, first_id).last_checked_at
            second_checked = s.get(ArtistCohort, second_id).last_checked_at
            assert first_checked > second_checked

    def test_sets_volet_still_uses_follows_not_cohort(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """Non-regression: an artist that is FOLLOWED but NOT in the cohort gets
        NO release check (cohort empty) yet its recent set still surfaces — the
        two volets are decoupled (releases → cohort, sets → follows)."""
        with Session(task_engine) as s:
            a = _make_artist(s, "Follow Only", deezer_id="95")
            _follow(s, a.id)  # followed but NOT added to the cohort
            dj = _make_set(s, "set-decouple", "Live Decoupled", hours_ago=1.0)
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()
        fake_pool.albums["95"] = [_album(9500, days_ago=1)]

        result = tasks_env.artists.check_followed_artists(fake_self)

        # Releases volet did nothing (artist not in cohort) …
        assert result["cohort_checked"] == 0
        assert result["releases_found"] == 0
        assert fake_pool.calls == []
        # … but the sets volet, fed by the follows, still recorded the set.
        assert result["sets_found"] == 1
        assert len(_activities(task_engine, activity_type="set")) == 1


# ── Sets volet ───────────────────────────────────────────────────────────────


class TestSetsVolet:
    def test_recent_set_creates_activity(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Set DJ", deezer_id="40")
            _follow(s, a.id)
            dj = _make_set(s, "set-1", "Awesome B2B", hours_ago=2.0)
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()
            artist_id, set_id = a.id, dj.id

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 1
        acts = _activities(task_engine, activity_type="set")
        assert len(acts) == 1
        act = acts[0]
        assert act.artist_id == artist_id
        assert act.source == "trackid"
        assert act.external_id == str(set_id)
        assert act.set_id == set_id
        assert act.title == "Awesome B2B"
        assert act.external_url == "https://trackid/x"

    def test_youtube_set_activity_carries_real_source(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        """C14.b (L6): a followed DJ's recent YouTube set surfaces with the SET's
        real source ('youtube'), not the hardcoded 'trackid' — so it is not
        mislabelled as a TrackID provenance (and its dedup key matches)."""
        with Session(task_engine) as s:
            a = _make_artist(s, "YT DJ", deezer_id="44")
            _follow(s, a.id)
            dj = _make_set(
                s,
                "yt-vid-1",
                "Live on YouTube",
                hours_ago=2.0,
                source="youtube",
                source_url="https://youtube.com/watch?v=yt-vid-1",
            )
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()
            artist_id, set_id = a.id, dj.id

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 1
        acts = _activities(task_engine, activity_type="set")
        assert len(acts) == 1
        act = acts[0]
        assert act.artist_id == artist_id
        assert act.source == "youtube"
        assert act.external_id == str(set_id)
        assert act.set_id == set_id

    def test_set_outside_window_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Late DJ", deezer_id="41")
            _follow(s, a.id)
            dj = _make_set(s, "set-old", "Old Set", hours_ago=72.0)
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_set_with_unfollowed_artist_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            followed = _make_artist(s, "Followed", deezer_id="42")
            other = _make_artist(s, "Unfollowed", deezer_id="43")
            _follow(s, followed.id)  # only `followed` is followed
            dj = _make_set(s, "set-2", "Someone Else Live", hours_ago=1.0)
            s.add(SetArtist(set_id=dj.id, artist_id=other.id, role="dj", position=0))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_unreliable_set_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # C8 (L2): a recent set featuring a followed artist but flagged
        # `unreliable` must not surface in the follow feed.
        with Session(task_engine) as s:
            a = _make_artist(s, "Flagged DJ", deezer_id="45")
            _follow(s, a.id)
            dj = _make_set(s, "set-unrel", "Flagged Set", hours_ago=1.0)
            dj.unreliable = True
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_set_second_run_is_idempotent(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Repeat Set DJ", deezer_id="44")
            _follow(s, a.id)
            dj = _make_set(s, "set-3", "Repeat Set", hours_ago=1.0)
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()

        first = tasks_env.artists.check_followed_artists(fake_self)
        second = tasks_env.artists.check_followed_artists(fake_self)

        assert first["sets_found"] == 1
        assert second["sets_found"] == 0
        assert len(_activities(task_engine, activity_type="set")) == 1

    def test_recently_imported_but_old_set_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # A years-old set freshly hydrated by the C12 backfill: recent created_at
        # but its own date (played_date) is 6-7 years ago → NOT a nouveauté.
        with Session(task_engine) as s:
            a = _make_artist(s, "Backfilled DJ", deezer_id="46")
            _follow(s, a.id)
            dj = _make_set(
                s, "set-old-event", "Old Live 2019", hours_ago=1.0,
                played_days_ago=365 * 6,
            )
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_set_without_own_date_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # No event_date and no played_date → newness can't be proven → skipped.
        with Session(task_engine) as s:
            a = _make_artist(s, "Undated DJ", deezer_id="47")
            _follow(s, a.id)
            dj = _make_set(
                s, "set-undated", "Undated Set", hours_ago=1.0,
                played_days_ago=None,
            )
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_event_date_preferred_over_stale_played_date(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # event_date (parsed from the title) is recent while played_date (often
        # TrackID's upload date) is old → coalesce prefers event_date → surfaces.
        with Session(task_engine) as s:
            a = _make_artist(s, "Event DJ", deezer_id="48")
            _follow(s, a.id)
            recent = (datetime.now(timezone.utc) - timedelta(days=3)).date()
            dj = _make_set(
                s, "set-eventdate", "Fresh Live", hours_ago=1.0,
                event_date=recent, played_days_ago=365 * 5,
            )
            s.add(SetArtist(set_id=dj.id, artist_id=a.id, role="dj", position=0))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 1
        assert len(_activities(task_engine, activity_type="set")) == 1


# ── Sets volet: dedup virtual parents ────────────────────────────────────────


def _make_parent(session, ext_id, *, source_url=None):
    dj = _make_set(session, ext_id, "Parent", source="virtual", source_url=source_url)
    dj.is_virtual = True
    session.flush()
    return dj


def _make_child(session, parent, ext_id, *, hours_ago=1.0):
    dj = _make_set(session, ext_id, "Child", hours_ago=hours_ago)
    dj.parent_set_id = parent.id
    session.flush()
    return dj


def _credit(session, artist, *dj_sets):
    for dj in dj_sets:
        session.add(SetArtist(set_id=dj.id, artist_id=artist.id, role="dj", position=0))
    session.flush()


class TestSetsVoletVirtualParents:
    def test_parent_with_old_child_creates_no_activity(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # Attaching an old set makes a fresh parent: the performance was known.
        with Session(task_engine) as s:
            a = _make_artist(s, "Attached DJ", deezer_id="60")
            _follow(s, a.id)
            parent = _make_parent(s, "vp-old")
            old = _make_child(s, parent, "vp-old-a", hours_ago=24.0 * 30)
            recent = _make_child(s, parent, "vp-old-b")
            _credit(s, a, parent, old, recent)
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_parent_with_undated_child_creates_no_activity(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # A NULL created_at is not proven recent, as in the main query.
        with Session(task_engine) as s:
            a = _make_artist(s, "Undated DJ", deezer_id="61")
            _follow(s, a.id)
            parent = _make_parent(s, "vp-null")
            child = _make_child(s, parent, "vp-null-a")
            child.created_at = None
            _credit(s, a, parent, child)
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0

    @pytest.mark.parametrize(
        "source_url, expected",
        [
            ("https://www.YouTube.com/watch?v=abc", "youtube"),
            ("https://youtu.be/abc", "youtube"),
            ("https://trackid.net/audiostream/abc", "trackid"),
            (None, "trackid"),
        ],
    )
    def test_recent_family_gives_one_activity_on_parent(
        self, source_url, expected, tasks_env, task_engine, fake_pool, fake_redis,
        fake_self,
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Family DJ", deezer_id="62")
            _follow(s, a.id)
            parent = _make_parent(s, "vp-new", source_url=source_url)
            first = _make_child(s, parent, "vp-new-a")
            second = _make_child(s, parent, "vp-new-b")
            _credit(s, a, parent, first, second)
            s.commit()
            artist_id, parent_id = a.id, parent.id

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 1
        acts = _activities(task_engine, activity_type="set")
        assert len(acts) == 1
        assert acts[0].artist_id == artist_id
        assert acts[0].external_id == str(parent_id)
        assert acts[0].set_id == parent_id
        assert acts[0].source == expected
        assert acts[0].external_url == source_url

        # Same window on the next run: nothing new.
        rerun = tasks_env.artists._check_new_sets(
            task_engine, [artist_id], datetime.now(timezone.utc)
        )
        assert rerun == 0

    def test_activity_on_child_blocks_parent_for_that_artist_only(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            seen = _make_artist(s, "Seen DJ", deezer_id="63")
            other = _make_artist(s, "Other DJ", deezer_id="64")
            _follow(s, seen.id)
            _follow(s, other.id)
            parent = _make_parent(s, "vp-seen")
            child = _make_child(s, parent, "vp-seen-a")
            _credit(s, seen, parent, child)
            _credit(s, other, parent, child)
            s.add(
                ArtistActivity(
                    artist_id=seen.id,
                    activity_type="set",
                    source="trackid",
                    external_id=str(child.id),
                    set_id=child.id,
                )
            )
            s.commit()
            other_id, parent_id = other.id, parent.id

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 1
        created = [
            a
            for a in _activities(task_engine, activity_type="set")
            if a.external_id == str(parent_id)
        ]
        assert [a.artist_id for a in created] == [other_id]

    def test_activity_on_parent_under_another_source_blocks_a_second_one(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # Attaching a YouTube child can flip the parent's URL, hence its source.
        with Session(task_engine) as s:
            a = _make_artist(s, "Flip DJ", deezer_id="65")
            _follow(s, a.id)
            parent = _make_parent(s, "vp-flip", source_url="https://youtu.be/abc")
            _credit(s, a, parent)
            s.add(
                ArtistActivity(
                    artist_id=a.id,
                    activity_type="set",
                    source="trackid",
                    external_id=str(parent.id),
                    set_id=parent.id,
                )
            )
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert len(_activities(task_engine, activity_type="set")) == 1

    def test_child_alone_is_ignored(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        with Session(task_engine) as s:
            a = _make_artist(s, "Child DJ", deezer_id="66")
            _follow(s, a.id)
            parent = _make_parent(s, "vp-child")
            _credit(s, a, _make_child(s, parent, "vp-child-a"))
            s.commit()

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 0
        assert _activities(task_engine, activity_type="set") == []

    def test_non_virtual_set_keeps_its_own_source(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        # The URL only decides for a parent: a real set keeps its stored source.
        with Session(task_engine) as s:
            a = _make_artist(s, "Real DJ", deezer_id="67")
            _follow(s, a.id)
            dj = _make_set(s, "real-1", "Real", source_url="https://youtu.be/abc")
            _credit(s, a, dj)
            s.commit()
            set_id = dj.id

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["sets_found"] == 1
        acts = _activities(task_engine, activity_type="set")
        assert len(acts) == 1
        assert acts[0].source == "trackid"
        assert acts[0].external_id == str(set_id)


# ── ISRC entry block (audit 2026-11, workers.isrc_block) ─────────────────────


class TestIsrcEntryBlock:
    def _setup(self, task_engine, fake_pool, tracks):
        with Session(task_engine) as s:
            a = _make_artist(s, "Farm Artist", deezer_id="77")
            _cohort(s, a.id)
            s.commit()
        fake_pool.albums["77"] = [_album(777, days_ago=5)]
        fake_pool.album_tracks["777"] = [_track_summary(tid, t) for tid, t, _ in tracks]
        for tid, title, isrc in tracks:
            fake_pool.tracks[str(tid)] = _track_hit(
                tid, title, "Farm Artist", "77", isrc=isrc
            )

    def test_blocked_net_new_not_created_no_activity(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self, monkeypatch
    ):
        monkeypatch.delenv("CATALOG_ISRC_BLOCKED_PREFIXES", raising=False)
        self._setup(
            task_engine,
            fake_pool,
            [(7771, "Farm Song", "GXLE00000001"), (7772, "Real Song", "FRZ110000001")],
        )

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["isrc_blocked"] == 1
        assert result["catalog_created"] == 1
        assert result["releases_found"] == 1
        assert result["crawl_errors"] == 0
        assert {e.title for e in _catalog_entries(task_engine)} == {"Real Song"}
        acts = _activities(task_engine, activity_type="release")
        assert {a.external_id for a in acts} == {"7772"}  # no link-only card

    def test_blocked_but_existing_row_processed(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self, monkeypatch
    ):
        monkeypatch.delenv("CATALOG_ISRC_BLOCKED_PREFIXES", raising=False)
        from models import CatalogEntry
        from utils import make_normalized_key

        with Session(task_engine) as s:
            s.add(
                CatalogEntry(
                    title="Farm Song",
                    artist="Farm Artist",
                    normalized_key=make_normalized_key("Farm Song", "Farm Artist"),
                    isrc="KRB92000001",
                )
            )
            s.commit()
        self._setup(task_engine, fake_pool, [(7781, "Farm Song", "KRB92000001")])

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["isrc_blocked"] == 0
        assert result["catalog_created"] == 0
        assert result["releases_found"] == 1
        acts = _activities(task_engine, activity_type="release")
        assert len(acts) == 1 and acts[0].catalog_id is not None
        assert len(_catalog_entries(task_engine)) == 1

    def test_unblocked_unchanged_and_empty_env_disables(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self, monkeypatch
    ):
        monkeypatch.setenv("CATALOG_ISRC_BLOCKED_PREFIXES", "")
        self._setup(task_engine, fake_pool, [(7791, "Farm Song", "GXLE00000009")])

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result["isrc_blocked"] == 0
        assert result["catalog_created"] == 1
        assert result["releases_found"] == 1


# ── Empty run ────────────────────────────────────────────────────────────────


class TestEmptyRun:
    def test_no_followed_artists_writes_success_log(
        self, tasks_env, task_engine, fake_pool, fake_redis, fake_self
    ):
        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result == {
            "artists_checked": 0,
            "artists_skipped_no_deezer": 0,
            "releases_found": 0,
            "catalog_created": 0,
            "crawl_errors": 0,
            "isrc_blocked": 0,
            "key_conflicts": 0,
            "sets_found": 0,
            "errors": 0,
            "album_genres_set": 0,
            "cohort_checked": 0,
            "deadline_hit": False,
            "budget": tasks_env.artists.COHORT_WATCH_NIGHTLY_BUDGET,
        }
        assert fake_pool.calls == []  # nothing to check → no Deezer traffic
        log = _crawl_log(task_engine)
        assert log.status == "success"
        assert log.stats == result


# ── Redis single-instance lock ───────────────────────────────────────────────


class TestCheckFollowedArtistsLock:
    """Same SET NX EX + conditional-release pattern as resolve_set_tracks."""

    def test_skips_when_lock_held(
        self, tasks_env, fake_redis, fake_self, monkeypatch
    ):
        run = MagicMock()
        monkeypatch.setattr(
            tasks_env.artists, "_run_check_followed_artists", run
        )
        fake_redis.set.return_value = False  # nx=True: lock already held
        fake_redis.get.return_value = "task-other"

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result == {"skipped": "already_running", "holder": "task-other"}
        run.assert_not_called()
        fake_redis.delete.assert_not_called()

    def test_acquires_runs_and_releases(
        self, tasks_env, fake_redis, fake_self, monkeypatch
    ):
        run = MagicMock(return_value={"releases_found": 2})
        monkeypatch.setattr(
            tasks_env.artists, "_run_check_followed_artists", run
        )
        fake_redis.set.return_value = True
        fake_redis.get.return_value = "task-cfa"  # still owns the lock

        result = tasks_env.artists.check_followed_artists(fake_self)

        assert result == {"releases_found": 2}
        run.assert_called_once_with(fake_self)
        _, kwargs = fake_redis.set.call_args
        assert kwargs.get("nx") is True
        assert kwargs.get("ex") == tasks_env.artists.CHECK_FOLLOWED_ARTISTS_LOCK_TTL
        fake_redis.delete.assert_called_once_with("lock:check_followed_artists")

    def test_releases_lock_on_failure(
        self, tasks_env, fake_redis, fake_self, monkeypatch
    ):
        run = MagicMock(side_effect=RuntimeError("boom"))
        monkeypatch.setattr(
            tasks_env.artists, "_run_check_followed_artists", run
        )
        fake_redis.set.return_value = True
        fake_redis.get.return_value = "task-cfa"

        with pytest.raises(RuntimeError):
            tasks_env.artists.check_followed_artists(fake_self)

        fake_redis.delete.assert_called_once_with("lock:check_followed_artists")

    def test_does_not_release_lock_it_no_longer_owns(
        self, tasks_env, fake_redis, fake_self, monkeypatch
    ):
        run = MagicMock(return_value={"releases_found": 0})
        monkeypatch.setattr(
            tasks_env.artists, "_run_check_followed_artists", run
        )
        fake_redis.set.return_value = True
        fake_redis.get.return_value = "task-newer"  # someone else owns it now

        tasks_env.artists.check_followed_artists(fake_self)

        fake_redis.delete.assert_not_called()

    def test_lock_ttl_covers_task_time_limit(self, tasks_env):
        assert tasks_env.artists.CHECK_FOLLOWED_ARTISTS_LOCK_TTL > 3900
