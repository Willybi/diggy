"""Tests for the Beatport curation discovery building blocks (C15, lot 2).

Network-free (a fake pool stands in for ``HttpPool``, ``run_beatport`` is
re-pointed at it):
- ``playlist_scoring``: the ``release_window`` freshness mode (no add date) and
  the Deezer/Tidal ``added`` mode left strictly unchanged; ``load_genre_weights``
  vs ``load_genre_profile``;
- ``beatport_curation.relevant_beatport_genres``: case/space-insensitive match,
  absent genres, ranking + cap, Redis cache (hit = zero call, miss = written,
  broken Redis = fail-open), empty profile = zero call;
- ``beatport_curation.enumerate_curation_playlists``: multi-genre, paginated,
  deduplicated, newest first;
- ``playlist_discovery``: ``enumerate_beatport_candidates`` /
  ``evaluate_beatport_playlist`` (release dates, error translation).
"""
import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

_SERVER = os.path.join(os.path.dirname(__file__), "../../server")
_SERVER_API = os.path.join(os.path.dirname(__file__), "../../server/api")
for _p in (_SERVER, _SERVER_API):
    if _p not in sys.path:
        sys.path.insert(0, _p)

for _mod in ("redis", "redis.exceptions"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

import workers.beatport_curation as curation  # noqa: E402
from workers import playlist_discovery as pd  # noqa: E402
from workers import playlist_scoring as ps  # noqa: E402
from workers.async_http import (  # noqa: E402
    BeatportDailyCapReached,
    BeatportHTTPError,
)
from workers.playlist_scoring import (  # noqa: E402
    FRESHNESS_MODE_RELEASE_WINDOW,
    PlaylistSample,
    SampleTrack,
    compute_freshness,
    decide,
)
from workers.source_clients import (  # noqa: E402
    BeatportUnavailableError,
    PlaylistGoneError,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
TODAY = NOW.date()


class _FakePool:
    """``HttpPool`` stand-in: serves ``(path, page)`` or ``(path, genre_id,
    page)`` → payload, records calls."""

    def __init__(self, routes=None, error=None):
        self.routes = routes or {}
        self.error = error
        self.calls: list[tuple[str, dict | None]] = []

    async def beatport_api_get(self, path, params=None):
        self.calls.append((path, params))
        if self.error is not None:
            raise self.error
        params = params or {}
        page = params.get("page")
        for key in ((path, params.get("genre_id"), page), (path, page), path):
            if key in self.routes:
                return self.routes[key]
        return {}


@pytest.fixture
def pool(monkeypatch):
    """A fake pool wired behind ``run_beatport`` (every sync entry point)."""
    fake = _FakePool()

    def _run(coro_factory, *, beatport_reserve=0):
        return asyncio.run(coro_factory(fake))

    monkeypatch.setattr(curation, "run_beatport", _run)
    return fake


class _FakeRedis:
    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.ex = None

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        self.ex = ex
        return True


class _BrokenRedis:
    def get(self, key):
        raise ConnectionError("redis down")

    def set(self, key, value, ex=None):
        raise ConnectionError("redis down")


# ── release-window freshness ─────────────────────────────────────────────────


def _bp_track(release_days_ago, isrc=None):
    release = None if release_days_ago is None else TODAY - timedelta(days=release_days_ago)
    return SampleTrack(isrc=isrc, added_at=None, release_date=release)


def _bp_sample(tracks):
    return PlaylistSample(
        source="beatport",
        external_id="77",
        title="Best New Techno: December",
        owner="Beatport",
        track_count=len(tracks),
        fans=None,
        tracks=tracks,
        freshness_mode=FRESHNESS_MODE_RELEASE_WINDOW,
    )


class TestReleaseWindowFreshness:
    def test_recent_old_and_undated(self):
        tracks = [
            _bp_track(1),
            _bp_track(60),  # boundary: exactly the window → fresh
            _bp_track(61),  # just outside
            _bp_track(-7),  # pre-order (future release) → fresh
            _bp_track(None),  # undated: counted, not in the ratio
        ]
        info = compute_freshness(_bp_sample(tracks), NOW)
        assert info == {
            "adds_window": 5,
            "dated_in_window": 4,
            "fresh": 3,
            "freshness": pytest.approx(0.75),
        }

    def test_all_undated_gives_none(self):
        info = compute_freshness(_bp_sample([_bp_track(None)] * 6), NOW)
        assert info["adds_window"] == 6
        assert info["freshness"] is None
        assert decide(info, {"relevance": 1.0, "with_genres": 20}, None) == "ignore"

    def test_past_month_best_new_is_stale_and_ignored(self):
        info = compute_freshness(_bp_sample([_bp_track(120)] * 20), NOW)
        assert info["freshness"] == 0.0
        assert ps.is_low_evaluation(info)
        assert decide(info, {"relevance": 1.0, "with_genres": 20}, None) == "ignore"

    def test_current_month_is_fresh(self):
        info = compute_freshness(_bp_sample([_bp_track(10)] * 20), NOW)
        assert info["freshness"] == 1.0
        assert decide(info, {"relevance": 1.0, "with_genres": 20}, None) == "auto"

    def test_window_env_constant_is_used(self, monkeypatch):
        monkeypatch.setattr(ps, "RELEASE_WINDOW_DAYS", 5)
        info = compute_freshness(_bp_sample([_bp_track(10), _bp_track(2)]), NOW)
        assert info["fresh"] == 1

    def test_add_dates_ignored_in_release_window_mode(self):
        # Even if a track carried an add date, the mode reads release dates only.
        track = SampleTrack(
            isrc=None, added_at=NOW - timedelta(days=400), release_date=TODAY
        )
        info = compute_freshness(_bp_sample([track]), NOW)
        assert info["adds_window"] == 1 and info["freshness"] == 1.0


class TestAddedModeUnchanged:
    """Non-regression: a default (Deezer/Tidal) sample keeps the add-date logic."""

    def test_default_mode_is_added(self):
        sample = PlaylistSample(
            source="deezer", external_id="1", title="t", owner=None,
            track_count=0, fans=None,
        )
        assert sample.freshness_mode == ps.FRESHNESS_MODE_ADDED

    def test_tracks_without_add_date_still_ignored(self):
        sample = PlaylistSample(
            source="tidal", external_id="1", title="t", owner=None,
            track_count=2, fans=None,
            tracks=[_bp_track(1), _bp_track(2)],
        )
        assert compute_freshness(sample, NOW) == {
            "adds_window": 0,
            "dated_in_window": 0,
            "fresh": 0,
            "freshness": None,
        }

    def test_release_age_measured_from_add_not_now(self):
        added = NOW - timedelta(days=10)
        sample = PlaylistSample(
            source="deezer", external_id="1", title="t", owner=None,
            track_count=1, fans=None,
            tracks=[SampleTrack(
                isrc=None, added_at=added,
                release_date=added.date() - timedelta(days=55),
            )],
        )
        # 65 days before NOW but 55 before the add → fresh in the added mode.
        assert compute_freshness(sample, NOW)["freshness"] == 1.0


class TestGenreWeights:
    def test_profile_is_the_weights_keys(self, sync_session):
        from models import CatalogEntry, User, UserTrack

        user = User(email="bpw@x.io", username="bpw", google_id="bpwg")
        sync_session.add(user)
        sync_session.flush()
        for i, genres in enumerate([["Techno"], ["Techno", "House"], ["House"],
                                    ["Techno"]]):
            entry = CatalogEntry(
                normalized_key=f"bp-weights-{i}", artist="X", title=f"T{i}",
                genres=genres,
            )
            sync_session.add(entry)
            sync_session.flush()
            sync_session.add(UserTrack(user_id=user.id, catalog_id=entry.id))
        sync_session.commit()

        weights = ps.load_genre_weights(sync_session, now=NOW)
        assert weights == {"Techno": 3, "House": 2}
        assert ps.load_genre_profile(sync_session, now=NOW) == {"Techno", "House"}

    def test_empty(self, sync_session):
        assert ps.load_genre_weights(sync_session, now=NOW) == {}
        assert ps.load_genre_profile(sync_session, now=NOW) == set()


# ── relevant_beatport_genres ─────────────────────────────────────────────────

GENRES_PAGE = {
    "results": [
        {"id": 6, "name": "Techno (Peak Time / Driving)"},
        {"id": 5, "name": "House"},
        {"id": 12, "name": "Deep House"},
        {"id": 90, "name": "Melodic House & Techno"},
        {"id": None, "name": "Broken"},
        {"id": 3, "name": ""},
    ],
    "next": None,
}


class TestRelevantGenres:
    def test_case_and_space_insensitive_and_absent(self, pool):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        result = curation.relevant_beatport_genres(
            None,
            redis_client=_FakeRedis(),
            profile={"house": 5, "  techno   (peak time / driving) ": 9, "Jazz": 50},
        )
        assert result == [(6, "Techno (Peak Time / Driving)"), (5, "House")]

    def test_plain_iterable_profile_ranked_by_name(self, pool):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        result = curation.relevant_beatport_genres(
            None, redis_client=_FakeRedis(), profile={"House", "Deep House"}
        )
        assert result == [(12, "Deep House"), (5, "House")]

    def test_cap_keeps_heaviest(self, pool, monkeypatch):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        profile = {"House": 1, "Deep House": 7, "Melodic House & Techno": 3}
        monkeypatch.setenv("BEATPORT_CHARTS_MAX_GENRES", "2")
        result = curation.relevant_beatport_genres(
            None, redis_client=_FakeRedis(), profile=profile
        )
        assert result == [(12, "Deep House"), (90, "Melodic House & Techno")]
        assert curation.relevant_beatport_genres(
            None, redis_client=_FakeRedis(), profile=profile, max_genres=1
        ) == [(12, "Deep House")]

    def test_default_cap_is_15(self, monkeypatch):
        monkeypatch.delenv("BEATPORT_CHARTS_MAX_GENRES", raising=False)
        assert curation._max_genres() == 15
        monkeypatch.setenv("BEATPORT_CHARTS_MAX_GENRES", "nope")
        assert curation._max_genres() == 15

    def test_cache_miss_fetches_and_writes_7_days(self, pool):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        redis = _FakeRedis()
        curation.relevant_beatport_genres(None, redis_client=redis, profile={"House"})
        assert pool.calls[0][0] == curation.CATALOG_GENRES_PATH
        assert pool.calls[0][1]["per_page"] == 100
        cached = json.loads(redis.store[curation.GENRES_CACHE_KEY])
        assert {"id": 5, "name": "House"} in cached
        assert redis.ex == 7 * 24 * 3600

    def test_cache_hit_makes_no_call(self, pool):
        redis = _FakeRedis(
            {curation.GENRES_CACHE_KEY: json.dumps([{"id": 5, "name": "House"}])}
        )
        result = curation.relevant_beatport_genres(
            None, redis_client=redis, profile={"House"}
        )
        assert result == [(5, "House")]
        assert pool.calls == []

    def test_broken_redis_is_fail_open(self, pool):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        result = curation.relevant_beatport_genres(
            None, redis_client=_BrokenRedis(), profile={"House"}
        )
        assert result == [(5, "House")]

    def test_corrupt_cache_refetches(self, pool):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        redis = _FakeRedis({curation.GENRES_CACHE_KEY: "{not json"})
        assert curation.relevant_beatport_genres(
            None, redis_client=redis, profile={"House"}
        ) == [(5, "House")]
        assert len(pool.calls) == 1

    def test_empty_profile_makes_no_call(self, pool):
        assert curation.relevant_beatport_genres(
            None, redis_client=_FakeRedis(), profile={}
        ) == []
        assert pool.calls == []

    def test_default_profile_from_weights(self, pool, monkeypatch):
        pool.routes[curation.CATALOG_GENRES_PATH] = GENRES_PAGE
        monkeypatch.setattr(ps, "load_genre_weights", lambda session: {"House": 2})
        assert curation.relevant_beatport_genres(
            object(), redis_client=_FakeRedis()
        ) == [(5, "House")]

    def test_stop_error_propagates(self, pool):
        pool.error = BeatportDailyCapReached(0, "/x/")
        with pytest.raises(BeatportDailyCapReached):
            curation.relevant_beatport_genres(
                None, redis_client=_FakeRedis(), profile={"House"}
            )


# ── enumeration ──────────────────────────────────────────────────────────────

LIST = curation.CURATION_PLAYLISTS_PATH


def _item(pid, updated=None, created=None):
    item = {"id": pid, "name": f"PL {pid}", "genre": {"id": 5, "name": "House"}}
    if updated is not None:
        item["updated_date"] = updated
    if created is not None:
        item["created_date"] = created
    return item


class TestEnumeration:
    def test_multi_genre_paginated_dedup_sorted_by_update(self, pool):
        pool.routes.update({
            (LIST, 5, 1): {"results": [_item(10, "2026-12-01T10:00:00-07:00"),
                                       _item(30, "2026-11-20T10:00:00Z")],
                           "next": "p2"},
            (LIST, 5, 2): {"results": [_item(20, "2026-12-04T17:54:44-07:00")],
                           "next": None},
            (LIST, 6, 1): {"results": [_item(30, "2026-11-20T10:00:00Z"),
                                       _item(40, "2026-11-25T00:00:00+00:00"),
                                       {"x": 1}],
                           "next": None},
        })
        ids, skipped = pd.enumerate_beatport_candidates([5, 6], now=NOW)
        assert ids == ["20", "10", "40", "30"]
        assert skipped == 0
        assert [c[1]["genre_id"] for c in pool.calls] == [5, 5, 6]
        assert [c[1]["page"] for c in pool.calls] == [1, 2, 1]

    def test_page_cap_is_not_fatal(self, pool, monkeypatch):
        monkeypatch.setenv("BEATPORT_CURATION_MAX_PAGES", "2")
        pool.routes[(LIST, 1)] = {"results": [_item(1)], "next": "more"}
        pool.routes[(LIST, 2)] = {"results": [_item(2)], "next": "more"}
        assert pd.enumerate_beatport_candidates([5], now=NOW) == (["2", "1"], 0)
        assert len(pool.calls) == 2

    def test_stale_items_skipped_without_extra_call(self, pool):
        pool.routes[(LIST, 1)] = {"results": [
            _item(1, "2026-12-01T00:00:00Z"),
            _item(2, "2026-09-01T00:00:00Z"),  # > 45 days → stale
            _item(3, None, "2026-06-01T00:00:00Z"),  # created fallback, stale
        ], "next": None}
        assert pd.enumerate_beatport_candidates([5], now=NOW) == (["1"], 2)
        assert len(pool.calls) == 1

    def test_no_genre_no_call(self, pool):
        assert pd.enumerate_beatport_candidates([]) == ([], 0)
        assert pool.calls == []


class TestSelectFresh:
    def test_cutoff_and_env_default(self, monkeypatch):
        items = [_item(1, "2026-10-21T12:00:00Z"),  # exactly 45 days: kept
                 _item(2, "2026-10-21T11:59:59Z")]  # just past: stale
        assert pd.select_fresh_beatport_playlists(items, NOW) == (["1"], 1)
        monkeypatch.setattr(pd, "BEATPORT_MAX_AGE_DAYS", 60)
        assert pd.select_fresh_beatport_playlists(items, NOW) == (["1", "2"], 0)
        assert pd.select_fresh_beatport_playlists(items, NOW, 10) == ([], 2)

    def test_created_fallback_and_updated_priority(self):
        items = [
            _item(1, None, "2026-12-03T00:00:00Z"),
            # updated wins over an old created date
            _item(2, "2026-12-04T00:00:00Z", "2025-01-01T00:00:00Z"),
            # garbage updated → created fallback
            _item(3, "not a date", "2026-12-02T00:00:00Z"),
        ]
        assert pd.select_fresh_beatport_playlists(items, NOW) == (["2", "1", "3"], 0)

    def test_undated_kept_last_and_ties_by_id_desc(self):
        same = "2026-12-01T00:00:00Z"
        items = [_item(5), _item(7, same), _item(9), _item(8, same),
                 {"id": "x"}, {"name": "no id"}]
        assert pd.select_fresh_beatport_playlists(items, NOW) == (
            ["8", "7", "9", "5"], 0
        )

    def test_offset_timezones_compared_in_utc(self):
        items = [_item(1, "2026-12-04T17:54:44-07:00"),  # 2026-12-05 00:54 UTC
                 _item(2, "2026-12-05T00:30:00+00:00")]
        assert pd.select_fresh_beatport_playlists(items, NOW)[0] == ["1", "2"]

    def test_stop_error_propagates(self, pool):
        pool.error = BeatportDailyCapReached(0, "/x/")
        with pytest.raises(BeatportDailyCapReached):
            pd.enumerate_beatport_candidates([5])


# ── evaluation ───────────────────────────────────────────────────────────────


class TestEvaluateBeatport:
    def test_sample(self, pool):
        meta_path = curation.CURATION_PLAYLIST_PATH.format(playlist_id="77")
        tracks_path = curation.CURATION_PLAYLIST_TRACKS_PATH.format(playlist_id="77")
        pool.routes[meta_path] = {
            "id": 77, "name": "Best New Techno", "track_count": 3,
            "person": {"name": "Beatport Editors"},
        }
        pool.routes[(tracks_path, 1)] = {
            "results": [
                {"position": 1, "track": {"id": 1, "isrc": " gbaaa2600001 ",
                                          "new_release_date": "2026-11-28",
                                          "publish_date": "2026-11-01"}},
                {"id": 2, "isrc": None, "publish_date": "2026-10-02"},
                {"id": 3, "isrc": "GBAAA2600003"},
            ],
            "next": None,
        }
        sample = pd.evaluate_beatport_playlist("77")
        assert sample.source == "beatport"
        assert sample.external_id == "77"
        assert sample.title == "Best New Techno"
        assert sample.owner == "Beatport Editors"
        assert sample.track_count == 3
        assert sample.fans is None
        assert sample.freshness_mode == FRESHNESS_MODE_RELEASE_WINDOW
        assert [(t.isrc, t.added_at, t.release_date) for t in sample.tracks] == [
            ("GBAAA2600001", None, date(2026, 11, 28)),
            (None, None, date(2026, 10, 2)),
            ("GBAAA2600003", None, None),
        ]

    def test_track_count_falls_back_to_tracks(self, pool):
        tracks_path = curation.CURATION_PLAYLIST_TRACKS_PATH.format(playlist_id="8")
        pool.routes[(tracks_path, 1)] = {"results": [{"id": 1}], "next": None}
        sample = pd.evaluate_beatport_playlist("8")
        assert sample.track_count == 1
        assert sample.owner == "Beatport"

    def test_404_is_gone(self, pool):
        pool.error = BeatportHTTPError(404, "/curation/playlists/9/")
        with pytest.raises(PlaylistGoneError):
            pd.evaluate_beatport_playlist("9")

    def test_stop_is_unavailable(self, pool):
        pool.error = BeatportDailyCapReached(0, "/x/")
        with pytest.raises(BeatportUnavailableError):
            pd.evaluate_beatport_playlist("9")
