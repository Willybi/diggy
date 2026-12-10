"""Tests for the C14.c L2 container driver (worker/yt_tracklist_backfill/match_driver).

Covers the driver's own logic, not the matchers (``test_yt_tracklist_match.py``):
the two input READERS (gate corpus, already-parsed ``lines`` format) and the
per-line orchestration ``match_items`` with a FAKE pool — a Deezer outage gives
``status="error"`` (never ``none``), a run-wide Beatport stop turns Beatport off
for the remaining lines while Deezer goes on.

Imports the local-tool module by putting the repo root on sys.path (its server
imports are lazy); ``../../server`` gives the reused workers.* modules. redis is
mocked while ``workers.yt_tracklist_match`` (→ enrichment) is first imported, so
the driver's lazy imports later hit ``sys.modules``.
"""
import asyncio
import json
import os
import sys
from unittest.mock import MagicMock

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "../../")
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
for _p in (_REPO_ROOT, _SERVER_PATH):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())

import workers.yt_tracklist_match  # noqa: E402,F401  (pre-import under the redis mock)
from workers.async_http import BeatportDailyCapReached, DeezerHTTPError  # noqa: E402

from worker.yt_tracklist_backfill.match_driver import (  # noqa: E402
    iter_corpus_lines,
    match_items,
    read_lines_records,
)

if _saved_redis is None:
    sys.modules.pop("redis", None)
else:
    sys.modules["redis"] = _saved_redis
del _saved_redis


# ── lines reader ─────────────────────────────────────────────────────────────


def test_read_lines_records_valid_and_defaults():
    text = "\n".join(
        [
            json.dumps({"set_id": 7, "position": 1, "left": "Aphex Twin", "right": "Xtal", "kind": "clean"}),
            json.dumps({"set_id": 7, "position": 2, "left": "ID", "right": "ID", "kind": "id", "raw": "ID - ID (UR)"}),
            json.dumps({"set_id": 7, "position": 3, "left": None, "right": None, "kind": "unsplit", "raw": "Intro"}),
            "",
        ]
    )
    items, malformed = read_lines_records(text)
    assert malformed == 0
    assert [(m["set_id"], ln.position, ln.kind) for m, ln in items] == [
        (7, 1, "clean"),
        (7, 2, "id"),
        (7, 3, "unsplit"),
    ]
    assert items[0][1].raw == "Aphex Twin - Xtal"  # default raw
    assert items[1][1].raw == "ID - ID (UR)"
    assert items[0][1].timecode_ms is None


def test_read_lines_records_malformed():
    bad = [
        "{not json",
        json.dumps([1, 2]),
        json.dumps({"set_id": True, "position": 1, "left": "a", "right": "b", "kind": "clean"}),
        json.dumps({"set_id": "7", "position": 1, "left": "a", "right": "b", "kind": "clean"}),
        json.dumps({"set_id": 7, "position": None, "left": "a", "right": "b", "kind": "clean"}),
        json.dumps({"set_id": 7, "position": 1, "left": "a", "right": "b", "kind": "weird"}),
        json.dumps({"set_id": 7, "position": 1, "left": "a", "right": "  ", "kind": "clean"}),
        json.dumps({"set_id": 7, "position": 1, "left": 3, "right": "b", "kind": "clean"}),
    ]
    items, malformed = read_lines_records("\n".join(bad))
    assert items == [] and malformed == len(bad)


# ── gate corpus reader ───────────────────────────────────────────────────────

_TRACKLIST = "\n".join(
    [
        "Tracklist:",
        "00:00 Aphex Twin - Xtal",
        "04:10 Windowlicker - Aphex Twin",
        "09:00 ID - ID",
        "12:30 Bicep - Glue",
        "16:45 Intro",
        "20:00 Burial - Archangel",
    ]
)


def test_iter_corpus_lines():
    corpus = "\n".join(
        [
            json.dumps(
                {
                    "group": "B",
                    "set_id": 1,
                    "video_id": "abc",
                    "video": {"description": _TRACKLIST},
                    "comments": [],
                }
            ),
            json.dumps(
                {
                    "group": "A",
                    "set_id": 2,
                    "video_id": "def",
                    "video": {"description": "no list here"},
                    "comments": [{"text": "great set!", "published_at": None}],
                }
            ),
            "{oops",
            json.dumps({"group": "A", "set_id": 3}),  # no video → malformed
        ]
    )
    items, counts = iter_corpus_lines(corpus)
    assert counts == {"videos": 2, "videos_with_tracklist": 1, "malformed": 2}
    assert len(items) == 6
    meta, first = items[0]
    assert meta == {"set_id": 1, "video_id": "abc", "group": "B", "origin": "description", "mode": "timed"}
    assert (first.left, first.right, first.kind) == ("Aphex Twin", "Xtal", "clean")
    assert [ln.kind for _, ln in items].count("clean") == 4


