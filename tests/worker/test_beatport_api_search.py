"""E3 (lot L2) — ``_search_beatport_async`` / ``enrich_beatport_batch`` on the
Beatport API v4.

Covers what is NEW with the API (the X3 release-fallback guard and the outage
guard keep their own files):
  * Strategy 1 — an ISRC lookup can return several tracks: only an ISRC-EQUAL
    result may win (never a different ISRC, whatever its title), ties broken by
    the remix-aware exact title, then the artist+title pick, then the first;
  * normalisation of real-shaped v4 payloads (Camelot pair / key-name fallback,
    release label, genre, publish_date, artwork URI);
  * Redis cache keys are VERSIONED — an HTML-era entry is never read back;
  * run-wide stops (429 / no token / daily cap) end the batch: ``aborted`` +
    ``skipped``, and nothing is marked searched (E1).
No network: fake pools, or the real ``HttpPool`` over an ``httpx.MockTransport``.
"""
import asyncio
import contextlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# redis is not installed in the test env; enrichment.py imports it at module
# load. Save/restore so other test files are not polluted.
_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())

import workers.async_http as async_http  # noqa: E402
import workers.enrichment as enrichment_mod  # noqa: E402
from beatport.auth import BeatportAuthError  # noqa: E402
from workers.async_http import (  # noqa: E402
    BeatportAuthUnavailable,
    BeatportDailyCapReached,
    BeatportHTTPError,
    BeatportRateLimited,
    HttpPool,
)
from workers.enrichment import (  # noqa: E402
    _cache_key,
    _search_beatport_async,
    enrich_beatport_batch,
)

if _saved_redis is None:
    sys.modules.pop("redis", None)
else:
    sys.modules["redis"] = _saved_redis
del _saved_redis

from models import CatalogEntry  # noqa: E402

_FIXTURES = os.path.join(os.path.dirname(__file__), "../fixtures/beatport_v4")


