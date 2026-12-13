"""C16 L4 — local tool worker/genre_backfill/backfill_album_genres.py.

Stdlib module, imported from the repo root (same pattern as
test_set_artist_backfill_stdout.py). Network (Deezer transport) and the ssh-psql
channel are mocked: pull query construction, fetch (album read once, code 4
back-off, checkpoint resume, shard), push wiring. Each test uses its own tmp_path
→ parallel-safe.
"""

import json
import os
import sys

import pytest

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "../../")
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from worker.genre_backfill import backfill_album_genres as bag  # noqa: E402


class FakeTransport:
    """Serves /album/{id} and /track/{id} from dicts; records every URL."""

    def __init__(self, albums=None, tracks=None, quota_first=0):
        self.albums = albums or {}
        self.tracks = tracks or {}
        self.quota_left = quota_first
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if self.quota_left:
            self.quota_left -= 1
            return {"error": {"code": 4, "message": "Quota limit exceeded"}}
        path = url.replace(bag.DEEZER_API, "")
        kind, _, ident = path.strip("/").partition("/")
        table = self.albums if kind == "album" else self.tracks
        if ident in table:
            value = table[ident]
            if isinstance(value, Exception):
                raise value
            return value
        return {"error": {"code": 800, "message": "no data"}}


def _client(transport):
    sleeps = []
    client = bag.DeezerClient(
        rate=0, transport=transport, sleep=sleeps.append, clock=lambda: 0.0
    )
    client.sleeps = sleeps
    return client


