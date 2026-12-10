"""Tests for the tracklist-line linker (workers/yt_tracklist_match, C14.c L2).

No network: a FAKE pool answers like a fuzzy search engine — it returns a known
track whenever every word of its artist and title appears in the query, WHATEVER
the order. So the reversed query ("artist:<title> track:<artist>") still gets the
real track back, and it is the REAL validators reused by ``match_line``
(``_deezer_hit_matches`` / ``beatport.client`` guards) that must reject the wrong
orientation — exactly the production situation the module relies on.
"""
import asyncio
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# redis is not installed in the test env; enrichment.py imports it at module
# load. Save/restore so other test files are not polluted.
_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())

from workers.async_http import (  # noqa: E402
    BeatportHTTPError,
    BeatportRateLimited,
    DeezerHTTPError,
)
from workers.yt_tracklist import TracklistLine  # noqa: E402
import workers.yt_tracklist_match as ytm  # noqa: E402
from workers.yt_tracklist_match import LineMatch, match_line  # noqa: E402

if _saved_redis is None:
    sys.modules.pop("redis", None)
else:
    sys.modules["redis"] = _saved_redis
del _saved_redis


def _words(text):
    return set(re.findall(r"\w+", (text or "").lower()))


class FakePool:
    """Order-insensitive fake of ``HttpPool.deezer_get`` / ``beatport_api_get``."""

    def __init__(self, deezer=(), beatport=(), deezer_error=None, beatport_error=None):
        self.deezer = list(deezer)
        self.beatport = list(beatport)
        self.deezer_error = deezer_error
        self.beatport_error = beatport_error
        self.deezer_calls = 0
        self.beatport_calls = 0
        self.beatport_paths = []

    async def deezer_get(self, path, params=None):
        self.deezer_calls += 1
        if self.deezer_error is not None:
            raise self.deezer_error
        q = _words((params or {}).get("q"))
        for hit in self.deezer:
            if _words(hit["artist"]["name"]) | _words(hit["title"]) <= q:
                return {"data": [hit]}
        return {"data": []}

    async def beatport_api_get(self, path, params=None):
        self.beatport_calls += 1
        self.beatport_paths.append(path)
        if self.beatport_error is not None:
            raise self.beatport_error
        params = params or {}
        if params.get("type") == "releases":
            return {"releases": []}
        q = _words(params.get("q"))
        found = [
            t
            for t in self.beatport
            if {w for a in t["artists"] for w in _words(a["name"])} | _words(t["name"]) <= q
        ]
        return {"tracks": found, "results": []}


def _line(left, right, kind="clean"):
    return TracklistLine(
        position=1, timecode_ms=0, left=left, right=right, raw=f"{left} - {right}", kind=kind
    )


_DZ_HIT = {"id": 3135556, "title": "Windowlicker", "artist": {"name": "Aphex Twin"}}
_BP_TRACK = {
    "id": 98765,
    "name": "Rawax",
    "mix_name": "Original Mix",
    "artists": [{"id": 1, "name": "Tobias Lueke"}],
}


def _run(coro):
    return asyncio.run(coro)


def test_forward_wins():
    pool = FakePool(deezer=[_DZ_HIT])
    res = _run(match_line(pool, _line("Aphex Twin", "Windowlicker")))
    assert res == LineMatch(
        status="deezer",
        orientation="forward",
        deezer_track_id="3135556",
        matched_artist="Aphex Twin",
        matched_title="Windowlicker",
    )


def test_reverse_wins_when_forward_does_not_validate():
    # "Title - Artist": the engine returns the right track for the forward query
    # too, but the validator rejects it (artist/title swapped) → reverse wins.
    pool = FakePool(deezer=[_DZ_HIT])
    res = _run(match_line(pool, _line("Windowlicker", "Aphex Twin")))
    assert res.status == "deezer"
    assert res.orientation == "reverse"
    assert res.deezer_track_id == "3135556"
    assert pool.deezer_calls >= 2  # the forward pair was searched before the reverse


def test_deezer_fails_then_beatport_rescues():
    pool = FakePool(deezer=[], beatport=[_BP_TRACK])
    res = _run(match_line(pool, _line("Tobias Lueke", "Rawax"), use_beatport=True))
    assert res.status == "beatport"
    assert res.orientation == "forward"
    assert res.beatport_id == "98765"
    assert res.deezer_track_id is None
    assert res.matched_artist == "Tobias Lueke"
    assert res.matched_title == "Rawax (Original Mix)"
    # The validated, normalized payload is carried: no per-track re-read.
    assert res.beatport_track is not None
    assert str(res.beatport_track["id"]) == "98765"
    assert all(not re.search(r"/catalog/tracks/\d+", p) for p in pool.beatport_paths)


def test_beatport_track_ignored_by_equality_and_repr():
    a = LineMatch(status="beatport", beatport_id="1", beatport_track={"id": 1})
    b = LineMatch(status="beatport", beatport_id="1")
    assert a == b
    assert "beatport_track" not in repr(a)


def test_beatport_reverse_orientation():
    pool = FakePool(deezer=[], beatport=[_BP_TRACK])
    res = _run(match_line(pool, _line("Rawax", "Tobias Lueke"), use_beatport=True))
    assert res.status == "beatport"
    assert res.orientation == "reverse"


def test_beatport_disabled_gives_none():
    pool = FakePool(deezer=[], beatport=[_BP_TRACK])
    res = _run(match_line(pool, _line("Tobias Lueke", "Rawax")))
    assert res == LineMatch(status="none")
    assert pool.beatport_calls == 0


