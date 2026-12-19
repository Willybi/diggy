"""Tests for the C14.c L5a shared write module ``workers.yt_tracklist_link``.

Real sync SQLite session (``sync_session`` fixture): the catalog lookups, the
X1/L2 merge-on-collision of ``enrich_from_beatport`` and the artist links run
for real. Payloads carry no cover URL, so no artwork upload is attempted.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

for _mod in [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions", "requests", "curl_cffi",
]:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()


def _task_decorator(*args, **kwargs):
    def decorator(fn):
        fn.name = kwargs.get("name", fn.__name__)
        fn.delay = MagicMock()
        fn.s = MagicMock()
        return fn
    if args and callable(args[0]):
        return _task_decorator()(args[0])
    return decorator


if "workers.celery_app" not in sys.modules:
    _celery_mock = MagicMock()
    _celery_mock.task.side_effect = _task_decorator
    sys.modules["workers.celery_app"] = MagicMock(
        celery_app=_celery_mock, REDIS_URL="redis://test"
    )

from models import Artist, CatalogArtist, CatalogEntry, DJSet, SetTrack  # noqa: E402
from sqlalchemy import select  # noqa: E402
from workers import yt_tracklist_link as link  # noqa: E402
from workers.yt_tracklist import KIND_CLEAN, KIND_ID, KIND_UNSPLIT  # noqa: E402


@pytest.fixture(autouse=True)
def _sqlite_bulk(monkeypatch):
    """``bulk_get_or_create_catalog`` inserts with a PG-only ON CONFLICT: run it
    on SQLite by swapping the PG ``insert`` for the SQLite one (same API)."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from workers import db as workers_db

    monkeypatch.setattr(workers_db, "pg_insert", sqlite_insert)


# ── line_from_set_track ───────────────────────────────────────────────────────


