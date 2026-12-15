"""Beatport scope: release-watch tracks with all non-electronic Deezer album genres
are skipped by the Beatport drain selection and counted apart in the backlog.

Real sync SQLite session (sync_session fixture) so the EXISTS / array predicates
actually execute on the test dialect.
"""
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

# Same save/restore dance as test_enrich_candidates.py (redis / curl_cffi absent).
_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())
_saved_curl = sys.modules.get("curl_cffi")
sys.modules.setdefault("curl_cffi", MagicMock())

from workers.beatport_scope import skip_non_electronic_enabled  # noqa: E402
from workers.enrichment import (  # noqa: E402
    count_enrich_backlog,
    select_enrich_candidates,
)

if _saved_redis is None:
    sys.modules.pop("redis", None)
else:
    sys.modules["redis"] = _saved_redis
del _saved_redis
if _saved_curl is None:
    sys.modules.pop("curl_cffi", None)
else:
    sys.modules["curl_cffi"] = _saved_curl
del _saved_curl

from models import (  # noqa: E402
    Album,
    Artist,
    ArtistActivity,
    CatalogAlbum,
    CatalogEntry,
    DJSet,
    SetTrack,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
_SEQ = iter(range(1, 10_000))


def _track(session, *, genres=None, release_watch=True, in_set=False, album=True):
    n = next(_SEQ)
    entry = CatalogEntry(
        title=f"Track {n}", artist="Artist", normalized_key=f"track {n} - artist"
    )
    session.add(entry)
    session.flush()
    if release_watch:
        artist = Artist(name=f"A{n}", normalized_name=f"a{n}")
        session.add(artist)
        session.flush()
        session.add(
            ArtistActivity(
                artist_id=artist.id,
                activity_type="release",
                source="deezer",
                external_id=str(n),
                catalog_id=entry.id,
            )
        )
    if album:
        al = Album(title=f"Album {n}", deezer_genres=genres)
        session.add(al)
        session.flush()
        session.add(CatalogAlbum(catalog_id=entry.id, album_id=al.id))
    if in_set:
        dj_set = DJSet(source="trackid", title=f"Set {n}")
        session.add(dj_set)
        session.flush()
        session.add(SetTrack(set_id=dj_set.id, catalog_id=entry.id, position=1))
    session.commit()
    return entry


def _pick(session, skip=True):
    rows = select_enrich_candidates(
        session, source="beatport", budget=100, now=NOW, skip_out_of_scope=skip
    )
    return {r.id for r in rows}


class TestSelection:
    def test_non_electronic_release_watch_skipped(self, sync_session):
        rap = _track(sync_session, genres=["Rap/Hip Hop", "Pop"])
        assert rap.id not in _pick(sync_session)
        assert rap.id in _pick(sync_session, skip=False)

    def test_electronic_genre_kept(self, sync_session):
        mixed = _track(sync_session, genres=["Pop", "Dance"])
        techno = _track(sync_session, genres=["Techno/House"])
        assert {mixed.id, techno.id} <= _pick(sync_session)

    def test_unread_or_empty_genres_kept(self, sync_session):
        unread = _track(sync_session, genres=None)
        empty = _track(sync_session, genres=[])
        no_album = _track(sync_session, album=False)
        assert {unread.id, empty.id, no_album.id} <= _pick(sync_session)

    def test_track_in_a_set_always_kept(self, sync_session):
        in_set = _track(sync_session, genres=["Jazz"], in_set=True)
        assert in_set.id in _pick(sync_session)

    def test_not_release_watch_kept(self, sync_session):
        other = _track(sync_session, genres=["Jazz"], release_watch=False)
        assert other.id in _pick(sync_session)


class TestBacklogCount:
    def test_out_of_scope_bucket_partitions(self, sync_session):
        _track(sync_session, genres=["Metal"])
        _track(sync_session, genres=["Electro"])
        _track(sync_session, genres=None)

        counts = count_enrich_backlog(
            sync_session, source="beatport", now=NOW, skip_out_of_scope=True
        )
        assert counts["out_of_scope"] == 1
        assert counts["never_tried"] == 2
        assert (
            counts["never_tried"]
            + counts["due_retry"]
            + counts["out_of_scope"]
            + counts["cooldown"]
            + counts["abandoned"]
            == counts["total_missing"]
        )

    def test_flag_off_unchanged(self, sync_session):
        _track(sync_session, genres=["Metal"])
        counts = count_enrich_backlog(sync_session, source="beatport", now=NOW)
        assert "out_of_scope" not in counts
        assert counts["never_tried"] == 1


def test_env_switch(monkeypatch):
    monkeypatch.delenv("BEATPORT_SKIP_NON_ELECTRONIC_RELEASES", raising=False)
    assert skip_non_electronic_enabled() is True
    monkeypatch.setenv("BEATPORT_SKIP_NON_ELECTRONIC_RELEASES", "0")
    assert skip_non_electronic_enabled() is False
