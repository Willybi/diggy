"""C16 L3 — Beatport genre taxonomy lookup + canonical genre in enrich_from_beatport.

``load_taxonomy_map`` / ``enrich_from_beatport`` run against a real sync SQLite
session (``sync_session``); ``beatport_genre_values`` is pure. bp_track dicts
carry no ``release.image`` so the artwork branch (the only network path of
enrich_from_beatport) is never taken.
"""

import itertools
import os
import sys
from datetime import datetime, timezone

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from beatport.client import _normalize_api_track  # noqa: E402
from beatport.enrich import enrich_from_beatport  # noqa: E402
from models import CatalogEntry, GenreTaxonomy  # noqa: E402
from workers import genre_taxonomy as gt  # noqa: E402
from workers.genre_taxonomy import (  # noqa: E402
    beatport_genre_values,
    clear_taxonomy_cache,
    load_taxonomy_map,
)

_n = itertools.count(1)


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_taxonomy_cache()
    yield
    clear_taxonomy_cache()


def _seed(session):
    """House (bp 5) + its sub-genre Deep House (bp 12) + Techno (bp 6)."""
    house = GenreTaxonomy(beatport_id=5, kind="genre", name="House", family="House")
    techno = GenreTaxonomy(beatport_id=6, kind="genre", name="Techno", family="Techno")
    session.add_all([house, techno])
    session.flush()
    deep = GenreTaxonomy(
        beatport_id=12, kind="sub_genre", name="Deep House",
        parent_id=house.id, family="House",
    )
    session.add(deep)
    session.commit()
    return house, techno, deep


def _cat(session, **fields):
    n = next(_n)
    entry = CatalogEntry(
        title=f"T Track {n}", artist=f"T Artist {n}", normalized_key=f"t-nk-{n}",
        has_artwork=True, **fields,
    )
    session.add(entry)
    session.commit()
    return entry


TAXO = {
    ("genre", 5): (1, "House"),
    ("genre", 6): (2, "Techno"),
    ("sub_genre", 12): (3, "House"),
}


# ── _normalize_api_track (additive genre id + sub_genre) ──


class TestNormalize:
    def test_genre_and_sub_genre_ids_kept(self):
        t = _normalize_api_track(
            {
                "id": 1,
                "genre": {"id": 5, "name": "House"},
                "sub_genre": {"id": 12, "name": "Deep House"},
            }
        )
        assert t["genre"] == {"id": 5, "name": "House"}
        assert t["sub_genre"] == {"id": 12, "name": "Deep House"}

    def test_missing_sub_genre_is_none(self):
        t = _normalize_api_track({"id": 1, "genre": {"id": 5, "name": "House"}})
        assert t["sub_genre"] is None
        t = _normalize_api_track({"id": 1, "genre": None, "sub_genre": None})
        assert t["genre"] is None and t["sub_genre"] is None


# ── beatport_genre_values (pure) ──


class TestBeatportGenreValues:
    def test_genre_and_sub_genre_known(self):
        values = beatport_genre_values(
            {"genre": {"id": 5, "name": "House"}, "sub_genre": {"id": 12, "name": "Deep"}},
            TAXO,
        )
        assert values == {
            "genre_id": 1, "sub_genre_id": 3, "family": "House",
            "detail": None, "confidence": None,
        }

    def test_unknown_sub_genre_keeps_genre(self):
        values = beatport_genre_values(
            {"genre": {"id": 6, "name": "Techno"}, "sub_genre": {"id": 999, "name": "?"}},
            TAXO,
        )
        assert values["genre_id"] == 2
        assert values["sub_genre_id"] is None
        assert values["family"] == "Techno"

    def test_unknown_genre(self):
        assert beatport_genre_values({"genre": {"id": 4242, "name": "New"}}, TAXO) is None

    def test_old_payload_without_id(self):
        assert beatport_genre_values({"genre": {"name": "House"}}, TAXO) is None
        assert beatport_genre_values({"genre": "House"}, TAXO) is None

    def test_payload_without_genre(self):
        assert beatport_genre_values({"id": 1}, TAXO) is None
        assert beatport_genre_values({"genre": None}, TAXO) is None

    def test_family_is_the_genre_s(self):
        taxo = {("genre", 5): (1, "House"), ("sub_genre", 12): (3, "Other")}
        values = beatport_genre_values(
            {"genre": {"id": 5}, "sub_genre": {"id": 12}}, taxo
        )
        assert values["family"] == "House"

    def test_no_taxonomy(self):
        assert beatport_genre_values({"genre": {"id": 5}}, {}) is None


# ── load_taxonomy_map ──


