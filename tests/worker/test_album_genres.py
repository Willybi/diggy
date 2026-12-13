"""C16 L4 — Deezer album genres: pure helpers + the OPS import script.

* ``deezer_enrich.album_genres_from_payload`` / ``apply_album_genres`` (pure).
* ``scripts/import_album_genres.import_album_genres`` on a real sync SQLite session:
  album creation, conservative metadata, genres posed (incl. ``[]``), idempotent
  catalog_albums link, track gone / deezer_id changed, NO upload, dry-run writes
  nothing, 2nd pass = 0 change.

Same import/mocking pattern as test_import_set_artists_matches.py (redis + curl_cffi
are not installed in the test env and workers/* import them at load).
"""
import itertools
import os
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

_saved_redis = sys.modules.get("redis")
sys.modules.setdefault("redis", MagicMock())
_saved_curl = sys.modules.get("curl_cffi")
sys.modules.setdefault("curl_cffi", MagicMock())

from scripts.import_album_genres import (  # noqa: E402
    _MALFORMED,
    import_album_genres,
)
from workers.deezer_enrich import (  # noqa: E402
    album_genres_from_payload,
    apply_album_genres,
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

from models import Album, AlbumType, CatalogAlbum, CatalogEntry  # noqa: E402
from services.image_service import ImageService  # noqa: E402

_seq = itertools.count(1)


def _genres(*names):
    return {"genres": {"data": [{"id": i, "name": n} for i, n in enumerate(names)]}}


# ── pure helpers ─────────────────────────────────────────────────────────────


class TestAlbumGenresFromPayload:
    def test_full_payload_ordered(self):
        assert album_genres_from_payload(_genres("Dance", "Electro")) == [
            "Dance",
            "Electro",
        ]

    def test_empty_data_is_empty_list(self):
        assert album_genres_from_payload({"genres": {"data": []}}) == []

    def test_absent_key_is_none(self):
        assert album_genres_from_payload({"id": 1, "title": "x"}) is None

    @pytest.mark.parametrize("data", [None, [], "x", {"genres": None},
                                      {"genres": {"data": None}}, {"genres": []}])
    def test_unusable_shapes_are_none(self, data):
        assert album_genres_from_payload(data) is None

    def test_duplicates_and_blanks_dropped(self):
        data = {"genres": {"data": [{"name": "Dance"}, {"name": " "}, {"name": None},
                                    "junk", {"name": "Dance"}, {"name": " Pop "}]}}
        assert album_genres_from_payload(data) == ["Dance", "Pop"]


class TestApplyAlbumGenres:
    def test_sets_value(self):
        album = SimpleNamespace(deezer_genres=None)
        assert apply_album_genres(album, _genres("Rap/Hip Hop")) is True
        assert album.deezer_genres == ["Rap/Hip Hop"]

    def test_empty_list_written(self):
        album = SimpleNamespace(deezer_genres=None)
        assert apply_album_genres(album, {"genres": {"data": []}}) is True
        assert album.deezer_genres == []

    def test_absent_key_touches_nothing(self):
        album = SimpleNamespace(deezer_genres=["Dance"])
        assert apply_album_genres(album, {"title": "x"}) is False
        assert album.deezer_genres == ["Dance"]
        never_read = SimpleNamespace(deezer_genres=None)
        assert apply_album_genres(never_read, {"title": "x"}) is False
        assert never_read.deezer_genres is None

    def test_unchanged_returns_false(self):
        album = SimpleNamespace(deezer_genres=["Dance", "Electro"])
        assert apply_album_genres(album, _genres("Dance", "Electro", "Dance")) is False

    def test_none_album(self):
        assert apply_album_genres(None, _genres("Dance")) is False


# ── OPS import ───────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_upload(monkeypatch):
    """Any cover upload attempt fails the test — the import is zero-network."""

    def _boom(*a, **k):
        raise AssertionError("import_album_genres must never upload a cover")

    monkeypatch.setattr(ImageService, "upload_from_url", staticmethod(_boom))


def _catalog(session, deezer_id):
    n = next(_seq)
    entry = CatalogEntry(
        artist="A", title=f"T{n}", normalized_key=f"a|t{n}", deezer_id=deezer_id
    )
    session.add(entry)
    session.commit()
    return entry


def _album_line(dz_id, genres=("Dance",), **album):
    payload = {
        "id": str(dz_id),
        "title": album.get("title", "An Album"),
        "record_type": album.get("record_type", "ep"),
        "release_date": album.get("release_date", "2026-03-14"),
        "label": album.get("label", "Lbl"),
        "genres": list(genres) if genres is not None else None,
    }
    return {"kind": "album", "deezer_album_id": str(dz_id), "album": payload}


def _link_line(catalog_id, track_id, dz_album_id):
    return {
        "kind": "track_album",
        "catalog_id": catalog_id,
        "deezer_track_id": str(track_id),
        "deezer_album_id": str(dz_album_id),
    }


class TestImportAlbumLines:
    def test_creates_album_with_metadata_and_genres(self, sync_session):
        stats, counter = import_album_genres(
            sync_session, [_album_line(900, genres=["Dance", "Electro"])], apply=True
        )
        album = sync_session.query(Album).one()
        assert album.deezer_album_id == "900"
        assert album.title == "An Album"
        assert album.record_type == AlbumType.ep
        assert album.release_date == date(2026, 3, 14)
        assert album.label == "Lbl"
        assert album.deezer_genres == ["Dance", "Electro"]
        assert album.has_artwork is False  # covers drain picks it up later
        assert stats["albums_created"] == 1
        assert stats["genres_set"] == 1
        assert counter == {"Dance": 1, "Electro": 1}

    def test_empty_genres_written(self, sync_session):
        stats, _ = import_album_genres(
            sync_session, [_album_line(901, genres=[])], apply=True
        )
        assert sync_session.query(Album).one().deezer_genres == []
        assert stats["genres_set"] == 1
        assert stats["genres_set_empty"] == 1

    def test_null_genres_leave_column(self, sync_session):
        stats, _ = import_album_genres(
            sync_session, [_album_line(902, genres=None)], apply=True
        )
        assert sync_session.query(Album).one().deezer_genres is None
        assert stats["genres_set"] == 0

    def test_metadata_is_conservative(self, sync_session):
        sync_session.add(
            Album(title="Kept", deezer_album_id="903", label="Original",
                  release_date=date(2020, 1, 1))
        )
        sync_session.commit()
        stats, _ = import_album_genres(
            sync_session,
            [_album_line(903, title="New", label="Other", release_date="2026-01-01")],
            apply=True,
        )
        album = sync_session.query(Album).one()
        assert album.title == "Kept"
        assert album.label == "Original"
        assert album.release_date == date(2020, 1, 1)
        assert album.record_type == AlbumType.ep  # was missing → filled
        assert album.deezer_genres == ["Dance"]
        assert stats["albums_created"] == 0
        assert stats["albums_updated"] == 1

    def test_blank_title_filled(self, sync_session):
        sync_session.add(Album(title="", deezer_album_id="904"))
        sync_session.commit()
        import_album_genres(sync_session, [_album_line(904, title="Real")], apply=True)
        album = sync_session.query(Album).one()
        assert album.title == "Real"
        assert album.normalized_title


class TestImportTrackAlbumLines:
    def test_links_and_is_idempotent(self, sync_session):
        entry = _catalog(sync_session, "5551")
        records = [_album_line(910), _link_line(entry.id, 5551, 910)]

        stats, _ = import_album_genres(sync_session, records, apply=True)
        assert stats["links_created"] == 1
        assert sync_session.query(CatalogAlbum).count() == 1

        again, _ = import_album_genres(sync_session, records, apply=True)
        assert again["links_created"] == 0
        assert again["links_present"] == 1
        assert again["albums_created"] == 0
        assert again["albums_updated"] == 0
        assert again["genres_set"] == 0
        assert sync_session.query(CatalogAlbum).count() == 1

    def test_link_creates_missing_album_by_id(self, sync_session):
        entry = _catalog(sync_session, "5552")
        stats, _ = import_album_genres(
            sync_session, [_link_line(entry.id, 5552, 911)], apply=True
        )
        album = sync_session.query(Album).one()
        assert album.deezer_album_id == "911"
        assert album.deezer_genres is None
        assert stats["albums_created"] == 1 and stats["links_created"] == 1

    def test_track_gone(self, sync_session):
        stats, _ = import_album_genres(
            sync_session, [_link_line(999999, 1, 912)], apply=True
        )
        assert stats["track_gone"] == 1
        assert sync_session.query(Album).count() == 0
        assert sync_session.query(CatalogAlbum).count() == 0

    def test_deezer_id_changed(self, sync_session):
        entry = _catalog(sync_session, "7777")
        stats, _ = import_album_genres(
            sync_session, [_link_line(entry.id, 5553, 913)], apply=True
        )
        assert stats["deezer_id_changed"] == 1
        assert sync_session.query(CatalogAlbum).count() == 0


class TestImportMisc:
    def test_malformed_lines_counted(self, sync_session):
        records = [
            _MALFORMED,
            "str",
            {"kind": "nope"},
            {"kind": "album", "deezer_album_id": "x", "album": {}},
            {"kind": "album", "deezer_album_id": "1", "album": {"genres": "Dance"}},
            {"kind": "track_album", "catalog_id": True, "deezer_track_id": "1",
             "deezer_album_id": "2"},
        ]
        stats, _ = import_album_genres(sync_session, records, apply=True)
        assert stats["lines"] == 6
        assert stats["malformed"] == 6
        assert sync_session.query(Album).count() == 0

    def test_dry_run_writes_nothing(self, sync_session):
        entry = _catalog(sync_session, "5560")
        records = [_album_line(920), _link_line(entry.id, 5560, 920)]
        stats, _ = import_album_genres(sync_session, records, apply=False)
        sync_session.rollback()  # what main() does in dry-run
        assert stats["albums_created"] == 1 and stats["links_created"] == 1
        assert sync_session.query(Album).count() == 0
        assert sync_session.query(CatalogAlbum).count() == 0

    def test_batch_commits(self, sync_session):
        records = [_album_line(930 + i) for i in range(5)]
        stats, _ = import_album_genres(sync_session, records, apply=True, batch_size=2)
        sync_session.rollback()  # everything already committed by batches
        assert sync_session.query(Album).count() == 5
        assert stats["albums_created"] == 5