# ── per-line orchestration ───────────────────────────────────────────────────


class FakePool:
    """Deezer: hits by exact (artist, title), outage on a poisoned word.
    Beatport: always a run-wide stop."""

    def __init__(self, hits, poison=None):
        self.hits = hits
        self.poison = poison
        self.beatport_calls = 0

    async def deezer_get(self, path, params=None):
        q = (params or {}).get("q", "")
        if self.poison and self.poison in q:
            raise DeezerHTTPError(502, path)
        for hit in self.hits:
            if hit["artist"]["name"] in q and hit["title"] in q:
                return {"data": [hit]}
        return {"data": []}

    async def beatport_api_get(self, path, params=None):
        self.beatport_calls += 1
        raise BeatportDailyCapReached(0, path)


def _items(pairs):
    text = "\n".join(
        json.dumps({"set_id": 1, "position": i, "left": a, "right": b, "kind": "clean"})
        for i, (a, b) in enumerate(pairs, start=1)
    )
    items, _ = read_lines_records(text)
    return items


def test_match_items_deezer_error_and_beatport_stop():
    hits = [{"id": 11, "title": "Xtal", "artist": {"name": "Aphex Twin"}}]
    items = _items(
        [
            ("Unknown Act", "Nothing Here"),  # Deezer miss → Beatport → STOP
            ("Aphex Twin", "Xtal"),  # Deezer hit
            ("Another Act", "Still Nothing"),  # Deezer miss, Beatport now off
            ("Poison Act", "Boom"),  # Deezer outage → error
        ]
    )
    out = []
    stats = asyncio.run(
        match_items(items, FakePool(hits, poison="Poison"), use_beatport=True, emit=out.append, concurrency=1)
    )
    by_pos = {r["position"]: r for r in out}
    assert by_pos[1]["status"] == "none" and by_pos[1]["beatport_tried"] is False
    assert by_pos[2]["status"] == "deezer" and by_pos[2]["deezer_track_id"] == "11"
    assert by_pos[3]["status"] == "none" and by_pos[3]["beatport_tried"] is False
    assert by_pos[4]["status"] == "error" and by_pos[4]["error"] == "deezer"
    assert stats["beatport_stop_reason"] == "daily_cap"
    assert stats["error_deezer"] == 1 and stats["deezer"] == 1 and stats["none"] == 2
    assert stats["lines"] == 4


def test_match_items_beatport_tried_flag_without_stop():
    class NoHitBeatport(FakePool):
        async def beatport_api_get(self, path, params=None):
            self.beatport_calls += 1
            return {"tracks": [], "releases": [], "results": []}

    pool = NoHitBeatport([])
    out = []
    stats = asyncio.run(
        match_items(_items([("A", "B")]), pool, use_beatport=True, emit=out.append, concurrency=1)
    )
    assert out[0]["status"] == "none" and out[0]["beatport_tried"] is True
    assert pool.beatport_calls > 0
    assert stats["beatport_stop_reason"] is None


def test_match_items_reports_version_rejections(monkeypatch):
    """The guard's discard counts reach the NDJSON record and the run stats."""
    import workers.yt_tracklist_match as ytm

    async def fake_match_line(pool, line, *, use_beatport=False, rcache=None):
        if line.position == 1:
            return ytm.LineMatch(status="none", rejected_deezer=2, rejected_beatport=1)
        return ytm.LineMatch(
            status="deezer", orientation="forward", deezer_track_id="5", rejected_deezer=1
        )

    monkeypatch.setattr(ytm, "match_line", fake_match_line)
    out = []
    stats = asyncio.run(
        match_items(_items([("A", "B"), ("C", "D")]), None, use_beatport=True, emit=out.append, concurrency=1)
    )
    by_pos = {r["position"]: r for r in out}
    assert by_pos[1]["version_rejected"] == 3
    assert by_pos[1]["version_rejected_by"] == {"deezer": 2, "beatport": 1}
    assert by_pos[2]["version_rejected"] == 1 and by_pos[2]["status"] == "deezer"
    assert stats["version_rejected_deezer"] == 3 and stats["version_rejected_beatport"] == 1


