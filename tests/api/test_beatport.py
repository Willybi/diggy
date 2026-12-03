"""Tests for server/api/beatport/ — client and enrichment logic.

E3 (lot L2): the client reads the Beatport API v4 (JSON) instead of scraping
``__NEXT_DATA__`` pages (dead behind Cloudflare since 2026-11-07). The scrape
normaliser ``_normalize_track`` is gone: its tests now target
``_normalize_api_track`` on v4-shaped payloads, with the SAME expected output
(the dict ``enrich_from_beatport`` consumes is unchanged). ``BeatportClient``
gains transport tests (fake auth + fake HTTP session, no network).
"""
import json
import os
import sys
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
import requests

# Patch infra deps before import
sys.modules.setdefault("boto3", MagicMock())
sys.modules.setdefault("botocore", MagicMock())
sys.modules.setdefault("botocore.client", MagicMock())
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../server/api"))

import beatport.client as client_mod
from beatport.client import (
    BeatportClient,
    _artist_matches,
    _key_to_camelot,
    _normalize_api_release,
    _normalize_api_track,
    _pick_best_track,
    _pick_isrc_track,
    _release_title_matches,
    _title_matches,
)
from beatport.enrich import enrich_from_beatport

_FIXTURES = os.path.join(os.path.dirname(__file__), "../fixtures/beatport_v4")


