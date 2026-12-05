"""Tests for the playlist-discovery fetch layer (workers/playlist_discovery, C15.0 — L3).

Every I/O is mocked: Deezer through a URL-routed fake ``requests`` on
``source_clients`` (so the real ``_deezer_get`` validation runs), Tidal through
a fake session and a fake ``tidalapi`` module injected per test (tidalapi is a
runtime dep absent from requirements-test.txt).
"""
import os
import sys
import types
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

_SERVER = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

for _mod in ("redis", "redis.exceptions"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

from workers import playlist_discovery as pd  # noqa: E402
from workers import source_clients  # noqa: E402
from workers.source_clients import DeezerQuotaError, PlaylistGoneError  # noqa: E402

API = source_clients.DEEZER_API
GONE = {"error": {"type": "DataException", "message": "no data", "code": 800}}
QUOTA = {"error": {"type": "QuotaException", "message": "quota", "code": 4}}


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(pd, "DEEZER_INTERVAL", 0)


@pytest.fixture
def deezer(monkeypatch):
    """Route Deezer GETs by exact URL; records every URL called."""
    routes: dict[str, dict] = {}
    calls: list[str] = []

    def fake_get(url, timeout=None):
        calls.append(url)
        if url not in routes:
            raise AssertionError(f"unexpected Deezer call {url}")
        return _Resp(routes[url])

    monkeypatch.setattr(
        source_clients,
        "requests",
        SimpleNamespace(get=fake_get, exceptions=requests.exceptions),
    )
    return SimpleNamespace(routes=routes, calls=calls)


# ── Deezer enumeration ────────────────────────────────────────────────────────


def _chart(*users):
    return {"data": [{"id": 900 + i, "user": u} for i, u in enumerate(users)]}


class TestEnumerateDeezer:
    def test_editor_filter_dedup_and_next_pagination(self, deezer, monkeypatch):
        monkeypatch.setattr(pd, "DEEZER_GENRES", ["0", "106"])
        georges = {"id": 752926945, "name": "Georges - Deezer Electronic Editor"}
        laeti = {"id": 2834392844, "name": "Laeti - Deezer Dance & EDM EDITOR"}
        random_user = {"id": 1, "name": "Some Listener"}
        deezer.routes[f"{API}/chart/0/playlists?limit=100"] = _chart(georges, random_user)
        deezer.routes[f"{API}/chart/106/playlists?limit=100"] = _chart(laeti, georges)
        page2 = f"{API}/user/752926945/playlists?limit=200&index=200"
        deezer.routes[f"{API}/user/752926945/playlists?limit=200"] = {
            "data": [{"id": 11}, {"id": 12}],
            "next": page2,
        }
        deezer.routes[page2] = {"data": [{"id": 13}]}
        deezer.routes[f"{API}/user/2834392844/playlists?limit=200"] = {
            "data": [{"id": 12}, {"id": 21}]
        }

        ids = pd.enumerate_deezer_candidates()

        assert ids == ["11", "12", "13", "21"]
        # the non-editor creator is never browsed, each editor only once
        assert not any("/user/1/" in c for c in deezer.calls)
        assert sum("/user/752926945/" in c for c in deezer.calls) == 2

    def test_quota_propagates(self, deezer, monkeypatch):
        monkeypatch.setattr(pd, "DEEZER_GENRES", ["0"])
        deezer.routes[f"{API}/chart/0/playlists?limit=100"] = QUOTA
        with pytest.raises(DeezerQuotaError):
            pd.enumerate_deezer_candidates()

    def test_gone_editor_is_skipped(self, deezer, monkeypatch):
        monkeypatch.setattr(pd, "DEEZER_GENRES", ["0"])
        deezer.routes[f"{API}/chart/0/playlists?limit=100"] = _chart(
            {"id": 5, "name": "A editor"}, {"id": 6, "name": "B Editor"}
        )
        deezer.routes[f"{API}/user/5/playlists?limit=200"] = GONE
        deezer.routes[f"{API}/user/6/playlists?limit=200"] = {"data": [{"id": 7}]}
        assert pd.enumerate_deezer_candidates() == ["7"]


# ── Deezer evaluation ─────────────────────────────────────────────────────────


def _ts(y, m, d):
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp())