def test_error_record_has_zero_version_rejected():
    from worker.yt_tracklist_backfill.match_driver import line_record

    (meta, line), = _items([("A", "B")])
    rec = line_record(meta, line, None, beatport_tried=False, error="deezer")
    assert rec["status"] == "error" and rec["version_rejected"] == 0



# ── lines mode (stock catch-up, L5b) ─────────────────────────────────────────


def _pull_text(rows):
    return "\n".join(
        json.dumps({"set_track_id": st, "set_id": sid, "position": pos,
                    "raw_artist": a, "raw_title": t})
        for st, sid, pos, a, t in rows
    )


def test_read_pull_records_rebuilds_lines_like_the_task():
    from worker.yt_tracklist_backfill.match_driver import (
        is_pull_format,
        read_pull_records,
    )

    text = _pull_text([(10, 1, 1, "Bicep", "Glue"), (11, 1, None, "Solo", None)])
    text += "\nnot json\n" + json.dumps({"set_track_id": True, "set_id": 1})
    assert is_pull_format(text)
    assert not is_pull_format(json.dumps({"set_id": 1, "kind": "clean"}))
    items, malformed = read_pull_records(text)
    assert malformed == 2
    (meta1, line1), (meta2, line2) = items
    assert meta1 == {"set_track_id": 10, "set_id": 1, "raw_artist": "Bicep", "raw_title": "Glue"}
    assert (line1.kind, line1.left, line1.right, line1.position) == ("clean", "Bicep", "Glue", 1)
    assert meta2["raw_title"] is None and line2.position == 0


class _PullPool:
    """``/track/{id}`` payloads by id; an Exception value is raised."""

    def __init__(self, tracks=None):
        self.tracks = tracks or {}
        self.beatport_stop = None
        self.paths = []

    async def deezer_get(self, path, params=None):
        self.paths.append(path)
        value = self.tracks[path.rsplit("/", 1)[-1]]
        if isinstance(value, Exception):
            raise value
        return value

    async def beatport_api_get(self, path, params=None):  # never reached (matcher faked)
        raise AssertionError("unexpected Beatport read")


def _run_pull(monkeypatch, script, pool, *, use_beatport=True, rows=None):
    """``script[raw_artist]`` = LineMatch | exception | callable(use_beatport)."""
    import workers.yt_tracklist_match as ytm

    from worker.yt_tracklist_backfill.match_driver import (
        match_pull_items,
        read_pull_records,
    )

    calls = []

    async def fake_match_line(pool_, line, *, use_beatport=False, rcache=None):
        calls.append((line.left, use_beatport))
        value = script[line.left]
        if callable(value) and not isinstance(value, ytm.LineMatch):
            value = value(use_beatport)
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(ytm, "match_line", fake_match_line)
    items, _ = read_pull_records(_pull_text(rows))
    out = []
    stats = asyncio.run(
        match_pull_items(items, pool, use_beatport=use_beatport, emit=out.append, concurrency=1)
    )
    return {r["raw_artist"]: r for r in out}, stats, calls


def test_match_pull_items_deezer_payload_joined(monkeypatch):
    import workers.yt_tracklist_match as ytm

    full = {"id": 111, "title": "Glue", "isrc": "GB0000000001", "artist": {"name": "Bicep"}}
    pool = _PullPool({"111": full, "222": {"error": {"code": 800}}})
    script = {
        "Bicep": ytm.LineMatch(status="deezer", orientation="reverse", deezer_track_id="111",
                               matched_artist="Bicep", matched_title="Glue", rejected_deezer=1),
        "Gone": ytm.LineMatch(status="deezer", deezer_track_id="222"),
        "Nope": ytm.NOT_FOUND,
        "Skip": ytm.SKIPPED,
    }
    rows = [(10, 1, 1, "Bicep", "Glue"), (11, 1, 2, "Gone", "X"),
            (12, 1, 3, "Nope", "Y"), (13, 2, 1, "Skip", "Z")]
    out, stats, _ = _run_pull(monkeypatch, script, pool, use_beatport=False, rows=rows)

    rec = out["Bicep"]
    assert rec["status"] == "deezer" and rec["deezer_track"] == full
    assert rec["orientation"] == "reverse" and rec["beatport_track"] is None
    assert (rec["set_track_id"], rec["set_id"], rec["raw_title"]) == (10, 1, "Glue")
    assert rec["version_rejected"] == 1
    assert out["Gone"]["status"] == "error" and out["Gone"]["error"] == "fetch"
    assert out["Gone"]["deezer_track"] is None
    assert out["Nope"]["status"] == "none" and out["Skip"]["status"] == "skipped"
    assert (stats["deezer"], stats["error"], stats["none"], stats["skipped"]) == (1, 1, 1, 1)
    assert "/track/111" in pool.paths


