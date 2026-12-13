"""C16 L3 — the async single-track Beatport enrich writes the canonical genre.

``artist_service.enrich_single_beatport`` has no sync session: it loads the
genre taxonomy via ``db.run_sync(load_taxonomy_map)`` and passes it to
``enrich_from_beatport``. BeatportClient is stubbed (no network); the entry has
an artwork so the cover branch is never taken.
"""

import pytest
from models import CatalogEntry, GenreTaxonomy
from services import artist_service
from workers.genre_taxonomy import clear_taxonomy_cache


@pytest.fixture(autouse=True)
def _fresh_taxonomy_cache():
    # The taxonomy map is cached per engine, and tests/api shares one engine.
    clear_taxonomy_cache()
    yield
    clear_taxonomy_cache()


class _StubClient:
    def search_track_by_isrc(self, isrc, title, artist):
        return {
            "id": "4242",
            "genre": {"id": 5, "name": "House"},
            "sub_genre": {"id": 12, "name": "Deep House"},
        }

    def search_track_validated(self, title, artist):  # pragma: no cover
        return None


async def test_single_enrich_writes_canonical_genre(db, monkeypatch):
    import beatport.client as bp_client

    monkeypatch.setattr(bp_client, "BeatportClient", _StubClient)

    house = GenreTaxonomy(beatport_id=5, kind="genre", name="House", family="House")
    db.add(house)
    await db.flush()
    deep = GenreTaxonomy(
        beatport_id=12, kind="sub_genre", name="Deep House",
        parent_id=house.id, family="House",
    )
    entry = CatalogEntry(
        title="Single", artist="Someone", normalized_key="someone|single",
        isrc="GBXXX2600001", has_artwork=True,
    )
    db.add_all([deep, entry])
    await db.commit()

    result = await artist_service.enrich_single_beatport(db, entry.id)

    assert result["status"] == "enriched"
    await db.refresh(entry)
    assert entry.genre_id == house.id
    assert entry.sub_genre_id == deep.id
    assert entry.genre_family == "House"
    assert entry.genre_source == "beatport"
    assert entry.genres == ["House"]


async def test_single_enrich_without_taxonomy_still_enriches(db, monkeypatch):
    import beatport.client as bp_client

    monkeypatch.setattr(bp_client, "BeatportClient", _StubClient)
    entry = CatalogEntry(
        title="Single2", artist="Someone", normalized_key="someone|single2",
        isrc="GBXXX2600002", has_artwork=True,
    )
    db.add(entry)
    await db.commit()

    result = await artist_service.enrich_single_beatport(db, entry.id)

    assert result["status"] == "enriched"
    await db.refresh(entry)
    assert entry.beatport_id == "4242"
    assert entry.genre_id is None