def _fixture(name: str) -> dict:
    with open(os.path.join(_FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)

# ── _key_to_camelot ──


class TestKeyToCamelot:
    def test_ab_minor(self):
        assert _key_to_camelot("Ab Minor") == "1A"

    def test_b_major(self):
        assert _key_to_camelot("B Major") == "1B"

    def test_a_minor(self):
        assert _key_to_camelot("A Minor") == "8A"

    def test_f_sharp_minor(self):
        assert _key_to_camelot("F# Minor") == "11A"

    def test_a_sharp_major_enharmonic(self):
        assert _key_to_camelot("A# Major") == "6B"

    def test_none(self):
        assert _key_to_camelot(None) is None

    def test_unknown(self):
        assert _key_to_camelot("Z Minor") is None


# ── _normalize_api_track (was _normalize_track on the scrape format) ──


SAMPLE_RAW_TRACK = {
    "id": 19431036,
    "name": "Strobe",
    "mix_name": "Layton Giordani Extended Remix",
    "bpm": 128,
    "key": {"id": 1, "name": "Ab Minor", "camelot_number": 1, "camelot_letter": "A"},
    "isrc": "GBTDG1302861",
    "artists": [{"id": 12345, "name": "deadmau5"}],
    "genre": {"id": 90, "name": "Melodic House & Techno"},
    "release": {
        "id": 4706244,
        "name": "Strobe (Layton Giordani Extended Remix)",
        "label": {"id": 6446, "name": "mau5trap"},
        "image": {
            "dynamic_uri": "https://geo-media.beatport.com/image_size/{w}x{h}/abc.jpg"
        },
    },
    "publish_date": "2024-09-13T00:00:00",
    "length_ms": 451000,
}


class TestNormalizeTrack:
    def test_normalizes_fields(self):
        t = _normalize_api_track(SAMPLE_RAW_TRACK)
        assert t["id"] == 19431036
        assert t["name"] == "Strobe"
        assert t["bpm"] == 128
        assert t["key"] == "1A"
        assert t["isrc"] == "GBTDG1302861"
        assert t["label"]["name"] == "mau5trap"
        assert t["genre"]["name"] == "Melodic House & Techno"
        assert t["publish_date"] == "2024-09-13"
        assert t["release"]["label"]["name"] == "mau5trap"
        assert "abc.jpg" in t["release"]["image"]["dynamic_uri"]
        assert t["length_ms"] == 451000

    def test_handles_missing_genre(self):
        raw = {**SAMPLE_RAW_TRACK, "genre": None}
        t = _normalize_api_track(raw)
        assert t["genre"] is None

    def test_handles_missing_label(self):
        raw = {**SAMPLE_RAW_TRACK, "release": {**SAMPLE_RAW_TRACK["release"], "label": {}}}
        t = _normalize_api_track(raw)
        assert t["label"] is None
        assert t["release"]["label"] is None

    def test_key_falls_back_to_key_name(self):
        raw = {**SAMPLE_RAW_TRACK, "key": {"name": "F# Minor"}}
        assert _normalize_api_track(raw)["key"] == "11A"

    def test_missing_key(self):
        raw = {**SAMPLE_RAW_TRACK, "key": None}
        assert _normalize_api_track(raw)["key"] is None

    def test_publish_date_falls_back_to_new_release_date(self):
        raw = {**SAMPLE_RAW_TRACK, "publish_date": None, "new_release_date": "2024-10-01"}
        assert _normalize_api_track(raw)["publish_date"] == "2024-10-01"

    def test_v4_fixture_search_tracks(self):
        tracks = [_normalize_api_track(t) for t in _fixture("search_tracks.json")["tracks"]]
        assert [t["key"] for t in tracks] == ["8A", "5B"]
        assert tracks[0]["release"]["label"] == {"name": "Future Sounds"}

    def test_normalize_api_release(self):
        rel = _normalize_api_release(_fixture("search_releases.json")["releases"][1])
        assert rel == {
            "id": 4002,
            "name": "Neon Dreams Remixed",
            "artists": [
                {"id": 101, "name": "Synthwave Runner"},
                {"id": 102, "name": "Retro Pulse"},
            ],
        }


# ── enrich_from_beatport ──


def _make_entry(**overrides):
    """Create a mock CatalogEntry with default NULL fields."""
    entry = MagicMock()
    entry.id = overrides.get("id", 1)
    entry.beatport_id = overrides.get("beatport_id", None)
    entry.bpm = overrides.get("bpm", None)
    entry.bpm_source = overrides.get("bpm_source", None)
    entry.key = overrides.get("key", None)
    entry.key_source = overrides.get("key_source", None)
    entry.label = overrides.get("label", None)
    entry.genres = overrides.get("genres", [])
    entry.release_date = overrides.get("release_date", None)
    entry.has_artwork = overrides.get("has_artwork", False)
    entry.scope = overrides.get("scope", None)
    entry.owner_id = overrides.get("owner_id", None)
    return entry


# Normalized format (as returned by _normalize_api_track)
SAMPLE_BP_TRACK = _normalize_api_track(SAMPLE_RAW_TRACK)


class TestEnrichFromBeatport:
    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_fills_all_fields(self, mock_upload):
        entry = _make_entry()
        changed = enrich_from_beatport(entry, SAMPLE_BP_TRACK)

        assert changed is True
        assert entry.beatport_id == "19431036"
        assert entry.bpm == 128.0
        assert entry.bpm_source == "beatport"
        assert entry.key == "1A"
        assert entry.key_source == "beatport"
        assert entry.label == "mau5trap"
        assert entry.genres == ["Melodic House & Techno"]
        assert entry.release_date == date(2024, 9, 13)

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_does_not_overwrite_beatport_bpm(self, mock_upload):
        entry = _make_entry(bpm=140.0, bpm_source="beatport")
        enrich_from_beatport(entry, SAMPLE_BP_TRACK)
        assert entry.bpm == 140.0

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_overwrites_deezer_bpm(self, mock_upload):
        entry = _make_entry(bpm=137.0, bpm_source="deezer")
        enrich_from_beatport(entry, SAMPLE_BP_TRACK)
        assert entry.bpm == 128.0
        assert entry.bpm_source == "beatport"

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_does_not_overwrite_existing_label(self, mock_upload):
        entry = _make_entry(label="Existing Label")
        enrich_from_beatport(entry, SAMPLE_BP_TRACK)
        assert entry.label == "Existing Label"

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_does_not_overwrite_existing_genre(self, mock_upload):
        entry = _make_entry(genres=["Techno"])
        enrich_from_beatport(entry, SAMPLE_BP_TRACK)
        assert entry.genres == ["Techno"]

    @patch("services.image_service.ImageService.upload_from_url", return_value=True)
    def test_uploads_artwork_when_missing(self, mock_upload):
        entry = _make_entry(has_artwork=False)
        s3 = MagicMock()
        enrich_from_beatport(entry, SAMPLE_BP_TRACK, s3=s3)
        assert entry.has_artwork is True
        mock_upload.assert_called_once()

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_skips_artwork_when_already_present(self, mock_upload):
        entry = _make_entry(has_artwork=True)
        s3 = MagicMock()
        enrich_from_beatport(entry, SAMPLE_BP_TRACK, s3=s3)
        mock_upload.assert_not_called()

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_no_change_returns_false(self, mock_upload):
        entry = _make_entry(
            beatport_id="19431036",
            bpm=128.0, bpm_source="beatport",
            key="1A", key_source="beatport",
            label="mau5trap",
            genres=["Melodic House & Techno"],
            release_date=date(2024, 9, 13),
            has_artwork=True,
        )
        changed = enrich_from_beatport(entry, SAMPLE_BP_TRACK)
        assert changed is False

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_handles_missing_key(self, mock_upload):
        track = {**SAMPLE_BP_TRACK, "key": None}
        entry = _make_entry()
        enrich_from_beatport(entry, track)
        assert entry.key is None
        assert entry.key_source is None

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_handles_missing_label(self, mock_upload):
        track = {**SAMPLE_BP_TRACK, "label": None, "release": {"name": "EP", "image": {}}}
        entry = _make_entry()
        enrich_from_beatport(entry, track)
        assert entry.label is None

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_handles_invalid_date(self, mock_upload):
        track = {**SAMPLE_BP_TRACK, "publish_date": "not-a-date"}
        entry = _make_entry()
        enrich_from_beatport(entry, track)
        assert entry.release_date is None


class TestPromotePrivateToShared:
    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_promotes_private_on_beatport_match(self, mock_upload):
        entry = _make_entry(scope="private", owner_id=42)
        changed = enrich_from_beatport(entry, SAMPLE_BP_TRACK)

        assert changed is True
        assert entry.beatport_id == "19431036"
        assert entry.scope == "shared"
        assert entry.owner_id is None

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_keeps_shared_scope(self, mock_upload):
        entry = _make_entry(scope="shared", owner_id=7)
        changed = enrich_from_beatport(entry, SAMPLE_BP_TRACK)

        assert changed is True
        assert entry.scope == "shared"
        assert entry.owner_id == 7  # untouched: promotion only fires for 'private'

    @patch("services.image_service.ImageService.upload_from_url", return_value=False)
    def test_no_change_keeps_private(self, mock_upload):
        # Entry already fully matches the track → changed=False → no promotion.
        entry = _make_entry(
            scope="private",
            owner_id=42,
            beatport_id="19431036",
            bpm=128.0, bpm_source="beatport",
            key="1A", key_source="beatport",
            label="mau5trap",
            genres=["Melodic House & Techno"],
            release_date=date(2024, 9, 13),
            has_artwork=True,
        )
        changed = enrich_from_beatport(entry, SAMPLE_BP_TRACK)

        assert changed is False
        assert entry.scope == "private"
        assert entry.owner_id == 42


# ── _normalize_api_track artists ──


class TestNormalizeTrackArtists:
    def test_extracts_artists(self):
        t = _normalize_api_track(SAMPLE_RAW_TRACK)
        assert t["artists"] == [{"id": 12345, "name": "deadmau5"}]

    def test_handles_missing_artists(self):
        raw = {**SAMPLE_RAW_TRACK}
        del raw["artists"]
        t = _normalize_api_track(raw)
        assert t["artists"] == []


# ── _artist_matches ──


class TestArtistMatches:
    def test_exact_match_case_insensitive(self):
        assert _artist_matches([{"name": "Malugi"}], "MALUGI") is True

    def test_partial_match_bp_in_catalog(self):
        assert _artist_matches([{"name": "Tennis"}], "DJ Tennis") is True

    def test_partial_match_catalog_in_bp(self):
        assert _artist_matches([{"name": "DJ Tennis"}], "Tennis") is True

    def test_feat_split(self):
        assert _artist_matches([{"name": "Malugi"}], "Malugi feat. Sam Harper") is True

    def test_ampersand_split(self):
        assert _artist_matches([{"name": "ArtistA"}], "ArtistA & ArtistB") is True

    def test_no_match(self):
        assert _artist_matches([{"name": "Honest"}], "MALUGI") is False

    def test_none_catalog_artist_always_matches(self):
        assert _artist_matches([{"name": "Anyone"}], None) is True

    def test_empty_catalog_artist_always_matches(self):
        assert _artist_matches([{"name": "Anyone"}], "") is True

    def test_empty_bp_artists_no_match(self):
        assert _artist_matches([], "MALUGI") is False


# ── _pick_best_track ──


class TestTitleMatches:
    def test_exact_match(self):
        assert _title_matches("Honestly", "Honestly") is True

    def test_case_insensitive(self):
        assert _title_matches("HONESTLY", "honestly") is True

    def test_substring_bp_in_catalog(self):
        assert _title_matches("Honestly feat. Sam Harper", "Honestly") is True

    def test_substring_catalog_in_bp(self):
        assert _title_matches("Honestly", "Honestly feat. Sam Harper") is True

    def test_no_match(self):
        assert _title_matches("Baby", "Honestly") is False

    def test_none_values(self):
        assert _title_matches(None, "Honestly") is False
        assert _title_matches("Honestly", None) is False


class TestPickBestTrack:
    def test_picks_matching_artist_and_title(self):
        results = [
            {"name": "Honestly", "artists": [{"name": "Honest"}]},
            {"name": "Baby", "artists": [{"name": "Malugi"}]},
            {"name": "Honestly", "artists": [{"name": "Malugi"}]},
        ]
        picked = _pick_best_track(results, "MALUGI", "Honestly")
        assert picked["name"] == "Honestly"
        assert picked["artists"][0]["name"] == "Malugi"

    def test_skips_wrong_title(self):
        results = [
            {"name": "Honestly", "artists": [{"name": "Honest"}]},
            {"name": "Baby", "artists": [{"name": "Malugi"}]},
            {"name": "Reach Out", "artists": [{"name": "Malugi"}]},
        ]
        assert _pick_best_track(results, "MALUGI", "Honestly") is None

    def test_returns_none_when_no_match(self):
        results = [
            {"name": "Honestly", "artists": [{"name": "Honest"}]},
            {"name": "Something", "artists": [{"name": "Other"}]},
        ]
        assert _pick_best_track(results, "MALUGI", "Honestly") is None

    def test_none_artist_and_no_title_picks_first(self):
        results = [
            {"name": "Track1", "artists": [{"name": "A"}]},
            {"name": "Track2", "artists": [{"name": "B"}]},
        ]
        picked = _pick_best_track(results, None)
        assert picked["name"] == "Track1"

    def test_no_title_filter_matches_artist_only(self):
        results = [
            {"name": "Honestly", "artists": [{"name": "Honest"}]},
            {"name": "Baby", "artists": [{"name": "Malugi"}]},
        ]
        picked = _pick_best_track(results, "MALUGI")
        assert picked["name"] == "Baby"


# ── _release_title_matches (X3.b: strict, remix-aware release matcher) ──


class TestReleaseTitleMatches:
    def test_exact_base_title(self):
        assert _release_title_matches({"name": "Strobe", "mix_name": None}, "Strobe") is True

    def test_original_mix_matches_bare_title(self):
        # "Original Mix" is the default-version marker → stripped on both sides.
        assert (
            _release_title_matches({"name": "Strobe", "mix_name": "Original Mix"}, "Strobe")
            is True
        )

    def test_remix_rejected_for_bare_title(self):
        # Asking for the original must NOT match a remix sharing the release id.
        assert (
            _release_title_matches(
                {"name": "Strobe", "mix_name": "Layton Giordani Remix"}, "Strobe"
            )
            is False
        )

    def test_remix_matches_when_title_asks_for_it(self):
        assert (
            _release_title_matches(
                {"name": "Strobe", "mix_name": "Layton Giordani Remix"},
                "Strobe (Layton Giordani Remix)",
            )
            is True
        )

    def test_different_title_rejected(self):
        assert _release_title_matches({"name": "Baby", "mix_name": None}, "Strobe") is False

    def test_feat_credit_is_noise(self):
        assert (
            _release_title_matches(
                {"name": "Honestly feat. Sam Harper", "mix_name": None}, "Honestly"
            )
            is True
        )

    def test_substring_no_longer_matches(self):
        # Old behaviour matched "Reach" against "Reach Out" (substring); the
        # tightened matcher rejects it.
        assert _release_title_matches({"name": "Reach Out", "mix_name": None}, "Reach") is False

    def test_none_catalog_title(self):
        assert _release_title_matches({"name": "Strobe", "mix_name": None}, None) is False

    def test_missing_bp_name(self):
        assert _release_title_matches({"name": None, "mix_name": "x"}, "Strobe") is False


# ── search_release_fallback (X3.b: no blind single-track guess) ──


class TestSearchReleaseFallback:
    def _releases(self, artist="Malugi"):
        return [{"id": 1, "name": "Some EP", "artists": [{"name": artist}], "tracks": []}]

    def test_rejects_single_non_matching_track(self):
        # A release with ONE track whose title differs must NOT be returned
        # (previously returned blindly via `if len(tracks) == 1`).
        client = BeatportClient()
        with patch.object(client, "search_releases", return_value=self._releases()), patch.object(
            client,
            "get_release_tracks",
            return_value=[{"name": "Different Song", "mix_name": "Original Mix", "id": 99}],
        ):
            assert client.search_release_fallback("Honestly", "Malugi") is None

    def test_rejects_multi_track_when_none_match(self):
        client = BeatportClient()
        with patch.object(client, "search_releases", return_value=self._releases()), patch.object(
            client,
            "get_release_tracks",
            return_value=[
                {"name": "Song A", "mix_name": None, "id": 1},
                {"name": "Song B", "mix_name": None, "id": 2},
            ],
        ):
            assert client.search_release_fallback("Honestly", "Malugi") is None

    def test_accepts_matching_track(self):
        client = BeatportClient()
        with patch.object(client, "search_releases", return_value=self._releases()), patch.object(
            client,
            "get_release_tracks",
            return_value=[
                {"name": "Baby", "mix_name": None, "id": 1},
                {"name": "Honestly", "mix_name": "Original Mix", "id": 2},
            ],
        ):
            picked = client.search_release_fallback("Honestly", "Malugi")
            assert picked["id"] == 2

    def test_picks_remix_not_original_when_title_asks_for_remix(self):
        # EP holds both the original and its remix under one beatport_id; asking
        # for the remix must pick the remix, never the original (old substring
        # logic returned the original "Strobe" first).
        client = BeatportClient()
        with patch.object(
            client,
            "search_releases",
            return_value=[{"id": 7, "name": "Strobe Remixes", "artists": [{"name": "deadmau5"}], "tracks": []}],
        ), patch.object(
            client,
            "get_release_tracks",
            return_value=[
                {"name": "Strobe", "mix_name": "Original Mix", "id": 1},
                {"name": "Strobe", "mix_name": "Layton Giordani Remix", "id": 2},
            ],
        ):
            picked = client.search_release_fallback("Strobe (Layton Giordani Remix)", "deadmau5")
            assert picked["id"] == 2

    def test_skips_release_with_mismatched_artist(self):
        client = BeatportClient()
        with patch.object(
            client, "search_releases", return_value=self._releases(artist="Other")
        ), patch.object(client, "get_release_tracks") as mock_tracks:
            assert client.search_release_fallback("Honestly", "Malugi") is None
            mock_tracks.assert_not_called()


# ── _pick_isrc_track (E3: an ISRC lookup can return several tracks) ──


def _t(track_id, name, mix=None, isrc="QZ1", artist="Cofee"):
    return {"id": track_id, "name": name, "mix_name": mix, "isrc": isrc,
            "artists": [{"name": artist}]}


class TestPickIsrcTrack:
    def test_single_candidate(self):
        assert _pick_isrc_track([_t(1, "A")], "QZ1", "Whatever")["id"] == 1

    def test_never_a_different_isrc(self):
        # Exact title, but another ISRC → not a candidate.
        assert _pick_isrc_track([_t(9, "Song", isrc="QZ9")], "QZ1", "Song") is None

    def test_remix_aware_title_breaks_ties(self):
        results = [_t(1, "Song", "Original Mix"), _t(2, "Song", "Extended Mix")]
        assert _pick_isrc_track(results, "QZ1", "Song (Extended Mix)")["id"] == 2
        assert _pick_isrc_track(results, "QZ1", "Song")["id"] == 1

    def test_validated_pick_then_first_candidate(self):
        results = [_t(1, "Other", artist="X"), _t(2, "Song", "Radio Edit")]
        # No exact title; artist+title substring pick → 2.
        assert _pick_isrc_track(results, "QZ1", "Song (Club Mix)", "Cofee")["id"] == 2
        # Nothing validates → first ISRC-equal candidate (same recording).
        assert _pick_isrc_track(results, "QZ1", "Nope", "Nobody")["id"] == 1

    def test_case_insensitive_isrc(self):
        assert _pick_isrc_track([_t(1, "A", isrc="qz1 ")], "QZ1")["id"] == 1

    def test_empty_isrc(self):
        assert _pick_isrc_track([_t(1, "A")], "") is None


# ── BeatportClient transport (sync, API v4) ──


class _FakeAuth:
    def __init__(self, tokens=("tok-1", "tok-2")):
        self._tokens = list(tokens)
        self.invalidated = []

    def get_access_token(self):
        return self._tokens[0]

    def invalidate(self, token):
        self.invalidated.append(token)
        if self._tokens[0] == token and len(self._tokens) > 1:
            self._tokens.pop(0)


class _FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class _FakeSession:
    """Routes GETs by API path; ``overrides`` = {path: [status, ...]} served first."""

    def __init__(self, routes, overrides=None):
        self._routes = routes
        self._overrides = {k: list(v) for k, v in (overrides or {}).items()}
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("/v4", 1)[1]
        self.calls.append((path, dict(params or {}), headers["Authorization"]))
        pending = self._overrides.get(path)
        if pending:
            return _FakeResponse(pending.pop(0), {})
        key = (path, (params or {}).get("type"))
        body = self._routes.get(key, self._routes.get((path, None)))
        if body is None:
            return _FakeResponse(404, {})
        return _FakeResponse(200, body)


@pytest.fixture
def no_pacing(monkeypatch):
    monkeypatch.setattr(client_mod, "RATE_LIMIT", 0)


def _client(routes, overrides=None, auth=None):
    session = _FakeSession(routes, overrides)
    return BeatportClient(auth=auth or _FakeAuth(), session=session), session


class TestBeatportClientApi:
    def test_isrc_lookup_picks_the_requested_version(self, no_pacing):
        client, session = _client({("/catalog/tracks/", None): _fixture("isrc_tracks.json")})
        hit = client.search_track_by_isrc("QZAAA2500001", "Like a Dream (Extended Mix)")
        assert hit["id"] == 5102
        path, params, bearer = session.calls[0]
        assert params == {"isrc": "QZAAA2500001", "per_page": 20}
        assert bearer == "Bearer tok-1"

    def test_isrc_lookup_without_title_keeps_first_equal_isrc(self, no_pacing):
        client, _ = _client({("/catalog/tracks/", None): _fixture("isrc_tracks.json")})
        assert client.search_track_by_isrc("QZAAA2500001")["id"] == 5101
        assert client.search_track_by_isrc("QZAAA2500002") is None

    def test_validated_search_hit(self, no_pacing):
        client, session = _client(
            {("/catalog/search/", "tracks"): _fixture("search_tracks.json")}
        )
        hit = client.search_track_validated("Midnight Circuit", "Synthwave Runner")
        assert hit["id"] == 3001
        assert hit["key"] == "8A"
        assert session.calls[0][1]["q"] == "Synthwave Runner Midnight Circuit"

    def test_validated_falls_back_to_release_tracklist(self, no_pacing):
        client, session = _client(
            {
                ("/catalog/search/", "tracks"): {"tracks": []},
                ("/catalog/search/", "releases"): _fixture("search_releases.json"),
                ("/catalog/releases/4001/tracks/", None): _fixture("release_tracks.json"),
            }
        )
        hit = client.search_track_validated(
            "Midnight Circuit (Retro Pulse Remix)", "Synthwave Runner"
        )
        assert hit["id"] == 3003
        assert "/catalog/releases/4001/tracks/" in [c[0] for c in session.calls]

    def test_release_404_is_an_empty_tracklist(self, no_pacing):
        client, _ = _client({})
        assert client.get_release_tracks("Gone EP", 999) == []

    def test_other_errors_raise(self, no_pacing):
        client, _ = _client({}, overrides={"/catalog/search/": [503]})
        with pytest.raises(requests.HTTPError):
            client.search_track("Song", "Artist")

    def test_401_invalidates_and_replays_once(self, no_pacing):
        auth = _FakeAuth()
        client, session = _client(
            {("/catalog/search/", "tracks"): _fixture("search_tracks.json")},
            overrides={"/catalog/search/": [401]},
            auth=auth,
        )
        results = client.search_track("Midnight Circuit")
        assert len(results) == 2
        assert auth.invalidated == ["tok-1"]
        assert [c[2] for c in session.calls] == ["Bearer tok-1", "Bearer tok-2"]

    def test_second_401_is_not_replayed_again(self, no_pacing):
        client, session = _client({}, overrides={"/catalog/search/": [401, 401]})
        with pytest.raises(requests.HTTPError):
            client.search_track("Song")
        assert len(session.calls) == 2