def test_match_pull_items_beatport_payload(monkeypatch):
    import workers.yt_tracklist_match as ytm

    payload = {"id": 999, "name": "Aria", "mix_name": "Omiki Remix", "artists": [{"name": "Artbat"}]}
    script = {"Artbat": ytm.LineMatch(status="beatport", beatport_id="999", beatport_track=payload),
              "NoPayload": ytm.LineMatch(status="beatport", beatport_id="1")}
    out, _, _ = _run_pull(monkeypatch, script, _PullPool(),
                          rows=[(10, 1, 1, "Artbat", "Aria"), (11, 1, 2, "NoPayload", "B")])
    assert out["Artbat"]["status"] == "beatport" and out["Artbat"]["beatport_track"] == payload
    assert out["Artbat"]["deezer_track"] is None
    assert out["NoPayload"]["status"] == "error"


def test_match_pull_items_outage_is_error_never_none(monkeypatch):
    import workers.yt_tracklist_match as ytm

    script = {"Down": DeezerHTTPError(503, "/search"),
              "Boom": RuntimeError("timeout"),
              "Ok": ytm.NOT_FOUND}
    out, stats, _ = _run_pull(monkeypatch, script, _PullPool(), use_beatport=False,
                              rows=[(1, 1, 1, "Down", "A"), (2, 1, 2, "Boom", "B"),
                                    (3, 1, 3, "Ok", "C")])
    assert out["Down"]["status"] == "error" and out["Down"]["error"] == "deezer"
    assert out["Boom"]["status"] == "error"
    assert out["Ok"]["status"] == "none"
    assert stats["error_deezer"] == 1 and stats["error"] == 2


def test_match_pull_items_beatport_stop_turns_misses_into_errors(monkeypatch):
    import workers.yt_tracklist_match as ytm

    script = {
        "Stop": BeatportDailyCapReached(0, "/catalog/search"),
        # after the stop: Deezer still links, a Deezer miss is an ERROR (no 2nd resort)
        "After": lambda bp: ytm.NOT_FOUND,
        "Linked": lambda bp: ytm.LineMatch(status="deezer", deezer_track_id="7"),
    }
    pool = _PullPool({"7": {"id": 7, "title": "T"}})
    out, stats, calls = _run_pull(monkeypatch, script, pool,
                                  rows=[(1, 1, 1, "Stop", "A"), (2, 1, 2, "After", "B"),
                                        (3, 1, 3, "Linked", "C")])
    assert out["Stop"]["status"] == "error" and out["Stop"]["error"] == "beatport_stopped"
    assert out["After"]["status"] == "error" and out["After"]["error"] == "beatport_stopped"
    assert out["Linked"]["status"] == "deezer"
    assert calls == [("Stop", True), ("After", False), ("Linked", False)]
    assert stats["beatport_stop_reason"] is not None
    assert stats["error_beatport_stopped"] == 2


def test_match_pull_items_stop_recorded_on_pool(monkeypatch):
    """A stop swallowed inside the searcher, recorded on the pool, is honoured."""
    import workers.yt_tracklist_match as ytm

    pool = _PullPool()
    pool.beatport_stop = BeatportDailyCapReached(0, "/x")
    out, stats, _ = _run_pull(monkeypatch, {"Miss": ytm.NOT_FOUND}, pool,
                              rows=[(1, 1, 1, "Miss", "A")])
    assert out["Miss"]["status"] == "error"
    assert stats["beatport_stop_reason"] is not None

    # Beatport never wanted: a miss is a plain none, whatever the pool says.
    out, _, _ = _run_pull(monkeypatch, {"Miss": ytm.NOT_FOUND}, pool, use_beatport=False,
                          rows=[(1, 1, 1, "Miss", "A")])
    assert out["Miss"]["status"] == "none"