class TestEvaluateDeezer:
    def _setup(self, deezer, tracks):
        deezer.routes[f"{API}/playlist/42"] = {
            "id": 42,
            "title": "Electro Bangers",
            "creator": {"name": "Georges - Deezer Electronic Editor"},
            "nb_tracks": len(tracks),
            "fans": 1234,
        }
        deezer.routes[f"{API}/playlist/42/tracks?limit=400"] = {"data": tracks}

    def test_fields_time_add_isrc_and_release_sample(self, deezer, monkeypatch):
        monkeypatch.setattr(pd, "RELEASE_SAMPLE", 2)
        tracks = [
            {"isrc": "frxyz2600001", "time_add": _ts(2026, 11, 1), "album": {"id": 1}},
            {"isrc": " gbabc2600002 ", "time_add": _ts(2026, 12, 1), "album": {"id": 2}},
            {"isrc": "", "time_add": _ts(2026, 12, 3), "album": {"id": 3}},
            {"isrc": "USAAA2600004", "time_add": _ts(2026, 10, 1), "album": {"id": 1}},
        ]
        self._setup(deezer, tracks)
        deezer.routes[f"{API}/album/2"] = {"release_date": "2026-11-28"}
        deezer.routes[f"{API}/album/3"] = {"release_date": "2026-12-01"}

        sample = pd.evaluate_deezer_playlist("42", {})

        assert sample.source == "deezer"
        assert sample.external_id == "42"
        assert sample.title == "Electro Bangers"
        assert sample.owner == "Georges - Deezer Electronic Editor"
        assert sample.track_count == 4
        assert sample.fans == 1234
        assert [t.isrc for t in sample.tracks] == [
            "FRXYZ2600001", "GBABC2600002", None, "USAAA2600004",
        ]
        assert sample.tracks[0].added_at == datetime(2026, 11, 1, tzinfo=timezone.utc)
        # only the 2 most recently added tracks (Dec 3, Dec 1) are dated
        assert [t.release_date for t in sample.tracks] == [
            None, date(2026, 11, 28), date(2026, 12, 1), None,
        ]
        assert f"{API}/album/1" not in deezer.calls

    def test_album_cache_reused_across_tracks_and_playlists(self, deezer, monkeypatch):
        monkeypatch.setattr(pd, "RELEASE_SAMPLE", 15)
        tracks = [
            {"isrc": "A", "time_add": _ts(2026, 12, 1), "album": {"id": 9}},
            {"isrc": "B", "time_add": _ts(2026, 12, 2), "album": {"id": 9}},
        ]
        self._setup(deezer, tracks)
        deezer.routes[f"{API}/album/9"] = {"release_date": "2026-11-30"}
        cache: dict = {}

        pd.evaluate_deezer_playlist("42", cache)
        sample = pd.evaluate_deezer_playlist("42", cache)

        assert deezer.calls.count(f"{API}/album/9") == 1
        assert cache == {"9": date(2026, 11, 30)}
        assert all(t.release_date == date(2026, 11, 30) for t in sample.tracks)

    def test_gone_album_is_undated_not_gone_playlist(self, deezer):
        self._setup(deezer, [{"isrc": "A", "time_add": _ts(2026, 12, 1), "album": {"id": 5}}])
        deezer.routes[f"{API}/album/5"] = GONE
        sample = pd.evaluate_deezer_playlist("42", {})
        assert sample.tracks[0].release_date is None

    def test_playlist_gone_propagates(self, deezer):
        deezer.routes[f"{API}/playlist/42"] = GONE
        with pytest.raises(PlaylistGoneError) as exc_info:
            pd.evaluate_deezer_playlist("42", {})
        assert exc_info.value.external_id == "42"

    def test_quota_propagates_from_album_call(self, deezer):
        self._setup(deezer, [{"isrc": "A", "time_add": _ts(2026, 12, 1), "album": {"id": 5}}])
        deezer.routes[f"{API}/album/5"] = QUOTA
        with pytest.raises(DeezerQuotaError):
            pd.evaluate_deezer_playlist("42", {})


# ── Tidal ─────────────────────────────────────────────────────────────────────


class _ObjectNotFound(Exception):
    pass


