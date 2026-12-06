"""Tests for the Beatport editorial playlist source (C15, lot 1).

Covered, network-free (a fake pool stands in for ``HttpPool``):
- ``workers.beatport_curation``: defensive parsing of a curation playlist
  (enveloped and bare track items), ``results``/``next`` pagination + strict
  page cap, title/mix composition, ``track_to_source_track``;
- ``stamp_beatport_payload``: ISRC guard (equal → written; different/absent →
  nothing; ``beatport_id`` already set → nothing);
- ``source_clients`` Beatport fetchers: 404 → ``PlaylistGoneError``, a run-wide
  stop → ``BeatportUnavailableError``, other errors propagate;
- ``radar._crawl_single_playlist_inner`` on a Beatport playlist: payloads are
  stamped, the inline Beatport search is skipped, the inline pool carries the
  trends reserve (control: a Deezer playlist still searches Beatport).
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# Mock infra that isn't available outside Docker (same pattern as
# test_source_clients_errors.py — setdefault keeps it idempotent across files)
for _mod in (
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions",
    "workers.celery_app",
):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

import workers.beatport_curation as curation  # noqa: E402
import workers.tasks.radar as radar_tasks  # noqa: E402
from models import CatalogEntry, RadarTrack, WatchedEntity  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from workers import source_clients  # noqa: E402
from workers.async_http import (  # noqa: E402
    BeatportAuthUnavailable,
    BeatportDailyCapReached,
    BeatportHTTPError,
    BeatportRateLimited,
)
from workers.source_clients import (  # noqa: E402
    BeatportUnavailableError,
    PlaylistGoneError,
    SourceTrack,
)


def _raw_track(track_id=1, name="Track", mix="Original Mix", isrc="GBAAA2600001",
               artists=("Artist A",), **extra):
    raw = {
        "id": track_id,
        "name": name,
        "mix_name": mix,
        "artists": [{"id": i, "name": n} for i, n in enumerate(artists)],
        "isrc": isrc,
        "length_ms": 360000,
        "bpm": 126,
        "key": {"camelot_number": 8, "camelot_letter": "A"},
        "genre": {"id": 5, "name": "House"},
        "release": {"name": "EP", "label": {"name": "Label X"}},
        "publish_date": "2026-11-27",
    }
    raw.update(extra)
    return raw


class _FakePool:
    """``HttpPool`` stand-in: serves ``(path, page)`` → payload, records calls."""

    def __init__(self, routes=None, error=None):
        self.routes = routes or {}
        self.error = error
        self.calls: list[tuple[str, dict | None]] = []

    async def beatport_api_get(self, path, params=None):
        self.calls.append((path, params))
        if self.error is not None:
            raise self.error
        page = (params or {}).get("page")
        if (path, page) in self.routes:
            return self.routes[(path, page)]
        return self.routes.get(path, {})


def _run(coro):
    return asyncio.run(coro)


# ── parsing / pagination ──────────────────────────────────────────────────────


class TestPagination:
    def test_follows_next_and_sends_page_params(self):
        path = "/curation/playlists/9/tracks/"
        pool = _FakePool({
            (path, 1): {"results": [{"id": 1}, {"id": 2}], "next": "https://x?page=2"},
            (path, 2): {"results": [{"id": 3}], "next": None},
        })

        items = _run(curation.paginate(pool, path))

        assert [i["id"] for i in items] == [1, 2, 3]
        assert [c[1] for c in pool.calls] == [
            {"page": 1, "per_page": 100},
            {"page": 2, "per_page": 100},
        ]

    def test_stops_on_empty_page_even_with_next(self):
        path = "/p/"
        pool = _FakePool({(path, 1): {"results": [], "next": "https://x?page=2"}})
        assert _run(curation.paginate(pool, path)) == []
        assert len(pool.calls) == 1

    def test_strict_page_cap_raises_instead_of_returning_partial(self):
        path = "/p/"
        pool = _FakePool({path: {"results": [{"id": 1}], "next": "more"}})
        with pytest.raises(curation.BeatportPaginationTruncated):
            _run(curation.paginate(pool, path, max_pages=2))
        assert len(pool.calls) == 2

    def test_non_strict_page_cap_returns_what_was_read(self):
        path = "/p/"
        pool = _FakePool({path: {"results": [{"id": 1}], "next": "more"}})
        items = _run(curation.paginate(pool, path, max_pages=2, strict=False))
        assert len(items) == 2

    def test_tolerates_bare_list_and_garbage_pages(self):
        assert _run(curation.paginate(_FakePool({"/a/": [{"id": 1}]}), "/a/")) == [
            {"id": 1}
        ]
        assert _run(curation.paginate(_FakePool({"/b/": "oops"}), "/b/")) == []

    def test_tracks_enveloped_and_bare_items_are_unwrapped(self):
        path = "/curation/playlists/7/tracks/"
        pool = _FakePool({
            path: {
                "results": [
                    {"position": 1, "track": _raw_track(10)},
                    _raw_track(11),
                    {"position": 3, "track": None},  # no usable track
                    {"position": 4, "track": {"name": "no id"}},
                    "junk",
                ],
                "next": None,
            }
        })

        tracks = _run(curation.fetch_curation_playlist_tracks(pool, "7"))

        assert [t["id"] for t in tracks] == [10, 11]

    def test_fetch_curation_playlist_runs_meta_and_tracks_in_one_pool(
        self, monkeypatch
    ):
        pool = _FakePool({
            "/curation/playlists/7/": {"id": 7, "name": "Best New House"},
            "/curation/playlists/7/tracks/": {"results": [_raw_track(1)]},
        })
        monkeypatch.setattr(
            curation, "run_beatport", lambda factory, **kw: _run(factory(pool))
        )

        playlist = curation.fetch_curation_playlist("7")

        assert playlist.meta["name"] == "Best New House"
        assert [t["id"] for t in playlist.tracks] == [1]


class TestTrackComposition:
    @pytest.mark.parametrize(
        "mix, expected",
        [
            ("Original Mix", "Song"),
            ("original mix", "Song"),
            ("", "Song"),
            (None, "Song"),
            ("Extended Mix", "Song (Extended Mix)"),
            ("Someone Remix", "Song (Someone Remix)"),
        ],
    )
    def test_title_mix(self, mix, expected):
        assert curation.compose_track_title({"name": "Song", "mix_name": mix}) == expected

    def test_track_to_source_track(self):
        raw = _raw_track(42, name="Song", mix="Extended Mix",
                         artists=("A", "B"), isrc=" GBAAA2600001 ")

        st = curation.track_to_source_track(raw)

        assert isinstance(st, SourceTrack)
        assert st.external_id == "42"
        assert st.title == "Song (Extended Mix)"
        assert st.artist == "A, B"
        assert st.isrc == "GBAAA2600001"
        assert st.duration_ms == 360000
        assert st.raw is raw

    def test_track_without_artists_or_isrc(self):
        st = curation.track_to_source_track(
            {"id": 1, "name": "X", "artists": [], "isrc": None, "length_ms": None}
        )
        assert st.artist is None
        assert st.isrc is None
        assert st.duration_ms is None

    def test_source_track_raw_defaults_to_none(self):
        assert SourceTrack(external_id="1", title="t").raw is None


# ── stamp_beatport_payload ────────────────────────────────────────────────────


def _row(session, title="Song", artist="Artist A", **kw):
    entry = CatalogEntry(
        title=title,
        artist=artist,
        normalized_key=f"{title.lower()}|{artist.lower()}",
        has_artwork=kw.pop("has_artwork", True),  # skips the cover upload
        **kw,
    )
    session.add(entry)
    session.commit()
    return entry


class TestStampBeatportPayload:
    def test_equal_isrc_writes_payload(self, sync_session):
        entry = _row(sync_session, isrc="gbaaa2600001")

        assert curation.stamp_beatport_payload(
            sync_session, entry, _raw_track(77, isrc="GBAAA2600001")
        ) is True

        assert entry.beatport_id == "77"
        assert entry.bpm == 126.0
        assert entry.bpm_source == "beatport"
        assert entry.key == "8A"
        assert entry.genres == ["House"]
        assert entry.label == "Label X"
        assert entry.beatport_searched_at is not None

    @pytest.mark.parametrize(
        "row_isrc, payload_isrc",
        [("GBAAA2600001", "GBAAA2600002"), (None, "GBAAA2600001"),
         ("GBAAA2600001", None), (None, None)],
    )
    def test_different_or_missing_isrc_writes_nothing(
        self, sync_session, row_isrc, payload_isrc
    ):
        entry = _row(sync_session, isrc=row_isrc)

        assert curation.stamp_beatport_payload(
            sync_session, entry, _raw_track(77, isrc=payload_isrc)
        ) is False

        assert entry.beatport_id is None
        assert entry.bpm is None
        assert entry.beatport_searched_at is None

    def test_existing_beatport_id_is_never_overwritten(self, sync_session):
        entry = _row(sync_session, isrc="GBAAA2600001", beatport_id="5")

        assert curation.stamp_beatport_payload(
            sync_session, entry, _raw_track(77, isrc="GBAAA2600001")
        ) is False

        assert entry.beatport_id == "5"
        assert entry.bpm is None


# ── source_clients Beatport fetchers ──────────────────────────────────────────


@pytest.fixture
def fake_run(monkeypatch):
    """Route ``run_beatport`` to a fake pool; returns a setter for the pool."""
    state = SimpleNamespace(pool=_FakePool())
    monkeypatch.setattr(
        curation, "run_beatport", lambda factory, **kw: _run(factory(state.pool))
    )
    return state


class TestBeatportFetchers:
    def test_registered_in_dispatcher(self):
        meta, tracks, changed = source_clients.get_fetchers("beatport")
        assert meta is source_clients.fetch_beatport_meta
        assert tracks is source_clients.fetch_beatport_tracks
        assert changed("1", "2026-01-01T00:00:00") is True

    def test_meta_fields(self, fake_run):
        fake_run.pool = _FakePool({
            "/curation/playlists/12/": {
                "id": 12,
                "name": "Best New Hype House",
                "track_count": 54,
                "image": {"uri": "https://geo.example/img.jpg",
                          "dynamic_uri": "https://geo.example/{w}x{h}/img.jpg"},
            }
        })

        meta = source_clients.fetch_beatport_meta("12")

        assert meta.title == "Best New Hype House"
        assert meta.track_count == 54
        assert meta.owner == "Beatport"
        assert meta.cover_url == "https://geo.example/img.jpg"

    def test_meta_dynamic_uri_fallback(self, fake_run):
        fake_run.pool = _FakePool({
            "/curation/playlists/12/": {
                "name": "X",
                "image": {"dynamic_uri": "https://geo.example/{w}x{h}/img.jpg"},
            }
        })
        assert source_clients.fetch_beatport_meta("12").cover_url == (
            "https://geo.example/500x500/img.jpg"
        )

    def test_meta_release_images_resized_to_500(self, fake_run):
        # Real API v4 shape (probe 2026-12-06): no "image", a list of URL strings.
        fake_run.pool = _FakePool({
            "/curation/playlists/12/": {
                "name": "Best New Dubstep: December 2026",
                "release_images": [
                    "",
                    "https://geo-media.beatport.com/image_size/1400x1400/a-b.jpg",
                    "https://geo-media.beatport.com/image_size/1400x1400/c-d.jpg",
                ],
            }
        })
        assert source_clients.fetch_beatport_meta("12").cover_url == (
            "https://geo-media.beatport.com/image_size/500x500/a-b.jpg"
        )

    @pytest.mark.parametrize("meta, expected", [
        ({}, None),
        ({"release_images": []}, None),
        ({"release_images": None}, None),
        ({"release_images": ["", None, {"x": 1}]}, None),
        # Dict entry carrying uri (defensive).
        ({"release_images": [{"uri": "https://x/image_size/90x90/e.jpg"}]},
         "https://x/image_size/500x500/e.jpg"),
        # No size segment → kept as-is.
        ({"release_images": ["https://x/plain/e.jpg"]}, "https://x/plain/e.jpg"),
        # "image" wins over release_images.
        ({"image": {"uri": "https://img/u.jpg"},
          "release_images": ["https://x/image_size/1400x1400/e.jpg"]},
         "https://img/u.jpg"),
        # An "image" without usable uri falls through to release_images.
        ({"image": {}, "release_images": ["https://x/image_size/1x1/e.jpg"]},
         "https://x/image_size/500x500/e.jpg"),
    ])
    def test_image_url_variants(self, meta, expected):
        assert source_clients._beatport_image_url(meta) == expected

    def test_tracks_map_to_source_tracks_with_raw(self, fake_run):
        fake_run.pool = _FakePool({
            "/curation/playlists/12/tracks/": {
                "results": [{"position": 1, "track": _raw_track(1, mix="Extended Mix")}],
                "next": None,
            }
        })

        (st,) = source_clients.fetch_beatport_tracks("12")

        assert st.external_id == "1"
        assert st.title == "Track (Extended Mix)"
        assert st.raw["id"] == 1

    @pytest.mark.parametrize(
        "fetch", [source_clients.fetch_beatport_meta, source_clients.fetch_beatport_tracks]
    )
    def test_404_is_playlist_gone(self, fake_run, fetch):
        fake_run.pool = _FakePool(error=BeatportHTTPError(404, "/curation/playlists/12/"))
        with pytest.raises(PlaylistGoneError) as exc:
            fetch("12")
        assert exc.value.source == "beatport"
        assert exc.value.external_id == "12"

    @pytest.mark.parametrize(
        "error, reason",
        [
            (BeatportDailyCapReached(0, "/x"), "daily_cap"),
            (BeatportRateLimited(429, "/x"), "rate_limited"),
            (BeatportAuthUnavailable(401, "/x"), "auth_unavailable"),
        ],
    )
    def test_stop_error_is_beatport_unavailable(self, fake_run, error, reason):
        fake_run.pool = _FakePool(error=error)
        with pytest.raises(BeatportUnavailableError) as exc:
            source_clients.fetch_beatport_tracks("12")
        assert exc.value.reason == reason
        assert not isinstance(exc.value, PlaylistGoneError)

    def test_other_http_error_propagates(self, fake_run):
        fake_run.pool = _FakePool(error=BeatportHTTPError(500, "/x"))
        with pytest.raises(BeatportHTTPError):
            source_clients.fetch_beatport_meta("12")


# ── crawl_single_playlist on a Beatport playlist ──────────────────────────────


class _FakeHttpPool:
    """Async CM standing in for ``HttpPool``; records the reserve it got."""

    instances: list = []

    def __init__(self, limiter=None, *, beatport_reserve=0):
        self.beatport_reserve = beatport_reserve
        _FakeHttpPool.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _fake_bulk_get_or_create(session, tracks):
    from utils import make_normalized_key

    result = {}
    for t in tracks:
        nk = make_normalized_key(t["title"], t.get("artist"))
        entry = session.execute(
            select(CatalogEntry).where(CatalogEntry.normalized_key == nk)
        ).scalar_one_or_none()
        if entry is None:
            entry = CatalogEntry(
                title=t["title"], artist=t.get("artist"), normalized_key=nk,
                isrc=t.get("isrc"), has_artwork=True,
            )
            session.add(entry)
            session.flush()
        result[nk] = entry
    return result


def _fake_bulk_insert_radar(session, entity_id, source, source_tracks, catalog_map,
                            is_initial_crawl=False):
    from utils import make_normalized_key

    for st in source_tracks:
        entry = catalog_map.get(make_normalized_key(st.title, st.artist))
        session.add(RadarTrack(
            watched_entity_id=entity_id, external_track_id=st.external_id,
            source=source, title=st.title, artist=st.artist, isrc=st.isrc,
            catalog_id=entry.id if entry else None,
        ))
    session.flush()
    return {"inserted": len(source_tracks), "removed": 0}


@pytest.fixture
def crawl_env(sync_engine, monkeypatch):
    import workers.async_http as async_http
    import workers.db as workers_db
    import workers.enrichment as enrichment
    import workers.rate_limiter as rate_limiter
    from services.image_service import ImageService

    monkeypatch.delenv("BEATPORT_TRENDS_RESERVE", raising=False)
    monkeypatch.setattr(workers_db, "get_engine", lambda: sync_engine)
    monkeypatch.setattr(workers_db, "bulk_get_or_create_catalog", _fake_bulk_get_or_create)
    monkeypatch.setattr(workers_db, "bulk_insert_radar_tracks", _fake_bulk_insert_radar)
    monkeypatch.setattr(ImageService, "ensure_bucket", lambda bucket: None)
    monkeypatch.setattr(rate_limiter, "RateLimiter", MagicMock)
    _FakeHttpPool.instances = []
    monkeypatch.setattr(async_http, "HttpPool", _FakeHttpPool)
    bp_batch = AsyncMock(return_value={"enriched": 0, "not_found": 0, "errors": 0})
    dz_batch = AsyncMock(return_value={"enriched": 0, "errors": 0})
    monkeypatch.setattr(enrichment, "enrich_beatport_batch", bp_batch)
    monkeypatch.setattr(enrichment, "enrich_deezer_batch", dz_batch)

    def run(source, tracks):
        with Session(sync_engine) as s:
            entity = WatchedEntity(external_id="pl-1", source=source, title="PL")
            s.add(entity)
            s.commit()
            playlist_id = entity.id
        monkeypatch.setattr(
            source_clients,
            "get_fetchers",
            lambda src: (
                lambda ext: source_clients.PlaylistMeta(title="PL", owner="Beatport"),
                lambda ext: tracks,
                lambda ext, lc: True,
            ),
        )
        task_self = MagicMock()
        task_self.request.id = "task-c15"  # CrawlLogger persists it
        return radar_tasks._crawl_single_playlist_inner(task_self, playlist_id)

    return SimpleNamespace(run=run, bp_batch=bp_batch, dz_batch=dz_batch)


class TestCrawlBeatportPlaylist:
    def test_stamps_payloads_and_skips_inline_beatport_search(
        self, crawl_env, sync_engine
    ):
        tracks = [
            curation.track_to_source_track(_raw_track(1, name="Alpha", isrc="GBAAA2600001")),
            # The payload has no ISRC → left to the drain, never stamped.
            curation.track_to_source_track(_raw_track(2, name="Beta", isrc=None)),
        ]

        result = crawl_env.run("beatport", tracks)

        assert result["bp_stamped"] == 1
        crawl_env.bp_batch.assert_not_awaited()
        with Session(sync_engine) as s:
            rows = {e.title: e for e in s.execute(select(CatalogEntry)).scalars()}
        assert rows["Alpha"].beatport_id == "1"
        assert rows["Alpha"].bpm_source == "beatport"
        assert rows["Beta"].beatport_id is None
        # The inline pool keeps the trends reserve (default 1500).
        assert [p.beatport_reserve for p in _FakeHttpPool.instances] == [1500]

    def test_deezer_playlist_still_searches_beatport_inline(self, crawl_env):
        tracks = [SourceTrack(external_id="9", title="Gamma", artist="Artist A")]

        result = crawl_env.run("deezer", tracks)

        assert result["bp_stamped"] == 0
        crawl_env.bp_batch.assert_awaited_once()
        assert [p.beatport_reserve for p in _FakeHttpPool.instances] == [1500]

    def test_reserve_disabled_by_env(self, crawl_env, monkeypatch):
        monkeypatch.setenv("BEATPORT_TRENDS_RESERVE", "0")
        crawl_env.run("deezer", [SourceTrack(external_id="9", title="G", artist="A")])
        assert [p.beatport_reserve for p in _FakeHttpPool.instances] == [0]
