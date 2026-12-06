"""Tests for the playlist-discovery decision core (workers/playlist_scoring, C15.0 — L2).

Pure part: freshness / relevance / decide / score / retirement streak. DB part:
``load_genre_profile`` and ``load_catalog_genres_by_isrc`` against the shared
sync SQLite ``sync_session`` fixture (same path pattern as test_cohort_recompute).
"""
import itertools
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

_SERVER = os.path.join(os.path.dirname(__file__), "../../server")
_SERVER_API = os.path.join(os.path.dirname(__file__), "../../server/api")
for _p in (_SERVER, _SERVER_API):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from models import CatalogEntry, DJSet, SetTrack, User, UserTrack  # noqa: E402
from workers import playlist_scoring as ps  # noqa: E402
from workers.playlist_scoring import (  # noqa: E402
    PlaylistSample,
    SampleTrack,
    compute_freshness,
    compute_relevance,
    decide,
    load_catalog_genres_by_isrc,
    load_genre_profile,
    next_low_streak,
    score,
    should_retire,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def _track(days_ago_added, release_days_before_add=None, isrc=None):
    added = NOW - timedelta(days=days_ago_added) if days_ago_added is not None else None
    release = None
    if release_days_before_add is not None and added is not None:
        release = added.date() - timedelta(days=release_days_before_add)
    return SampleTrack(isrc=isrc, added_at=added, release_date=release)


def _sample(tracks, fans=1000):
    return PlaylistSample(
        source="deezer",
        external_id="123",
        title="New Techno",
        owner="Deezer",
        track_count=len(tracks),
        fans=fans,
        tracks=tracks,
    )


def _fresh(adds, freshness):
    return {"adds_window": adds, "freshness": freshness}


def _rel(with_genres, relevance, matched=None):
    """Relevance info; ``matched`` defaults to ``with_genres`` (all genre-bearing)."""
    return {
        "matched": with_genres if matched is None else matched,
        "with_genres": with_genres,
        "relevance": relevance,
    }


# ── freshness ────────────────────────────────────────────────────────────────
class TestFreshness:
    def test_window_and_share(self):
        tracks = [
            _track(1, 10),  # fresh
            _track(5, 60),  # fresh (boundary: exactly 60 days)
            _track(10, 61),  # stale (61 days)
            _track(29, -3),  # pre-release add → fresh
            _track(31, 0),  # outside the 30-day window
        ]
        info = compute_freshness(_sample(tracks), NOW)
        assert info["adds_window"] == 4
        assert info["dated_in_window"] == 4
        assert info["fresh"] == 3
        assert info["freshness"] == pytest.approx(0.75)

    def test_undated_tracks_count_as_adds_not_in_ratio(self):
        tracks = [_track(1, 5), _track(2), _track(3)]
        info = compute_freshness(_sample(tracks), NOW)
        assert info["adds_window"] == 3
        assert info["dated_in_window"] == 1
        assert info["freshness"] == 1.0

    def test_no_added_at_is_ignored(self):
        info = compute_freshness(_sample([_track(None)]), NOW)
        assert info["adds_window"] == 0
        assert info["freshness"] is None

    def test_no_recent_adds(self):
        info = compute_freshness(_sample([_track(40, 1), _track(100, 1)]), NOW)
        assert info == {
            "adds_window": 0,
            "dated_in_window": 0,
            "fresh": 0,
            "freshness": None,
        }

    def test_window_dated_none_gives_none(self):
        info = compute_freshness(_sample([_track(1), _track(2)]), NOW)
        assert info["adds_window"] == 2
        assert info["freshness"] is None

    def test_naive_added_at_read_as_utc(self):
        naive = SampleTrack(
            isrc=None,
            added_at=(NOW - timedelta(days=2)).replace(tzinfo=None),
            release_date=NOW.date(),
        )
        info = compute_freshness(_sample([naive]), NOW)
        assert info["adds_window"] == 1
        assert info["freshness"] == 1.0


# ── relevance ────────────────────────────────────────────────────────────────
class TestRelevance:
    PROFILE = {"Techno", "House"}

    def test_too_few_matches_is_none(self):
        by_isrc = {f"ISRC{i}": ["Techno"] for i in range(4)}
        info = compute_relevance(list(by_isrc) + ["UNKNOWN"], by_isrc, self.PROFILE)
        assert info["matched"] == 4
        assert info["relevance"] is None

    def test_share(self):
        by_isrc = {
            "A1": ["Techno"],
            "A2": ["House", "Pop"],
            "A3": ["Pop"],
            "A4": [],
            "A5": ["Jazz"],
            "A6": ["Techno"],
        }
        isrcs = ["a1", " A2 ", "A3", "A4", "A5", "A6", "A6", None, "", "ZZ"]
        info = compute_relevance(isrcs, by_isrc, self.PROFILE)
        # A4 is matched but genre-less → out of the denominator (3 / 5).
        assert info["matched"] == 6
        assert info["with_genres"] == 5
        assert info["relevant"] == 3
        assert info["relevance"] == pytest.approx(0.6)

    def test_genreless_tracks_do_not_lower_relevance(self):
        by_isrc = {f"G{i}": ["Techno"] for i in range(5)}
        by_isrc.update({f"N{i}": [] for i in range(20)})
        by_isrc["E0"] = [""]  # an empty genre string is not a genre
        by_isrc["E1"] = None
        info = compute_relevance(list(by_isrc), by_isrc, self.PROFILE)
        assert info["matched"] == 27
        assert info["with_genres"] == 5
        assert info["relevance"] == 1.0

    def test_many_matched_few_with_genres_is_none(self):
        by_isrc = {f"G{i}": ["Techno"] for i in range(4)}
        by_isrc.update({f"N{i}": [] for i in range(50)})
        info = compute_relevance(list(by_isrc), by_isrc, self.PROFILE)
        assert info["matched"] == 54
        assert info["with_genres"] == 4
        assert info["relevance"] is None


# ── decide ───────────────────────────────────────────────────────────────────
class TestDecide:
    def test_ignore_too_few_adds(self):
        assert decide(_fresh(4, 1.0), _rel(50, 1.0), 10**6) == "ignore"

    def test_ignore_unknown_freshness(self):
        assert decide(_fresh(20, None), _rel(50, 1.0), 0) == "ignore"

    def test_auto_at_boundaries(self):
        assert decide(_fresh(5, 0.8), _rel(10, 0.5), 0) == "auto"

    def test_auto_requires_with_genres(self):
        # 9 genre-bearing matches: under both the auto and the candidate floor.
        assert decide(_fresh(5, 0.8), _rel(9, 0.9), 0) == "ignore"

    def test_auto_boundary_on_with_genres_not_matched(self):
        # 50 matched but only 9 genre-bearing → nothing; 10 → auto.
        assert decide(_fresh(5, 0.9), _rel(9, 0.9, matched=50), 0) == "ignore"
        assert decide(_fresh(5, 0.9), _rel(10, 0.9, matched=50), 0) == "auto"

    def test_auto_with_genres_floor_above_candidate_floor(self, monkeypatch):
        # When the auto floor is stricter, the gap in between stays a candidate.
        monkeypatch.setattr(ps, "AUTO_MIN_MATCHED", 20)
        assert decide(_fresh(5, 0.9), _rel(15, 0.9), 0) == "candidate"

    def test_auto_requires_freshness(self):
        assert decide(_fresh(5, 0.79), _rel(50, 0.9), 0) == "candidate"

    def test_auto_requires_relevance(self):
        assert decide(_fresh(5, 0.9), _rel(50, 0.49), 0) == "candidate"

    def test_unknown_relevance_is_ignored(self):
        # Too few matches to judge against the profile → never proposed.
        assert decide(_fresh(5, 0.9), _rel(3, None), 0) == "ignore"
        assert decide(_fresh(30, 1.0), _rel(0, None, matched=0), 10**6) == "ignore"

    def test_candidate_at_boundaries(self):
        assert decide(_fresh(5, 0.5), _rel(50, 0.25), 0) == "candidate"
        assert decide(_fresh(5, 0.5), _rel(10, 0.25), 0) == "candidate"

    def test_candidate_requires_with_genres(self):
        # A perfect ratio on 9 genre-bearing tracks is noise (e.g. a seasonal
        # playlist at relevance 1.00 on 5 tracks).
        assert decide(_fresh(5, 0.6), _rel(9, 1.0), 0) == "ignore"
        assert decide(_fresh(5, 0.6), _rel(9, 1.0, matched=40), 0) == "ignore"

    def test_candidate_with_genres_floor_is_env_tunable(self, monkeypatch):
        monkeypatch.setattr(ps, "CANDIDATE_MIN_WITH_GENRES", 5)
        assert decide(_fresh(5, 0.6), _rel(5, 1.0), 0) == "candidate"

    def test_candidate_freshness_below_floor(self):
        assert decide(_fresh(5, 0.49), _rel(50, 1.0), 0) == "ignore"

    def test_candidate_relevance_below_floor(self):
        assert decide(_fresh(5, 0.9), _rel(50, 0.24), 0) == "ignore"


# ── score ────────────────────────────────────────────────────────────────────
class TestScore:
    def test_deterministic(self):
        a = score(_fresh(10, 0.8), _rel(20, 0.6), 5000)
        b = score(_fresh(10, 0.8), _rel(20, 0.6), 5000)
        assert a == b

    def test_formula(self):
        expected = 0.8 * 0.6 + ps.FANS_BONUS_MAX * min(
            1.0, math.log10(5001) / ps.FANS_LOG_CAP
        )
        assert score(_fresh(10, 0.8), _rel(20, 0.6), 5000) == pytest.approx(
            expected, abs=1e-6
        )

    def test_unknown_relevance_neutral_and_no_fans(self):
        assert score(_fresh(10, 1.0), _rel(2, None), None) == pytest.approx(
            ps.UNKNOWN_RELEVANCE_FACTOR
        )

    def test_unknown_freshness_is_zero_base(self):
        assert score(_fresh(0, None), _rel(20, 1.0), 0) == 0.0

    def test_fans_bonus_capped(self):
        base = 0.5 * 0.5
        assert score(_fresh(10, 0.5), _rel(20, 0.5), 10**12) == pytest.approx(
            base + ps.FANS_BONUS_MAX
        )

    def test_ordering(self):
        hi = score(_fresh(10, 0.9), _rel(20, 0.9), 100)
        lo = score(_fresh(10, 0.6), _rel(20, 0.3), 10**6)
        assert hi > lo


# ── retirement streak ───────────────────────────────────────────────────────
class TestRetirement:
    LOW = _fresh(2, 1.0)  # too few adds
    LOW_FRESH = _fresh(10, 0.4)
    LOW_NONE = _fresh(10, None)
    OK = _fresh(10, 0.7)

    def test_streak_climbs_and_retires_at_4(self):
        streak = 0
        for evaluation in (self.LOW, self.LOW_FRESH, self.LOW_NONE):
            streak = next_low_streak(streak, evaluation)
            assert not should_retire(streak)
        streak = next_low_streak(streak, self.LOW)
        assert streak == 4
        assert should_retire(streak)

    def test_reset_on_good_week(self):
        assert next_low_streak(3, self.OK) == 0
        assert next_low_streak(None, self.LOW) == 1

    def test_boundary_freshness_is_not_low(self):
        assert next_low_streak(2, _fresh(5, 0.5)) == 0

    def test_should_retire_none(self):
        assert not should_retire(None)


# ── DB loaders ───────────────────────────────────────────────────────────────
_n = itertools.count(1)
RECENT = date(2026, 6, 1)
OLD = date(2025, 6, 1)  # > 12 months before NOW


def _catalog(session, genres, isrc=None, hidden=False):
    i = next(_n)
    c = CatalogEntry(
        title=f"T{i}",
        artist="X",
        normalized_key=f"pl-track-{i}",
        genres=genres,
        isrc=isrc,
        hidden_reason="farm_fort" if hidden else None,
    )
    session.add(c)
    session.flush()
    return c


def _set(session, tracks, **fields):
    i = next(_n)
    s = DJSet(title=f"Set {i}", source="trackid", **fields)
    session.add(s)
    session.flush()
    for pos, c in enumerate(tracks):
        session.add(SetTrack(set_id=s.id, catalog_id=c.id, position=pos))
    session.flush()
    return s


class TestGenreProfile:
    def test_profile_sources_and_exclusions(self, sync_session, monkeypatch):
        monkeypatch.setattr(ps, "PROFILE_MIN_SHARE", 0.0001)
        s = sync_session
        i = next(_n)
        user = User(email=f"pl{i}@x.io", username=f"pl{i}", google_id=f"plg{i}")
        s.add(user)
        s.flush()

        lib = _catalog(s, ["Deep House"])
        s.add(UserTrack(user_id=user.id, catalog_id=lib.id))
        lib_hidden = _catalog(s, ["Masked Lib"], hidden=True)
        s.add(UserTrack(user_id=user.id, catalog_id=lib_hidden.id))

        root = _set(s, [_catalog(s, ["Techno"])], played_date=RECENT)
        _set(s, [_catalog(s, ["Event Dated"])], event_date=RECENT, played_date=OLD)
        _set(s, [_catalog(s, ["Child Genre"])], played_date=RECENT, parent_set_id=root.id)
        _set(s, [_catalog(s, ["Unreliable"])], played_date=RECENT, unreliable=True)
        _set(s, [_catalog(s, ["Too Old"])], played_date=OLD)
        _set(s, [_catalog(s, ["Undated"])])
        _set(s, [_catalog(s, ["Masked Set"], hidden=True)], played_date=RECENT)
        _catalog(s, ["Orphan"])  # neither library nor set
        s.flush()

        profile = load_genre_profile(s, now=NOW)
        assert profile == {"Deep House", "Techno", "Event Dated"}

    def test_min_share_filters_rare_genres(self, sync_session, monkeypatch):
        monkeypatch.setattr(ps, "PROFILE_MIN_SHARE", 0.2)
        s = sync_session
        tracks = [_catalog(s, ["Techno"]) for _ in range(9)]
        tracks.append(_catalog(s, ["Techno", "Polka"]))
        _set(s, tracks, played_date=RECENT)
        # weights: Techno 10, Polka 1 → Polka share 1/11 < 0.2
        assert load_genre_profile(s, now=NOW) == {"Techno"}

    def test_empty(self, sync_session):
        assert load_genre_profile(sync_session, now=NOW) == set()


class TestCatalogGenresByIsrc:
    def test_lookup_uppercase_chunked_and_masked(self, sync_session, monkeypatch):
        monkeypatch.setattr(ps, "ISRC_CHUNK_SIZE", 2)
        s = sync_session
        _catalog(s, ["Techno"], isrc="FRAB12300001")
        _catalog(s, [], isrc="FRAB12300002")
        _catalog(s, ["House"], isrc="FRAB12300003")
        _catalog(s, ["Farm"], isrc="GXLE12300004", hidden=True)
        s.flush()

        result = load_catalog_genres_by_isrc(
            s,
            [
                "frab12300001",
                " FRAB12300002 ",
                "FRAB12300003",
                "FRAB12300003",
                "GXLE12300004",
                "NOPE00000000",
                None,
                "",
            ],
        )
        assert result == {
            "FRAB12300001": ["Techno"],
            "FRAB12300002": [],
            "FRAB12300003": ["House"],
        }

    def test_empty_input(self, sync_session):
        assert load_catalog_genres_by_isrc(sync_session, []) == {}
