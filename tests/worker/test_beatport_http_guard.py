"""Regression tests for the Beatport outage guard (A3-02), on the API v4 (E3).

Twin of the Deezer guard (test_tasks_deezer_guard.py / test_enrichment_async.py):
when Beatport replies non-200 (an outage, a 5xx), the async search raises
``BeatportHTTPError`` instead of returning an empty list. ``enrich_beatport_batch``
catches it, counts an ``error``, and does NOT call ``_mark_searched`` — an
outage is not a "not found" and must not burn one of the 3 re-scan attempts,
so the entry stays eligible for the next drain.

Rewritten for E3: the fake pool now answers ``beatport_api_get`` (JSON) instead
of ``beatport_get`` (HTML pages, dead behind Cloudflare since 2026-11-07). The
intentions are unchanged:
  (a) the searcher raises on a non-200 Beatport response;
  (b) the batch degrades cleanly — errors accounted, entry left unmarked — and,
      as a control, a real 200 "not found" DOES mark the entry (proving the
      distinction outage vs. not-found).
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

# Make the workers package importable (same pattern as test_beatport_release_fallback.py).
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# redis is not installed in the test env; enrichment.py imports it at module
# load. Save/restore so other test files collected by pytest are not polluted.
_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())

import workers.enrichment as enrichment_mod  # noqa: E402
from workers.async_http import BeatportHTTPError  # noqa: E402
from workers.enrichment import (  # noqa: E402
    _search_beatport_async,
    enrich_beatport_batch,
)

if _saved_redis is None:
    sys.modules.pop("redis", None)
else:
    sys.modules["redis"] = _saved_redis
del _saved_redis

from models import CatalogEntry  # noqa: E402


class _FakePool:
    """Answer every Beatport API call with a fixed status; records the calls.

    status 200 → an empty-but-valid payload for each endpoint; anything else →
    ``BeatportHTTPError`` (what ``HttpPool.beatport_api_get`` raises).
    """

    def __init__(self, status_code: int):
        self._status_code = status_code
        self.calls: list[tuple[str, dict]] = []

    async def beatport_api_get(self, path, params=None):
        self.calls.append((path, params or {}))
        if self._status_code != 200:
            raise BeatportHTTPError(self._status_code, path)
        return {"tracks": [], "releases": [], "results": []}


def _make_row(session, title="Track", artist="Artist", **overrides):
    entry = CatalogEntry(
        title=title,
        artist=artist,
        normalized_key=f"{title.lower()}|{artist.lower()}",
        has_artwork=overrides.pop("has_artwork", True),  # skips cover upload path
        **overrides,
    )
    session.add(entry)
    session.commit()
    return entry


# ── Volet (a): the searcher raises on a non-200 ──────────────────────────────


class TestSearchBeatportAsyncRaises:
    async def test_non_200_raises_beatport_http_error(self):
        """A 503 during the track search (Strategy 2) raises instead of masking
        the outage as an empty result."""
        pool = _FakePool(503)

        with pytest.raises(BeatportHTTPError) as exc:
            await _search_beatport_async(pool, "Track", "Artist", None)

        assert exc.value.status_code == 503
        # Strategy 2 hit the track search endpoint before failing.
        path, params = pool.calls[0]
        assert path == "/catalog/search/"
        assert params["type"] == "tracks"


# ── Volet (b): the batch degrades cleanly (outage ≠ attempt) ─────────────────


class TestEnrichBeatportBatchOutageGuard:
    async def test_outage_counts_error_and_leaves_unmarked(
        self, sync_session, monkeypatch
    ):
        """A Beatport 503 during enrich_beatport_batch → errors >= 1, and the
        entry keeps beatport_searched_at=None and beatport_search_attempts=0
        (not marked as searched — the outage is retried next drain). A plain
        outage is NOT a run-wide stop: the batch does not report ``aborted``."""
        monkeypatch.setattr(enrichment_mod, "_get_redis", lambda: None)
        entry = _make_row(sync_session)
        pool = _FakePool(503)

        stats = await enrich_beatport_batch(sync_session, [entry], pool, None)

        assert stats["errors"] >= 1
        assert stats["enriched"] == 0
        assert stats["aborted"] is None
        assert entry.beatport_searched_at is None
        assert entry.beatport_search_attempts == 0

    async def test_real_not_found_marks_searched(self, sync_session, monkeypatch):
        """Control: a genuine 200 "not found" (empty result lists) is NOT an
        outage → the entry IS marked, proving the guard distinguishes the two."""
        monkeypatch.setattr(enrichment_mod, "_get_redis", lambda: None)
        entry = _make_row(sync_session)
        pool = _FakePool(200)

        stats = await enrich_beatport_batch(sync_session, [entry], pool, None)

        assert stats["errors"] == 0
        assert stats["not_found"] == 1
        assert entry.beatport_searched_at is not None
        assert entry.beatport_search_attempts == 1