def _st(**kw):
    base = {
        "position": 3, "timecode_ms": 12000, "raw_artist": None,
        "raw_title": None, "is_id": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


class TestLineFromSetTrack:
    def test_clean(self):
        line = link.line_from_set_track(_st(raw_artist="Bicep", raw_title="Glue"))
        assert line.kind == KIND_CLEAN
        assert (line.left, line.right) == ("Bicep", "Glue")
        assert line.position == 3
        assert line.timecode_ms == 12000

    def test_id(self):
        line = link.line_from_set_track(
            _st(raw_artist="ID", raw_title="ID", is_id=True)
        )
        assert line.kind == KIND_ID

    def test_unsplit(self):
        line = link.line_from_set_track(_st(raw_title="Intro"))
        assert line.kind == KIND_UNSPLIT
        assert line.raw == "Intro"
        assert line.left is None and line.right is None


# ── Deezer ────────────────────────────────────────────────────────────────────


def _deezer_hit(**kw):
    hit = {
        "id": 1111,
        "title": "Glue",
        "artist": {"id": 501, "name": "Bicep"},
        "isrc": "GBCFB1700001",
        "duration": 269,
        "release_date": "2017-09-01",
    }
    hit.update(kw)
    return hit


class TestDeezer:
    def test_creates_new_shared_entry(self, sync_session):
        entry, created = link.catalog_entry_from_deezer(sync_session, _deezer_hit())
        sync_session.flush()
        assert created is True
        assert entry.id is not None
        assert entry.title == "Glue"
        assert entry.isrc == "GBCFB1700001"
        assert entry.deezer_id == "1111"
        assert entry.scope == "shared"

    def test_reuses_existing_entry_by_isrc(self, sync_session):
        existing = CatalogEntry(
            title="Glue (Original Mix)",
            artist="BICEP",
            normalized_key="bicep|glue original mix",
            isrc="GBCFB1700001",
        )
        sync_session.add(existing)
        sync_session.flush()

        entry, created = link.catalog_entry_from_deezer(sync_session, _deezer_hit())
        assert created is False
        assert entry.id == existing.id
        assert sync_session.execute(select(CatalogEntry)).scalars().all() == [
            existing
        ]

    def test_blocked_isrc_raises(self, sync_session, monkeypatch):
        from workers.tasks.artists import CrawlIsrcBlocked

        monkeypatch.setenv("CATALOG_ISRC_BLOCKED_PREFIXES", "GXLE")
        with pytest.raises(CrawlIsrcBlocked):
            link.catalog_entry_from_deezer(
                sync_session, _deezer_hit(isrc="GXLE12345678")
            )
        assert sync_session.execute(select(CatalogEntry)).first() is None


    def _key_row(self, sync_session, artist_flat, isrc, m2m=()):
        from utils import make_normalized_key

        row = CatalogEntry(
            title="On My Mind",
            artist=artist_flat,
            normalized_key=make_normalized_key("On My Mind", "LOVRA"),
            isrc=isrc,
        )
        sync_session.add(row)
        sync_session.flush()
        for pos, name in enumerate(m2m):
            a = Artist(name=name, normalized_name=name.lower())
            sync_session.add(a)
            sync_session.flush()
            sync_session.add(CatalogArtist(catalog_id=row.id, artist_id=a.id, position=pos))
        sync_session.flush()
        return row

    def _lovra_hit(self):
        return _deezer_hit(
            id=3921499351, title="On My Mind", isrc="GBKQU2633076",
            artist={"id": 7391792, "name": "LOVRA"},
            contributors=[{"name": "LOVRA"}, {"name": "Noah Loco"}],
        )

    def test_key_match_other_recording_raises(self, sync_session):
        """Key fallback lands on another artist's recording (different ISRC,
        hit artists not credited) → refused, nothing written."""
        from workers.tasks.artists import CrawlKeyConflict

        row = self._key_row(sync_session, "Nick Martin", "DEN061800936", m2m=["Nick Martin"])
        with pytest.raises(CrawlKeyConflict):
            link.catalog_entry_from_deezer(sync_session, self._lovra_hit())
        assert sync_session.execute(select(CatalogEntry)).scalars().all() == [row]
        assert row.deezer_id is None

    def test_key_match_reissue_same_artist_reused(self, sync_session):
        """Different ISRC but the hit artist is credited (reissue / version) →
        the row is reused as before."""
        row = self._key_row(sync_session, "Nick Martin & LOVRA", "DEN061800936")
        entry, created = link.catalog_entry_from_deezer(sync_session, self._lovra_hit())
        assert created is False and entry.id == row.id

    def test_key_match_row_without_isrc_reused(self, sync_session):
        row = self._key_row(sync_session, "Nick Martin", None)
        entry, created = link.catalog_entry_from_deezer(sync_session, self._lovra_hit())
        assert created is False and entry.id == row.id


# ── Beatport ──────────────────────────────────────────────────────────────────


def _bp_track(**kw):
    track = {
        "id": 999,
        "name": "Aria",
        "mix_name": "Omiki Remix",
        "artists": [{"id": 1, "name": "Artbat"}, {"id": 2, "name": "Omiki"}],
        "bpm": 124,
        "key": "8A",
        "isrc": "DEXX12300001",
        "label": None,
        "genre": {"name": "Melodic House & Techno"},
        "release": {"name": "Aria", "label": None, "image": {"dynamic_uri": None}},
        "publish_date": "2023-04-01",
        "length_ms": 420000,
    }
    track.update(kw)
    return track


class TestBeatport:
    def test_creates_entry_with_mix_title_and_artists(self, sync_session):
        entry, created = link.catalog_entry_from_beatport(sync_session, _bp_track())
        sync_session.flush()
        assert created is True
        assert entry.title == "Aria (Omiki Remix)"
        assert entry.artist == "Artbat, Omiki"
        assert entry.isrc == "DEXX12300001"
        assert entry.beatport_id == "999"
        assert entry.bpm == 124.0 and entry.bpm_source == "beatport"
        links = (
            sync_session.execute(
                select(CatalogArtist)
                .where(CatalogArtist.catalog_id == entry.id)
                .order_by(CatalogArtist.position)
            )
            .scalars()
            .all()
        )
        names = [sync_session.get(Artist, cl.artist_id).name for cl in links]
        assert names == ["Artbat", "Omiki"]
        assert [cl.position for cl in links] == [0, 1]

    def test_neutral_mix_is_dropped_from_title(self, sync_session):
        entry, _ = link.catalog_entry_from_beatport(
            sync_session, _bp_track(mix_name="Original Mix", isrc=None)
        )
        assert entry.title == "Aria"

    def test_reuses_existing_entry_by_isrc(self, sync_session):
        existing = CatalogEntry(
            title="Aria - Omiki Remix",
            artist="ARTBAT",
            normalized_key="artbat|aria omiki remix x",
            isrc="DEXX12300001",
        )
        sync_session.add(existing)
        sync_session.flush()

        entry, created = link.catalog_entry_from_beatport(sync_session, _bp_track())
        assert created is False
        assert entry.id == existing.id
        assert entry.beatport_id == "999"
        assert len(sync_session.execute(select(CatalogEntry)).scalars().all()) == 1

    def test_existing_links_are_not_duplicated(self, sync_session):
        existing = CatalogEntry(
            title="Aria (Omiki Remix)",
            artist="Artbat",
            normalized_key="x",
            isrc="DEXX12300001",
        )
        artist = Artist(name="Artbat", normalized_name="artbat")
        sync_session.add_all([existing, artist])
        sync_session.flush()
        sync_session.add(
            CatalogArtist(
                catalog_id=existing.id, artist_id=artist.id, role="primary",
                position=0,
            )
        )
        sync_session.flush()

        link.catalog_entry_from_beatport(sync_session, _bp_track())
        sync_session.flush()
        n = len(
            sync_session.execute(
                select(CatalogArtist).where(CatalogArtist.catalog_id == existing.id)
            ).all()
        )
        assert n == 1

    def test_merged_into_holder_returns_survivor(self, sync_session):
        # A pre-existing row of the SAME recording already carries beatport_id
        # 999 under another artist spelling (different normalized_key).
        holder = CatalogEntry(
            title="Aria (Omiki Remix)",
            artist="ARTBAT feat. someone",
            normalized_key="artbat feat someone|aria omiki remix",
            beatport_id="999",
        )
        sync_session.add(holder)
        sync_session.flush()
        holder_id = holder.id

        entry, created = link.catalog_entry_from_beatport(sync_session, _bp_track())
        sync_session.flush()
        assert entry.id == holder_id
        assert created is False
        rows = sync_session.execute(select(CatalogEntry)).scalars().all()
        assert [r.id for r in rows] == [holder_id]
        # The survivor gets the artist links it lacked.
        n = len(
            sync_session.execute(
                select(CatalogArtist).where(CatalogArtist.catalog_id == holder_id)
            ).all()
        )
        assert n == 2


# ── apply_line_link / refresh_set_completion ─────────────────────────────────


def _set_with_tracks(session, specs):
    dj_set = DJSet(source="youtube", external_id="VID", title="S",
                   tracklist_source="community")
    session.add(dj_set)
    session.flush()
    tracks = []
    for i, (artist, title, is_id) in enumerate(specs, start=1):
        st = SetTrack(set_id=dj_set.id, position=i, raw_artist=artist,
                      raw_title=title, is_id=is_id)
        session.add(st)
        tracks.append(st)
    session.flush()
    return dj_set, tracks


class TestApplyAndCompletion:
    def test_apply_line_link_sets_fields_and_priority(self, sync_session):
        import datetime

        _set, (st,) = _set_with_tracks(sync_session, [("A", "B", False)])
        entry = CatalogEntry(title="B", artist="A", normalized_key="a|b",
                             enrich_priority=20)
        sync_session.add(entry)
        sync_session.flush()
        now = datetime.datetime(2026, 12, 9, tzinfo=datetime.timezone.utc)

        link.apply_line_link(sync_session, st, entry, now)
        assert st.catalog_id == entry.id
        assert st.match_attempted_at == now
        from workers.tasks.sets import FLUX_PRIORITY

        assert entry.enrich_priority == FLUX_PRIORITY

    def test_refresh_set_completion(self, sync_session):
        dj_set, tracks = _set_with_tracks(
            sync_session,
            [("A", "B", False), ("C", "D", False), ("ID", "ID", True),
             (None, "Intro", False)],
        )
        entry = CatalogEntry(title="B", artist="A", normalized_key="a|b")
        sync_session.add(entry)
        sync_session.flush()
        tracks[0].catalog_id = entry.id

        pct = link.refresh_set_completion(sync_session, dj_set.id)
        assert pct == pytest.approx(0.25)
        assert dj_set.completion_pct == pytest.approx(0.25)

    def test_refresh_set_completion_empty_set(self, sync_session):
        dj_set, _ = _set_with_tracks(sync_session, [])
        assert link.refresh_set_completion(sync_session, dj_set.id) == 0.0
        assert dj_set.completion_pct == 0.0