def _fixture(name: str) -> dict:
    with open(os.path.join(_FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


class _RoutedPool:
    """Answer ``beatport_api_get`` from canned payloads; records the calls."""

    def __init__(self, isrc=None, tracks=None, releases=None, release_tracks=None):
        self._isrc = isrc or {"results": []}
        self._tracks = tracks or {"tracks": []}
        self._releases = releases or {"releases": []}
        self._release_tracks = release_tracks or {"results": []}
        self.calls: list[tuple[str, dict]] = []

    async def beatport_api_get(self, path, params=None):
        params = params or {}
        self.calls.append((path, params))
        if path == "/catalog/tracks/":
            return self._isrc
        if path == "/catalog/search/":
            return self._tracks if params.get("type") == "tracks" else self._releases
        if path.startswith("/catalog/releases/"):
            return self._release_tracks
        raise BeatportHTTPError(404, path)

    def paths(self):
        return [p for p, _ in self.calls]


class _DictCache:
    """Minimal sync Redis stand-in (get/setex)."""

    def __init__(self, initial=None):
        self.data = dict(initial or {})

    def get(self, key):
        return self.data.get(key)

    def setex(self, key, ttl, value):
        self.data[key] = value


# ── Strategy 1: ISRC lookup with several results ─────────────────────────────

ISRC = "QZAAA2500001"  # shared by 5101 (Original Mix) and 5102 (Extended Mix)


class TestIsrcMultiResults:
    async def test_picks_the_version_the_title_asks_for(self):
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        hit = await _search_beatport_async(
            pool, "Like a Dream (Extended Mix)", "Cofee", ISRC
        )
        assert hit["id"] == 5102
        assert pool.paths() == ["/catalog/tracks/"]  # S1 resolved, no search

    async def test_bare_title_picks_the_original_mix(self):
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        hit = await _search_beatport_async(pool, "Like a Dream", "Cofee", ISRC)
        assert hit["id"] == 5101

    async def test_never_returns_a_different_isrc(self):
        # "Radio Edit" exists ONLY under another ISRC (5199): even though its
        # title is the exact one asked, it is not a candidate. Among the two
        # ISRC-equal results, the validated pick wins.
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        hit = await _search_beatport_async(
            pool, "Like a Dream (Radio Edit)", "Cofee", ISRC
        )
        assert hit["id"] != 5199
        assert hit["isrc"] == ISRC

    async def test_isrc_comparison_ignores_case_and_spaces(self):
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        hit = await _search_beatport_async(
            pool, "Like a Dream (Extended Mix)", "Cofee", " qzaaa2500001 "
        )
        assert hit["id"] == 5102

    async def test_falls_back_to_first_candidate_without_title_match(self):
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        hit = await _search_beatport_async(pool, "", None, ISRC)
        assert hit["id"] == 5101

    async def test_only_foreign_isrcs_falls_through_to_search(self):
        # The lookup returns tracks, none with the requested ISRC → S1 yields
        # nothing and the title search (S2) runs; empty → None.
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        hit = await _search_beatport_async(
            pool, "Like a Dream", "Cofee", "QZAAA2500002"
        )
        assert hit is None
        assert pool.calls[1][0] == "/catalog/search/"
        assert pool.calls[1][1]["type"] == "tracks"

    async def test_isrc_lookup_request_shape(self):
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        await _search_beatport_async(pool, "Like a Dream", "Cofee", ISRC)
        path, params = pool.calls[0]
        assert path == "/catalog/tracks/"
        assert params == {"isrc": ISRC, "per_page": 20}


# ── Strategy 2 + normalisation of a v4 payload ───────────────────────────────


class TestTrackSearchNormalisation:
    async def test_validated_search_hit_is_normalised(self):
        pool = _RoutedPool(tracks=_fixture("search_tracks.json"))
        hit = await _search_beatport_async(
            pool, "Midnight Circuit", "Synthwave Runner", None
        )
        assert hit == {
            "id": 3001,
            "name": "Midnight Circuit",
            "mix_name": "Original Mix",
            "artists": [{"id": 101, "name": "Synthwave Runner"}],
            "bpm": 126,
            "key": "8A",
            "isrc": "GBAAA2400001",
            "label": {"name": "Future Sounds"},
            # C16: genre id kept + sub_genre added (additive). The fixture's
            # sub_genre carries no id → id None.
            "genre": {"id": 5, "name": "House"},
            "sub_genre": {"id": None, "name": "Melodic House & Techno"},
            "release": {
                "name": "Neon Dreams EP",
                "label": {"name": "Future Sounds"},
                "image": {
                    "dynamic_uri": "https://geo-media.beatport.com/image/neon-dreams/{w}x{h}.jpg"
                },
            },
            "publish_date": "2024-03-15",
            "length_ms": 420000,
        }
        _, params = pool.calls[0]
        assert params == {
            "q": "Synthwave Runner Midnight Circuit",
            "type": "tracks",
            "per_page": 10,
        }

    async def test_key_name_fallback_when_no_camelot_pair(self):
        pool = _RoutedPool(tracks=_fixture("search_tracks.json"))
        hit = await _search_beatport_async(
            pool, "Digital Sunrise", "Retro Pulse", None
        )
        assert hit["id"] == 3002
        assert hit["key"] == "5B"  # "Eb Major"

    async def test_track_search_miss_goes_to_release_fallback(self):
        pool = _RoutedPool(
            releases=_fixture("search_releases.json"),
            release_tracks=_fixture("release_tracks.json"),
        )
        hit = await _search_beatport_async(
            pool, "Midnight Circuit (Retro Pulse Remix)", "Synthwave Runner", None
        )
        # S2 track search finds nothing → S3 picks the remix out of the EP
        # (remix-aware exact title, never the original 3001).
        assert hit["id"] == 3003
        assert "/catalog/releases/4001/tracks/" in pool.paths()


# ── Cache keys are versioned (never read an HTML-era entry) ──────────────────


class TestCacheVersioning:
    async def test_html_era_cache_entries_are_ignored(self):
        stale = json.dumps([{"id": 1, "name": "Stale", "isrc": ISRC, "artists": []}])
        cache = _DictCache(
            {
                # Scrape era: the ISRC lookup shared the free-text "tsearch" key.
                _cache_key("tsearch", ISRC): stale,
                _cache_key("tsearch", "Cofee Like a Dream"): stale,
            }
        )
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))

        hit = await _search_beatport_async(
            pool, "Like a Dream", "Cofee", ISRC, rcache=cache
        )

        assert hit["id"] == 5101  # from the API, not the stale entry
        assert pool.paths() == ["/catalog/tracks/"]
        assert _cache_key("isrc2", ISRC) in cache.data

    async def test_versioned_entry_is_served_from_cache(self):
        cache = _DictCache()
        pool = _RoutedPool(isrc=_fixture("isrc_tracks.json"))
        await _search_beatport_async(pool, "Like a Dream", "Cofee", ISRC, rcache=cache)
        await _search_beatport_async(pool, "Like a Dream", "Cofee", ISRC, rcache=cache)
        assert pool.paths() == ["/catalog/tracks/"]  # 2nd lookup = cache hit

    async def test_search_release_and_tracklist_keys_are_versioned(self):
        cache = _DictCache()
        pool = _RoutedPool(
            releases=_fixture("search_releases.json"),
            release_tracks=_fixture("release_tracks.json"),
        )
        q = "Synthwave Runner Midnight Circuit (Retro Pulse Remix)"
        await _search_beatport_async(
            pool, "Midnight Circuit (Retro Pulse Remix)", "Synthwave Runner", None,
            rcache=cache,
        )
        # The track search missed → empty results are never cached (so a miss
        # is re-asked next time); the release search + tracklist hit are.
        assert _cache_key("tsearch2", q) not in cache.data
        assert _cache_key("rsearch2", q) in cache.data
        assert "bp:reltracks2:4001" in cache.data
        assert not any(
            k.startswith(("bp:tsearch:", "bp:rsearch:", "bp:reltracks:"))
            for k in cache.data
        )


