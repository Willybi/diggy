"""C16 L1 — schema-level checks of the canonical-genre data layer (SQLite harness)."""

import itertools
import os
import sys

import pytest
from sqlalchemy.exc import IntegrityError

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from models import Album, CatalogEntry, GenreTaxonomy  # noqa: E402
from workers.catalog_merge import merge_catalog_entries  # noqa: E402

_n = itertools.count(1)


def _cat(session, **fields):
    n = next(_n)
    entry = CatalogEntry(
        title=f"G Track {n}", artist=f"G Artist {n}", normalized_key=f"g-nk-{n}", **fields
    )
    session.add(entry)
    session.commit()
    return entry


def test_taxonomy_parent_and_unique_kind_beatport_id(sync_session):
    house = GenreTaxonomy(beatport_id=5, kind="genre", name="House", family="House")
    sync_session.add(house)
    sync_session.flush()
    deep = GenreTaxonomy(
        beatport_id=5, kind="sub_genre", name="Deep House", parent_id=house.id
    )
    sync_session.add(deep)
    sync_session.commit()
    assert deep.parent.name == "House"

    sync_session.add(GenreTaxonomy(beatport_id=5, kind="genre", name="Dup"))
    with pytest.raises(IntegrityError):
        sync_session.commit()
    sync_session.rollback()


def test_catalog_genre_defaults(sync_session):
    entry = _cat(sync_session)
    assert entry.genre_forced is False
    assert entry.genre_source is None
    assert entry.ai_flagged_at is None


def test_merge_carries_genre_ids_in_block(sync_session):
    g1 = GenreTaxonomy(beatport_id=6, kind="genre", name="Techno")
    g2 = GenreTaxonomy(beatport_id=7, kind="genre", name="Tech House")
    sub = GenreTaxonomy(beatport_id=70, kind="sub_genre", name="Minimal")
    sync_session.add_all([g1, g2, sub])
    sync_session.commit()
    canonical = _cat(sync_session, genre_id=g1.id, genre_source="model")
    loser = _cat(
        sync_session, genre_id=g2.id, sub_genre_id=sub.id, genre_source="beatport"
    )
    merge_catalog_entries(sync_session, canonical.id, loser.id)
    sync_session.commit()
    row = sync_session.get(CatalogEntry, canonical.id)
    assert (row.genre_id, row.sub_genre_id) == (g2.id, sub.id)


def test_album_deezer_genres_null_distinct_from_empty(sync_session):
    never = Album(title="Never read")
    empty = Album(title="No genre", deezer_genres=[])
    some = Album(title="Some", deezer_genres=["Dance", "Electro"])
    sync_session.add_all([never, empty, some])
    sync_session.commit()
    ids = never.id, empty.id, some.id
    sync_session.expire_all()
    never, empty, some = (sync_session.get(Album, i) for i in ids)
    assert never.deezer_genres is None
    assert empty.deezer_genres == []
    assert some.deezer_genres == ["Dance", "Electro"]