@pytest.mark.parametrize(
    "line",
    [
        _line("ID", "ID", kind="id"),
        _line(None, None, kind="unsplit"),
        # clean, but no usable side once cleaned → nothing searched
        _line("🔥", "Windowlicker"),
    ],
)
def test_not_searchable_lines_are_skipped(line):
    pool = FakePool(deezer=[_DZ_HIT])
    res = _run(match_line(pool, line, use_beatport=True))
    assert res == LineMatch(status="skipped")
    assert pool.deezer_calls == 0 and pool.beatport_calls == 0


def test_deezer_http_error_propagates():
    pool = FakePool(deezer_error=DeezerHTTPError(503, "/search"), beatport=[_BP_TRACK])
    with pytest.raises(DeezerHTTPError):
        _run(match_line(pool, _line("Aphex Twin", "Windowlicker"), use_beatport=True))
    assert pool.beatport_calls == 0  # an outage never falls through to Beatport


def test_beatport_stop_error_propagates():
    pool = FakePool(
        deezer=[], beatport_error=BeatportRateLimited(429, "/catalog/search/")
    )
    with pytest.raises(BeatportRateLimited):
        _run(match_line(pool, _line("Tobias Lueke", "Rawax"), use_beatport=True))


def test_beatport_http_error_propagates():
    pool = FakePool(deezer=[], beatport_error=BeatportHTTPError(502, "/catalog/search/"))
    with pytest.raises(BeatportHTTPError):
        _run(match_line(pool, _line("Tobias Lueke", "Rawax"), use_beatport=True))


# ── version guard (correctif 1) ──────────────────────────────────────────────
# The searchers are replaced by SCRIPTED fakes (one answer per call, in order):
# the point is the loop of match_line, not what the X3 validators let through.


class _Scripted:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def deezer(self, pool, artist, title):
        self.calls.append(("deezer", artist, title))
        return self.answers.pop(0)

    async def beatport(self, pool, title, artist, isrc, rcache):
        self.calls.append(("beatport", artist, title))
        return self.answers.pop(0)


def _patch(monkeypatch, deezer=(), beatport=()):
    dz, bp = _Scripted(deezer), _Scripted(beatport)
    monkeypatch.setattr(ytm, "_search_deezer_async", dz.deezer)
    monkeypatch.setattr(ytm, "_search_beatport_async", bp.beatport)
    return dz, bp


def test_version_rejected_deezer_forward_tries_reverse_then_beatport(monkeypatch):
    wrong_dz = {"id": 1, "title": "Aria (Extended Mix)", "artist": {"name": "Argy"}}
    good_bp = {
        "id": 77,
        "name": "Aria",
        "mix_name": "Omiki Remix",
        "artists": [{"name": "Argy"}, {"name": "Omiki"}],
    }
    dz, bp = _patch(monkeypatch, deezer=[wrong_dz, None], beatport=[good_bp])
    res = _run(match_line(object(), _line("Argy", "Aria (Omiki Remix)"), use_beatport=True))
    assert [c[0] for c in dz.calls] == ["deezer", "deezer"]  # forward, then reverse
    assert dz.calls[1][1:] == ("Aria (Omiki Remix)", "Argy")
    assert bp.calls and bp.calls[0][2] == "Aria (Omiki Remix)"
    assert res.status == "beatport" and res.beatport_id == "77"
    assert res.beatport_track is good_bp  # the exact dict that passed the guard
    assert res.matched_title == "Aria (Omiki Remix)"
    assert res.rejected_deezer == 1 and res.rejected_beatport == 0
    assert res.version_rejected == 1


def test_version_rejected_forward_then_reverse_deezer_wins(monkeypatch):
    wrong = {"id": 1, "title": "Aria (Extended Mix)", "artist": {"name": "Argy"}}
    right = {"id": 2, "title": "Aria (Omiki Remix)", "artist": {"name": "Argy"}}
    # "Title - Artist": the forward pair searches title "Argy" — its hit is refused.
    _patch(monkeypatch, deezer=[wrong, right])
    res = _run(match_line(object(), _line("Aria (Omiki Remix)", "Argy")))
    assert res.status == "deezer" and res.deezer_track_id == "2"
    assert res.orientation == "reverse" and res.rejected_deezer == 1


def test_version_rejected_everywhere_gives_none(monkeypatch):
    wrong_dz = {"id": 1, "title": "Aria (Extended Mix)", "artist": {"name": "Argy"}}
    wrong_bp = {"id": 9, "name": "Aria", "mix_name": "Extended Mix", "artists": [{"name": "Argy"}]}
    dz, bp = _patch(monkeypatch, deezer=[wrong_dz, wrong_dz], beatport=[wrong_bp, wrong_bp])
    res = _run(match_line(object(), _line("Argy", "Aria (Omiki Remix)"), use_beatport=True))
    assert res.status == "none"
    assert res.deezer_track_id is None and res.beatport_id is None
    assert (res.rejected_deezer, res.rejected_beatport) == (2, 2)
    assert len(dz.calls) == 2 and len(bp.calls) == 2


def test_compatible_hit_has_no_rejection(monkeypatch):
    hit = {"id": 5, "title": "Demolition (Extended Mix)", "artist": {"name": "X"}}
    _patch(monkeypatch, deezer=[hit])
    res = _run(match_line(object(), _line("X", "Demolition")))
    assert res.status == "deezer" and res.version_rejected == 0