def _write_csv(path, header, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(",".join(header) + "\n")
        for r in rows:
            f.write(",".join(str(x) for x in r) + "\n")


def _workdir(tmp_path, albums=(), tracks=(), known=()):
    _write_csv(tmp_path / bag.ALBUMS_TODO, ["id", "deezer_album_id"], albums)
    _write_csv(tmp_path / bag.TRACKS_TODO, ["id", "deezer_id"], tracks)
    _write_csv(tmp_path / bag.ALBUMS_KNOWN, ["deezer_album_id"], [(k,) for k in known])
    return str(tmp_path)


def _facts(workdir):
    out = []
    for name in sorted(os.listdir(os.path.join(workdir, bag.OUT_DIR))):
        if name.endswith(".ndjson"):
            with open(os.path.join(workdir, bag.OUT_DIR, name), encoding="utf-8") as f:
                out += [json.loads(line) for line in f if line.strip()]
    return out


def _album(title="Alb", genres=("Dance",)):
    payload = {"id": 1, "title": title, "record_type": "album",
               "release_date": "2026-01-01", "label": "L"}
    if genres is not None:
        payload["genres"] = {"data": [{"name": g} for g in genres]}
    return payload


# ── pull ─────────────────────────────────────────────────────────────────────


class TestPullQueries:
    def test_albums_todo_query(self):
        q = bag.build_albums_todo_query()
        assert "a.deezer_genres IS NULL" in q
        assert "a.deezer_album_id IS NOT NULL" in q
        assert "c.hidden_reason IS NULL" in q
        assert "c.genre_source IS DISTINCT FROM 'beatport'" in q
        assert q.startswith("COPY (") and "FORMAT csv, HEADER true" in q

    def test_tracks_todo_query(self):
        q = bag.build_tracks_todo_query()
        assert "c.hidden_reason IS NULL" in q
        assert "c.genre_source IS DISTINCT FROM 'beatport'" in q
        assert "c.deezer_id ~ '^[0-9]+$'" in q
        assert "NOT EXISTS" in q and "catalog_albums" in q

    def test_albums_known_query(self):
        assert "a.deezer_genres IS NOT NULL" in bag.build_albums_known_query()

    def test_pull_writes_csvs_via_runner(self, tmp_path):
        seen = []

        def runner(sql):
            seen.append(sql)
            return "id,deezer_album_id\n1,10\n2,20\n"

        counts = bag.pull(str(tmp_path), runner=runner)
        assert len(seen) == 3
        assert counts[bag.ALBUMS_TODO] == 2
        assert (tmp_path / bag.TRACKS_TODO).exists()

    def test_parse_shard(self):
        assert bag.parse_shard("1/3") == (1, 3)
        assert bag.parse_shard(None) is None
        for bad in ("3/3", "x", "1/0", "1/2/3"):
            with pytest.raises(ValueError):
                bag.parse_shard(bad)


# ── Deezer client ────────────────────────────────────────────────────────────


class TestDeezerClient:
    def test_quota_code_backs_off_then_succeeds(self):
        t = FakeTransport(albums={"10": _album()}, quota_first=2)
        c = _client(t)
        assert c.get("/album/10")[0] == "ok"
        assert len(t.urls) == 3
        assert c.sleeps == [bag.QUOTA_BACKOFF_SECONDS * 1, bag.QUOTA_BACKOFF_SECONDS * 2]

    def test_quota_exhausted(self):
        c = _client(FakeTransport(quota_first=99))
        assert c.get("/album/10") == ("quota", None)
        assert c.calls == bag.MAX_ATTEMPTS

    def test_network_error_then_error(self):
        c = _client(FakeTransport(albums={"10": OSError("boom")}))
        assert c.get("/album/10") == ("error", None)

    def test_not_found(self):
        assert _client(FakeTransport()).get("/album/10") == ("not_found", None)

    def test_pacing(self):
        clock = iter([0.0, 0.2, 1.0])
        sleeps = []
        c = bag.DeezerClient(rate=1.0, transport=FakeTransport(albums={"1": {}}),
                             sleep=sleeps.append, clock=lambda: next(clock))
        c.get("/album/1")
        c.get("/album/1")
        assert sleeps == [pytest.approx(0.8)]

    def test_album_genres_semantics(self):
        assert bag.album_genres(_album(genres=("A", "B", "A"))) == ["A", "B"]
        assert bag.album_genres(_album(genres=())) == []
        assert bag.album_genres(_album(genres=None)) is None


# ── fetch ────────────────────────────────────────────────────────────────────


class TestFetch:
    def test_albums_and_tracks_album_read_once(self, tmp_path):
        wd = _workdir(
            tmp_path,
            albums=[(1, 10)],
            tracks=[(100, 1000), (101, 1001), (102, 1002)],
            known=["30"],
        )
        t = FakeTransport(
            albums={"10": _album("Ten"), "20": _album("Twenty", genres=())},
            tracks={
                "1000": {"id": 1000, "album": {"id": 20}},
                "1001": {"id": 1001, "album": {"id": 20}},  # same album → not re-read
                "1002": {"id": 1002, "album": {"id": 30}},  # known in prod → not read
            },
        )
        stats = bag.fetch(wd, client=_client(t))

        album_urls = [u for u in t.urls if "/album/" in u]
        assert album_urls == [f"{bag.DEEZER_API}/album/10", f"{bag.DEEZER_API}/album/20"]
        assert stats["albums_fetched"] == 2
        assert stats["tracks_linked"] == 3
        facts = _facts(wd)
        kinds = [(f["kind"], f.get("deezer_album_id")) for f in facts]
        # album fact precedes its first link
        assert kinds.index(("album", "20")) < kinds.index(("track_album", "20"))
        twenty = next(f for f in facts if f["kind"] == "album" and f["deezer_album_id"] == "20")
        assert twenty["album"]["genres"] == []
        assert twenty["album"]["title"] == "Twenty"
        link = next(f for f in facts if f.get("catalog_id") == 102)
        assert link == {"kind": "track_album", "catalog_id": 102,
                        "deezer_track_id": "1002", "deezer_album_id": "30"}

    def test_resume_by_checkpoint(self, tmp_path):
        wd = _workdir(tmp_path, albums=[(1, 10), (2, 11)], tracks=[(100, 1000)])
        t1 = FakeTransport(albums={"10": _album()}, tracks={"1000": {"album": {"id": 10}}})
        first = bag.fetch(wd, client=_client(t1))
        assert first["albums_not_found"] == 1  # album 11 → 800, checkpointed

        t2 = FakeTransport(albums={"10": _album()})
        second = bag.fetch(wd, client=_client(t2))
        assert t2.urls == []  # nothing redone
        assert second["albums_skipped"] == 2 and second["tracks_skipped"] == 1
        assert len(_facts(wd)) == 2  # 1 album fact + 1 link, not duplicated

    def test_transient_error_is_retried_next_run(self, tmp_path):
        wd = _workdir(tmp_path, albums=[(1, 10)])
        bag.fetch(wd, client=_client(FakeTransport(quota_first=99)))
        assert _facts(wd) == []
        t = FakeTransport(albums={"10": _album()})
        stats = bag.fetch(wd, client=_client(t))
        assert stats["albums_fetched"] == 1

    def test_shard_and_limit(self, tmp_path):
        wd = _workdir(tmp_path, albums=[(1, 10), (2, 20), (3, 30), (4, 40)])
        albums = {k: _album() for k in ("10", "20", "30", "40")}
        t = FakeTransport(albums=albums)
        bag.fetch(wd, shard=(0, 2), client=_client(t))
        assert sorted(u.rsplit("/", 1)[1] for u in t.urls) == ["20", "40"]
        assert os.path.exists(os.path.join(wd, bag.OUT_DIR, "shard-0-of-2.ndjson"))

        t2 = FakeTransport(albums=albums)
        stats = bag.fetch(wd, shard=(1, 2), limit=1, client=_client(t2))
        assert len(t2.urls) == 1 and stats["albums_fetched"] == 1

    def test_track_not_found_and_no_album(self, tmp_path):
        wd = _workdir(tmp_path, tracks=[(100, 1000), (101, 1001)])
        t = FakeTransport(tracks={"1001": {"id": 1001}})
        stats = bag.fetch(wd, client=_client(t))
        assert stats["tracks_not_found"] == 1 and stats["tracks_no_album"] == 1
        t2 = FakeTransport()
        bag.fetch(wd, client=_client(t2))
        assert t2.urls == []  # both checkpointed


# ── push ─────────────────────────────────────────────────────────────────────


class TestPush:
    def test_push_dry_run_and_apply_commands(self, tmp_path):
        wd = _workdir(tmp_path, albums=[(1, 10)])
        bag.fetch(wd, client=_client(FakeTransport(albums={"10": _album()})))
        calls = []

        def runner(text, cmd):
            calls.append((text, cmd))
            return "ok"

        bag.push(wd, apply=False, runner=runner)
        bag.push(wd, apply=True, runner=runner)
        assert calls[0][1].endswith("import_album_genres.py")
        assert calls[1][1].endswith("import_album_genres.py --apply")
        assert '"kind": "album"' in calls[0][0]

    def test_push_empty_is_noop(self, tmp_path):
        assert bag.push(str(tmp_path), apply=False, runner=lambda *a: "x") == ""
