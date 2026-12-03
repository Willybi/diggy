"""X3.b — the async Beatport release fallback must require a title match.

`_search_beatport_async` Strategy 3 (release fallback) shares ONE beatport_id
across a release tracklist. It used to return a release's single track blindly
(``if len(tracks) == 1``) or on a loose substring match, stamping the id onto
the wrong recording. These tests drive the real async function with a fake
pool serving Beatport API v4 JSON (E3: the HTML ``__NEXT_DATA__`` pages these
tests used to craft died behind Cloudflare — same intentions, JSON transport,
no network) and assert the tightened, remix-aware matcher.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

# Make the workers package importable (same pattern as test_enrich_candidates.py).
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# redis is not installed in the test env; enrichment.py imports it at module
# load. Save/restore so other test files are not polluted.
_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())

from workers.async_http import BeatportHTTPError  # noqa: E402
from workers.enrichment import _search_beatport_async  # noqa: E402

if _saved_redis is None:
    sys.modules.pop("redis", None)
else:
    sys.modules["redis"] = _saved_redis
del _saved_redis


def _release(release_id=1, name="Some EP", artist="Malugi"):
    return {"id": release_id, "name": name, "artists": [{"id": 5, "name": artist}]}


def _track(track_id, name, mix_name=None):
    return {"id": track_id, "name": name, "mix_name": mix_name, "artists": []}


class _FakeApiPool:
    """Serve API v4 JSON by endpoint; records every (path, params) requested.

    The track search (Strategy 2) always misses, which forces the release
    fallback. ``release_status`` != 200 makes the release tracklist endpoint
    fail with that status, like ``HttpPool.beatport_api_get`` does.
    """

    def __init__(self, releases, tracks, release_status=200):
        self._releases = releases
        self._tracks = tracks
        self._release_status = release_status
        self.calls: list[tuple[str, dict]] = []

    async def beatport_api_get(self, path, params=None):
        params = params or {}
        self.calls.append((path, params))
        if path == "/catalog/search/" and params.get("type") == "tracks":
            return {"tracks": []}
        if path == "/catalog/search/" and params.get("type") == "releases":
            return {"releases": self._releases}
        if path.startswith("/catalog/releases/"):
            if self._release_status != 200:
                raise BeatportHTTPError(self._release_status, path)
            return {"results": self._tracks}
        raise BeatportHTTPError(404, path)

    def release_fetches(self):
        return [p for p, _ in self.calls if p.startswith("/catalog/releases/")]


async def test_rejects_single_non_matching_release_track():
    pool = _FakeApiPool(
        [_release()], [_track(99, "Different Song", "Original Mix")]
    )
    result = await _search_beatport_async(pool, "Honestly", "Malugi", None)
    assert result is None


async def test_rejects_multi_track_release_when_none_match():
    pool = _FakeApiPool(
        [_release()], [_track(1, "Song A"), _track(2, "Song B")]
    )
    result = await _search_beatport_async(pool, "Honestly", "Malugi", None)
    assert result is None


async def test_accepts_matching_release_track():
    pool = _FakeApiPool(
        [_release()], [_track(1, "Baby"), _track(2, "Honestly", "Original Mix")]
    )
    result = await _search_beatport_async(pool, "Honestly", "Malugi", None)
    assert result is not None
    assert result["id"] == 2
    # The tracklist is read by release id on the API (no slug any more).
    assert pool.release_fetches() == ["/catalog/releases/1/tracks/"]


async def test_skips_release_with_mismatched_artist():
    pool = _FakeApiPool(
        [_release(artist="Other")], [_track(2, "Honestly", "Original Mix")]
    )
    result = await _search_beatport_async(pool, "Honestly", "Malugi", None)
    assert result is None
    assert pool.release_fetches() == []


async def test_release_404_resolves_to_not_found_not_error():
    # A 404 on the release tracklist is a DEFINITIVE negative: the search must
    # return None (→ the batch marks the row searched) WITHOUT raising
    # BeatportHTTPError (which would leave it never_tried and loop every drain).
    pool = _FakeApiPool([_release()], [], release_status=404)
    result = await _search_beatport_async(pool, "Honestly", "Malugi", None)
    assert result is None
    assert pool.release_fetches()  # the fetch WAS attempted


async def test_release_outage_still_raises():
    # A 5xx (or any non-404 failure) is a real outage → must still raise so the
    # row stays never_tried and is retried (an outage must not burn an E1
    # attempt). Was a 403 Cloudflare page in the scrape era.
    pool = _FakeApiPool([_release()], [], release_status=503)
    with pytest.raises(BeatportHTTPError):
        await _search_beatport_async(pool, "Honestly", "Malugi", None)


async def test_missing_release_id_skips_doomed_fetch():
    # Scrape-era twin: a blank release name built a guaranteed-404 URL. On the
    # API the id alone addresses the tracklist — a release without an id must
    # skip the fetch entirely (no network call, result None).
    pool = _FakeApiPool([_release(release_id=None)], [_track(2, "Honestly")])
    result = await _search_beatport_async(pool, "Honestly", "Malugi", None)
    assert result is None
    assert pool.release_fetches() == []
