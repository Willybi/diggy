"""C16 L3 — OPS import of the canonical Beatport genre (scripts/import_beatport_genres).

Exercises the testable core ``import_genres`` against a real sync SQLite session
(``sync_session``): writes, idempotence, guards (catalog missing, beatport_id
changed, unknown genre, forced admin), empty-taxonomy refusal, dry-run, and
``--after-id``. No network.
"""

import io
import itertools
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from models import CatalogEntry, GenreTaxonomy  # noqa: E402
from scripts.import_beatport_genres import (  # noqa: E402
    _MALFORMED,
    TaxonomyEmpty,
    _read_ndjson,
    import_genres,
)
from workers.genre_taxonomy import clear_taxonomy_cache  # noqa: E402

_n = itertools.count(1)
NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_taxonomy_cache()
    yield
    clear_taxonomy_cache()


@pytest.fixture
def taxo(sync_session):
    house = GenreTaxonomy(beatport_id=5, kind="genre", name="House", family="House")
    techno = GenreTaxonomy(beatport_id=6, kind="genre", name="Techno", family="Techno")
    sync_session.add_all([house, techno])
    sync_session.flush()
    deep = GenreTaxonomy(
        beatport_id=12, kind="sub_genre", name="Deep House",
        parent_id=house.id, family="House",
    )
    sync_session.add(deep)
    sync_session.commit()
    return {"house": house.id, "techno": techno.id, "deep": deep.id}


def _cat(session, **fields):
    n = next(_n)
    entry = CatalogEntry(
        title=f"IG Track {n}", artist=f"IG Artist {n}", normalized_key=f"ig-nk-{n}",
        **fields,
    )
    session.add(entry)
    session.commit()
    # Plain values: import_genres expunges the session after each batch.
    return SimpleNamespace(id=entry.id, beatport_id=entry.beatport_id)


def _line(entry, *, genre=(5, "House"), sub=None, found=True, beatport_id=None):
    return {
        "catalog_id": entry.id if hasattr(entry, "id") else entry,
        "beatport_id": beatport_id if beatport_id is not None else entry.beatport_id,
        "found": found,
        "genre": list(genre) if genre is not None else None,
        "sub_genre": list(sub) if sub is not None else None,
        "stored": None,
        "fetched_at": "2026-12-10T00:00:00Z",
    }


def _reload(session, entry_id):
    session.expire_all()
    return session.get(CatalogEntry, entry_id)


class TestWrite:
    def test_writes_genre_and_sub_genre(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="100", genres=["Raw"])
        stats = import_genres(
            sync_session, [_line(e, sub=(12, "Deep House"))], apply=True, now=NOW
        )
        assert stats["written"] == 1
        assert stats["families"] == {"House": 1}
        row = _reload(sync_session, e.id)
        assert row.genre_id == taxo["house"]
        assert row.sub_genre_id == taxo["deep"]
        assert row.genre_family == "House"
        assert row.genre_source == "beatport"
        assert row.genre_detail is None
        assert row.genres == ["Raw"]  # raw genres untouched

    def test_dict_shape_tolerated(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="101")
        line = _line(e)
        line["genre"] = {"id": 6, "name": "Techno"}
        line["sub_genre"] = {"id": 999, "name": "?"}
        stats = import_genres(sync_session, [line], apply=True, now=NOW)
        assert stats["written"] == 1
        assert stats["unknown_sub_genre"] == 1
        assert stats["unknown_sub_genre_ids"] == {999: 1}
        row = _reload(sync_session, e.id)
        assert row.genre_id == taxo["techno"]
        assert row.sub_genre_id is None

    def test_idempotent(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="102")
        lines = [_line(e, sub=(12, "Deep"))]
        assert import_genres(sync_session, lines, apply=True, now=NOW)["written"] == 1
        stats = import_genres(sync_session, lines, apply=True, now=NOW)
        assert stats["written"] == 0
        assert stats["identical"] == 1

    def test_model_overwritten_forced_admin_refused(self, sync_session, taxo):
        model = _cat(sync_session, beatport_id="103", genre_id=taxo["techno"],
                     genre_source="model", genre_confidence=0.5)
        forced = _cat(sync_session, beatport_id="104", genre_id=taxo["techno"],
                      genre_source="admin", genre_forced=True)
        stats = import_genres(
            sync_session, [_line(model), _line(forced)], apply=True, now=NOW
        )
        assert stats["written"] == 1
        assert stats["refused_authority"] == 1
        assert _reload(sync_session, model.id).genre_id == taxo["house"]
        assert _reload(sync_session, forced.id).genre_id == taxo["techno"]