class TestLoadTaxonomyMap:
    def test_content(self, sync_session):
        house, techno, deep = _seed(sync_session)
        taxo = load_taxonomy_map(sync_session)
        assert taxo == {
            ("genre", 5): (house.id, "House"),
            ("genre", 6): (techno.id, "Techno"),
            ("sub_genre", 12): (deep.id, "House"),
        }

    def test_cached_until_ttl(self, sync_session):
        _seed(sync_session)
        first = load_taxonomy_map(sync_session, now=1000.0)
        sync_session.add(GenreTaxonomy(beatport_id=7, kind="genre", name="Tech House"))
        sync_session.commit()
        # Within the TTL: the cached map is served (new row not seen).
        assert load_taxonomy_map(sync_session, now=1001.0) is first
        assert ("genre", 7) not in load_taxonomy_map(sync_session, now=1001.0)
        # Past the TTL: re-read.
        later = 1000.0 + gt.TAXONOMY_CACHE_TTL_SECONDS + 1
        assert ("genre", 7) in load_taxonomy_map(sync_session, now=later)

    def test_empty_table_not_cached(self, sync_session):
        assert load_taxonomy_map(sync_session, now=1000.0) == {}
        _seed(sync_session)
        # Seeded after the first (empty) read: seen immediately.
        assert ("genre", 5) in load_taxonomy_map(sync_session, now=1001.0)


# ── enrich_from_beatport — canonical genre ──


BP = {"id": "777", "genre": {"id": 5, "name": "House"}, "sub_genre": {"id": 12, "name": "Deep House"}}


class TestEnrichCanonicalGenre:
    def test_initial_write_source_beatport(self, sync_session):
        house, _t, deep = _seed(sync_session)
        entry = _cat(sync_session)
        changed = enrich_from_beatport(entry, BP, session=sync_session)
        assert changed is True
        assert entry.genre_id == house.id
        assert entry.sub_genre_id == deep.id
        assert entry.genre_family == "House"
        assert entry.genre_source == "beatport"
        assert entry.genre_detail is None
        assert entry.genre_confidence is None
        assert entry.genre_set_at is not None

    def test_raw_genres_behaviour_unchanged(self, sync_session):
        _seed(sync_session)
        empty = _cat(sync_session)
        enrich_from_beatport(empty, BP, session=sync_session)
        assert empty.genres == ["House"]  # filled when empty
        filled = _cat(sync_session, genres=["Jazz"])
        enrich_from_beatport(filled, BP, session=sync_session)
        assert filled.genres == ["Jazz"]  # never overwritten
        assert filled.genre_source == "beatport"

    def test_forced_admin_genre_kept(self, sync_session):
        _house, techno, _d = _seed(sync_session)
        entry = _cat(
            sync_session, beatport_id="777", genres=["X"],
            genre_id=techno.id, genre_family="Techno",
            genre_source="admin", genre_forced=True,
        )
        changed = enrich_from_beatport(entry, BP, session=sync_session)
        assert changed is False
        assert entry.genre_id == techno.id
        assert entry.genre_source == "admin"
        assert entry.genre_forced is True

    def test_model_genre_overwritten(self, sync_session):
        house, techno, _d = _seed(sync_session)
        entry = _cat(
            sync_session, beatport_id="777", genres=["X"],
            genre_id=techno.id, genre_family="Techno",
            genre_source="model", genre_confidence=0.7,
        )
        changed = enrich_from_beatport(entry, BP, session=sync_session)
        assert changed is True
        assert entry.genre_id == house.id
        assert entry.genre_source == "beatport"
        assert entry.genre_confidence is None

    def test_no_taxonomy_no_write_no_error(self, sync_session):
        entry = _cat(sync_session)  # empty genre_taxonomy
        changed = enrich_from_beatport(entry, BP, session=sync_session)
        assert changed is True  # beatport_id + raw genres still written
        assert entry.beatport_id == "777"
        assert entry.genre_id is None
        assert entry.genre_source is None

    def test_no_session_no_taxonomy_no_write(self, sync_session):
        _seed(sync_session)
        entry = _cat(sync_session)
        enrich_from_beatport(entry, BP)
        assert entry.genre_source is None

    def test_explicit_taxonomy_without_session(self, sync_session):
        house, _t, deep = _seed(sync_session)
        taxo = load_taxonomy_map(sync_session)
        entry = _cat(sync_session)
        enrich_from_beatport(entry, BP, taxonomy=taxo)
        assert (entry.genre_id, entry.sub_genre_id) == (house.id, deep.id)

    def test_changed_only_by_genre(self, sync_session):
        _seed(sync_session)
        # Everything else already in place: only the canonical genre changes.
        entry = _cat(sync_session, beatport_id="777", genres=["House"])
        assert enrich_from_beatport(entry, BP, session=sync_session) is True
        # Second pass: identical → nothing changed.
        assert enrich_from_beatport(entry, BP, session=sync_session) is False

    def test_unknown_genre_no_write(self, sync_session):
        _seed(sync_session)
        entry = _cat(sync_session, beatport_id="777", genres=["House"])
        changed = enrich_from_beatport(
            entry, {"id": "777", "genre": {"id": 4242, "name": "New"}},
            session=sync_session,
        )
        assert changed is False
        assert entry.genre_id is None

    def test_old_payload_accepted(self, sync_session):
        _seed(sync_session)
        entry = _cat(sync_session)
        changed = enrich_from_beatport(
            entry, {"id": "777", "genre": {"name": "House"}}, session=sync_session
        )
        assert changed is True
        assert entry.genres == ["House"]
        assert entry.genre_id is None

    def test_set_at_uses_utc_now(self, sync_session):
        _seed(sync_session)
        entry = _cat(sync_session)
        before = datetime.now(timezone.utc)
        enrich_from_beatport(entry, BP, session=sync_session)
        assert entry.genre_set_at >= before