class _FakePlaylist:
    def __init__(self, pid, tracks=(), name="Dance Hits", num_tracks=None, creator=None):
        self.id = pid
        self.name = name
        self.num_tracks = num_tracks
        self.creator = creator
        self._tracks = list(tracks)
        self.limits = []

    def tracks(self, limit=None):
        self.limits.append(limit)
        return self._tracks


@pytest.fixture
def fake_tidalapi(monkeypatch):
    mod = types.ModuleType("tidalapi")
    mod.Playlist = _FakePlaylist
    exc_mod = types.ModuleType("tidalapi.exceptions")
    exc_mod.ObjectNotFound = _ObjectNotFound
    mod.exceptions = exc_mod
    monkeypatch.setitem(sys.modules, "tidalapi", mod)
    monkeypatch.setitem(sys.modules, "tidalapi.exceptions", exc_mod)
    return mod


class TestTidal:
    def test_enumerate_keeps_playlists_only_dedup(self, fake_tidalapi, monkeypatch):
        monkeypatch.setattr(pd, "TIDAL_PAGES", ["pages/a", "pages/b"])
        pages = {
            "pages/a": SimpleNamespace(
                categories=[
                    SimpleNamespace(items=[_FakePlaylist("u-1"), SimpleNamespace(id="mix-1")]),
                    SimpleNamespace(),  # a category without items (text block)
                ]
            ),
            "pages/b": SimpleNamespace(
                categories=[SimpleNamespace(items=[_FakePlaylist("u-2"), _FakePlaylist("u-1")])]
            ),
        }
        session = SimpleNamespace(page=SimpleNamespace(get=lambda path: pages[path]))
        assert pd.enumerate_tidal_candidates(session) == ["u-1", "u-2"]

    def test_evaluate_maps_fields(self, fake_tidalapi):
        added = datetime(2026, 12, 1, 10, 0)  # naive → read as UTC
        tracks = [
            SimpleNamespace(
                isrc="nlabc2600001",
                user_date_added=added,
                tidal_release_date=datetime(2026, 11, 27),
                album=SimpleNamespace(release_date=datetime(2020, 1, 1)),
            ),
            SimpleNamespace(
                isrc=None,
                user_date_added=datetime(2026, 12, 2, tzinfo=timezone.utc),
                tidal_release_date=None,
                album=SimpleNamespace(release_date=datetime(2026, 11, 20)),
            ),
        ]
        playlist = _FakePlaylist(
            "u-9", tracks, name="DJ Selector", num_tracks=2,
            creator=SimpleNamespace(name="TIDAL"),
        )
        session = MagicMock()
        session.playlist.return_value = playlist

        sample = pd.evaluate_tidal_playlist(session, "u-9")

        session.playlist.assert_called_once_with("u-9")
        assert playlist.limits == [100]
        assert (sample.source, sample.external_id, sample.title) == ("tidal", "u-9", "DJ Selector")
        assert sample.owner == "TIDAL"
        assert sample.track_count == 2
        assert sample.fans is None
        assert sample.tracks[0].isrc == "NLABC2600001"
        assert sample.tracks[0].added_at == datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        assert sample.tracks[0].release_date == date(2026, 11, 27)
        assert sample.tracks[1].isrc is None
        assert sample.tracks[1].release_date == date(2026, 11, 20)  # album fallback

    def test_object_not_found_raises_playlist_gone(self, fake_tidalapi):
        session = MagicMock()
        session.playlist.side_effect = _ObjectNotFound("gone")
        with pytest.raises(PlaylistGoneError) as exc_info:
            pd.evaluate_tidal_playlist(session, "u-404")
        assert (exc_info.value.source, exc_info.value.external_id) == ("tidal", "u-404")

    def test_http_404_raises_playlist_gone(self, fake_tidalapi):
        session = MagicMock()
        session.playlist.side_effect = requests.exceptions.HTTPError(
            "404", response=MagicMock(status_code=404)
        )
        with pytest.raises(PlaylistGoneError):
            pd.evaluate_tidal_playlist(session, "u-404")

    def test_http_500_propagates_unchanged(self, fake_tidalapi):
        session = MagicMock()
        session.playlist.side_effect = requests.exceptions.HTTPError(
            "500", response=MagicMock(status_code=500)
        )
        with pytest.raises(requests.exceptions.HTTPError):
            pd.evaluate_tidal_playlist(session, "u-500")