class TestGuards:
    def test_catalog_missing(self, sync_session, taxo):
        stats = import_genres(
            sync_session,
            [{"catalog_id": 999999, "beatport_id": "1", "found": True, "genre": [5, "House"]}],
            apply=True, now=NOW,
        )
        assert stats["catalog_missing"] == 1
        assert stats["written"] == 0

    def test_beatport_id_changed(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="200")
        stats = import_genres(
            sync_session, [_line(e, beatport_id="999")], apply=True, now=NOW
        )
        assert stats["beatport_id_changed"] == 1
        assert _reload(sync_session, e.id).genre_id is None

    def test_beatport_id_int_in_file_matches(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="201")
        stats = import_genres(
            sync_session, [_line(e, beatport_id=201)], apply=True, now=NOW
        )
        assert stats["written"] == 1

    def test_unknown_genre_listed(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="300")
        f = _cat(sync_session, beatport_id="301")
        stats = import_genres(
            sync_session,
            [_line(e, genre=(4242, "New")), _line(f, genre=(4242, "New"))],
            apply=True, now=NOW,
        )
        assert stats["unknown_genre"] == 2
        assert stats["unknown_genre_ids"] == {4242: 2}
        assert _reload(sync_session, e.id).genre_id is None

    def test_found_false_no_genre_malformed(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="400")
        stats = import_genres(
            sync_session,
            [
                _line(e, found=False, genre=None),
                _line(e, genre=None),
                _MALFORMED,
                {"catalog_id": "x"},
            ],
            apply=True, now=NOW,
        )
        assert stats["read"] == 4
        assert stats["not_found"] == 1
        assert stats["no_genre"] == 1
        assert stats["malformed"] == 2
        assert stats["written"] == 0

    def test_empty_taxonomy_refused(self, sync_session):
        e = _cat(sync_session, beatport_id="500")
        with pytest.raises(TaxonomyEmpty):
            import_genres(sync_session, [_line(e)], apply=True, now=NOW)
        assert _reload(sync_session, e.id).genre_id is None


class TestModes:
    def test_dry_run_writes_nothing(self, sync_session, taxo):
        e = _cat(sync_session, beatport_id="600")
        stats = import_genres(sync_session, [_line(e)], apply=False, now=NOW)
        assert stats["written"] == 1  # counted
        row = _reload(sync_session, e.id)
        assert row.genre_id is None
        assert row.genre_source is None

    def test_after_id_skips_lower_ids(self, sync_session, taxo):
        a = _cat(sync_session, beatport_id="700")
        b = _cat(sync_session, beatport_id="701")
        stats = import_genres(
            sync_session, [_line(a), _line(b)], apply=True, now=NOW, after_id=a.id
        )
        assert stats["skipped_after_id"] == 1
        assert stats["written"] == 1
        assert _reload(sync_session, a.id).genre_id is None
        assert _reload(sync_session, b.id).genre_id == taxo["house"]

    def test_batches_and_progress(self, sync_session, taxo):
        entries = [_cat(sync_session, beatport_id=str(800 + i)) for i in range(5)]
        calls = []
        stats = import_genres(
            sync_session, [_line(e) for e in entries], apply=True, now=NOW,
            batch_size=2, progress=lambda n, s: calls.append(n),
        )
        assert stats["written"] == 5
        assert calls == [1, 2, 3]
        assert stats["last_catalog_id"] == entries[-1].id

    def test_read_ndjson(self):
        stream = io.StringIO('{"catalog_id": 1}\n\nnot json\n')
        out = list(_read_ndjson(stream))
        assert out[0] == {"catalog_id": 1}
        assert out[1] is _MALFORMED