# ── enrich_beatport_batch: run-wide stop → aborted / skipped, nothing marked ──


def _make_rows(session, n):
    rows = []
    for i in range(n):
        entry = CatalogEntry(
            title=f"Track {i}",
            artist="Artist",
            normalized_key=f"track {i}|artist",
            has_artwork=True,
        )
        session.add(entry)
        rows.append(entry)
    session.commit()
    return rows


class _StopPool:
    """First call raises ``stop_cls`` for real, every later one short-circuits
    (what ``HttpPool`` does once a stop was recorded)."""

    def __init__(self, stop_cls):
        self._stop_cls = stop_cls
        self.calls = 0
        self.beatport_stop = None

    async def beatport_api_get(self, path, params=None):
        self.calls += 1
        if self.beatport_stop is not None:
            raise self._stop_cls(0, path, short_circuit=True)
        self.beatport_stop = self._stop_cls(0, path)
        raise self.beatport_stop


class _FakeLimiter:
    def __init__(self, concurrency):
        self._sem = asyncio.Semaphore(concurrency)

    def acquire(self, source):
        return self._ctx()

    @contextlib.asynccontextmanager
    async def _ctx(self):
        async with self._sem:
            yield


class _FakeAsyncRedis:
    def __init__(self):
        self.store = {}

    async def incr(self, key):
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def expire(self, key, seconds):
        pass

    async def aclose(self):
        pass


def _assert_none_marked(rows):
    for r in rows:
        assert r.beatport_searched_at is None
        assert r.beatport_search_attempts == 0


class TestBatchAbort:
    async def test_429_through_the_real_pool_stops_the_batch(
        self, sync_session, monkeypatch
    ):
        monkeypatch.setattr(enrichment_mod, "_get_redis", lambda: None)
        monkeypatch.delenv("BEATPORT_DAILY_REQUEST_CAP", raising=False)
        auth = SimpleNamespace(get_access_token=lambda: "tok", invalidate=lambda t: None)
        monkeypatch.setattr(
            async_http,
            "_beatport_auth_module",
            lambda: SimpleNamespace(
                API_BASE="https://api.test/v4",
                USER_AGENT="Mozilla/5.0 (test)",
                get_auth=lambda: auth,
                BeatportAuthError=BeatportAuthError,
            ),
        )
        sent = []

        def handler(request):
            sent.append(request)
            return httpx.Response(429, json={})

        rows = _make_rows(sync_session, 3)
        pool = HttpPool(_FakeLimiter(concurrency=1))
        pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        pool._bp_redis = _FakeAsyncRedis()

        stats = await enrich_beatport_batch(sync_session, rows, pool, None)

        assert len(sent) == 1  # the others never reached Beatport
        assert stats["aborted"] == "rate_limited"
        assert stats["errors"] == 1
        assert stats["skipped"] == 2
        assert stats["not_found"] == 0
        _assert_none_marked(rows)

    @pytest.mark.parametrize(
        "stop_cls, reason",
        [
            (BeatportRateLimited, "rate_limited"),
            (BeatportAuthUnavailable, "auth_unavailable"),
            (BeatportDailyCapReached, "daily_cap"),
        ],
    )
    async def test_each_stop_reason_aborts_cleanly(
        self, sync_session, monkeypatch, stop_cls, reason
    ):
        monkeypatch.setattr(enrichment_mod, "_get_redis", lambda: None)
        rows = _make_rows(sync_session, 4)

        stats = await enrich_beatport_batch(sync_session, rows, _StopPool(stop_cls), None)

        assert stats["aborted"] == reason
        assert stats["errors"] == 1
        assert stats["skipped"] == 3
        assert stats["enriched"] == 0
        _assert_none_marked(rows)

    async def test_already_stopped_pool_skips_without_any_call(
        self, sync_session, monkeypatch
    ):
        monkeypatch.setattr(enrichment_mod, "_get_redis", lambda: None)
        rows = _make_rows(sync_session, 2)
        pool = _StopPool(BeatportDailyCapReached)
        pool.beatport_stop = BeatportDailyCapReached(0, "/catalog/tracks/")

        stats = await enrich_beatport_batch(sync_session, rows, pool, None)

        assert pool.calls == 0
        assert stats["aborted"] == "daily_cap"
        assert stats["skipped"] == 2
        assert stats["errors"] == 0
        _assert_none_marked(rows)

    async def test_nominal_batch_reports_no_abort(self, sync_session, monkeypatch):
        monkeypatch.setattr(enrichment_mod, "_get_redis", lambda: None)
        rows = _make_rows(sync_session, 2)

        stats = await enrich_beatport_batch(sync_session, rows, _RoutedPool(), None)

        assert stats["aborted"] is None
        assert stats["skipped"] == 0
        assert stats["not_found"] == 2
