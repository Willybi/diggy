"""Tests for the C16 genre-taxonomy seed (scripts/seed_genre_taxonomy).

Exercises ``seed_taxonomy`` against a real sync SQLite session (``sync_session``
fixture) with fake Beatport answers — no network.
"""
import json
import os
import sys

from sqlalchemy import select

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

_SCRIPTS_PATH = os.path.join(_SERVER_PATH, "api", "scripts")
if _SCRIPTS_PATH not in sys.path:
    sys.path.insert(0, _SCRIPTS_PATH)

import seed_genre_taxonomy as seed  # noqa: E402
from models import GenreTaxonomy  # noqa: E402


def _endpoint_payload():
    """Genres + sub-genres from the dedicated endpoint (page dicts)."""
    return {
        "genres": {
            "results": [
                {"id": 5, "name": "House", "slug": "house"},
                {"id": 107, "name": "Pop", "description": "Pop music."},
                {"id": 4242, "name": "Brand New Genre"},
            ],
            "next": None,
        },
        "sub_genres": {
            "results": [
                {"id": 1, "name": "Acid", "genre": {"id": 5, "name": "House"}},
                {"id": 2, "name": "Synth-Pop", "genre_id": 107},
                {"id": 3, "name": "Lost", "genre": {"id": 777}},
            ]
        },
    }


def _rows(session):
    session.expire_all()
    return {
        (r.kind, r.beatport_id): r
        for r in session.execute(select(GenreTaxonomy)).scalars()
    }


class TestParseTaxonomy:
    def test_nested_sub_genres(self):
        payload = [
            {
                "id": 6,
                "name": "Techno (Peak Time / Driving)",
                "sub_genres": [{"id": 10, "name": "Peak Time"}],
            },
            {"id": 5, "name": "House"},
        ]
        genres, subs, source = seed.parse_taxonomy(payload)
        assert source == "nested"
        assert [g["beatport_id"] for g in genres] == [6, 5]
        assert subs == [
            {
                "beatport_id": 10,
                "name": "Peak Time",
                "description": None,
                "parent_beatport_id": 6,
            }
        ]

    def test_endpoint_and_none(self):
        _g, subs, source = seed.parse_taxonomy(_endpoint_payload())
        assert source == "endpoint"
        assert {s["beatport_id"]: s["parent_beatport_id"] for s in subs} == {
            1: 5,
            2: 107,
            3: 777,
        }
        _g, subs, source = seed.parse_taxonomy([{"id": 5, "name": "House"}])
        assert source == "none" and subs == []

    def test_skips_malformed(self):
        genres, _s, _src = seed.parse_taxonomy(
            [{"id": None, "name": "x"}, {"id": 5, "name": ""}, "junk", {"id": 5, "name": "House"}, {"id": 5, "name": "Dup"}]
        )
        assert genres == [{"beatport_id": 5, "name": "House", "description": None}]


class TestSeedTaxonomy:
    def test_creates_genres_and_sub_genres(self, sync_session):
        stats = seed.seed_taxonomy(sync_session, _endpoint_payload())
        sync_session.commit()
        rows = _rows(sync_session)

        house = rows[("genre", 5)]
        assert (house.family, house.category, house.parent_id) == ("house", "electronic", None)
        assert house.description is None
        assert house.created_at is not None and house.updated_at is not None

        pop = rows[("genre", 107)]
        assert (pop.family, pop.category) == ("other", "open_format")
        assert pop.description == "Pop music."

        acid = rows[("sub_genre", 1)]
        assert acid.parent_id == house.id
        assert (acid.family, acid.category) == ("house", "electronic")
        synth = rows[("sub_genre", 2)]
        assert synth.parent_id == pop.id
        assert (synth.family, synth.category) == ("other", "open_format")

        unknown = rows[("genre", 4242)]
        assert unknown.family is None and unknown.category is None
        assert stats["unknown_family"] == [(4242, "Brand New Genre")]

        lost = rows[("sub_genre", 3)]
        assert lost.parent_id is None and lost.family is None
        assert stats["orphan_sub_genres"] == [(3, "Lost", 777)]

        assert stats["genres_read"] == 3 and stats["sub_genres_read"] == 3
        assert stats["created"] == {"genre": 3, "sub_genre": 3}
        assert stats["descriptions_found"] == 1

    def test_second_run_is_idempotent(self, sync_session):
        seed.seed_taxonomy(sync_session, _endpoint_payload())
        sync_session.commit()
        stamps = {k: r.updated_at for k, r in _rows(sync_session).items()}

        stats = seed.seed_taxonomy(sync_session, _endpoint_payload())
        sync_session.commit()
        assert stats["created"] == {"genre": 0, "sub_genre": 0}
        assert stats["updated"] == {"genre": 0, "sub_genre": 0}
        assert stats["unchanged"] == {"genre": 3, "sub_genre": 3}
        assert stats["disappeared"] == []
        assert {k: r.updated_at for k, r in _rows(sync_session).items()} == stamps

    def test_name_update_and_disappeared(self, sync_session):
        seed.seed_taxonomy(sync_session, _endpoint_payload())
        sync_session.commit()

        payload = _endpoint_payload()
        payload["genres"]["results"][0]["name"] = "House (Classic)"
        payload["genres"]["results"].pop(2)  # 4242 gone from Beatport
        payload["genres"]["results"][1].pop("description")  # absent → kept
        stats = seed.seed_taxonomy(sync_session, payload)
        sync_session.commit()

        rows = _rows(sync_session)
        assert rows[("genre", 5)].name == "House (Classic)"
        assert rows[("genre", 107)].description == "Pop music."
        assert ("genre", 4242) in rows  # never deleted
        assert stats["updated"]["genre"] == 1
        assert stats["updated_examples"] == [("genre", 5, ["name"])]
        assert stats["disappeared"] == [("genre", 4242, "Brand New Genre")]

    def test_dry_run_writes_nothing(self, sync_session):
        stats = seed.seed_taxonomy(sync_session, _endpoint_payload())
        sync_session.rollback()
        assert stats["created"] == {"genre": 3, "sub_genre": 3}
        assert _rows(sync_session) == {}

    def test_no_description_reported(self, sync_session, capsys):
        payload = [{"id": 5, "name": "House"}]
        stats = seed.seed_taxonomy(sync_session, payload)
        assert stats["descriptions_found"] == 0
        assert _rows(sync_session)[("genre", 5)].description is None
        seed._print_report(stats, apply=False)
        assert "aucune description fournie par l'API" in capsys.readouterr().out


class TestMain:
    def test_from_json_without_genres_fails(self, tmp_path):
        f = tmp_path / "empty.json"
        f.write_text(json.dumps({"genres": []}), encoding="utf-8")
        assert seed.main(from_json=str(f)) == 1

    def test_beatport_stop_error_exits_nonzero(self, monkeypatch, capsys):
        def _boom():
            raise seed.TaxonomyFetchError("arrêt Beatport (BeatportRateLimited)")

        def _no_engine():
            raise AssertionError("the DB must not be opened")

        monkeypatch.setattr(seed, "fetch_taxonomy_payload", _boom)
        monkeypatch.setattr(seed, "_get_engine", _no_engine)
        assert seed.main(apply=True) == 2
        assert "rien écrit" in capsys.readouterr().out

    def test_fetch_translates_stop_error(self, monkeypatch):
        import pytest
        from workers import beatport_curation
        from workers.async_http import BeatportRateLimited

        def _run(_factory, beatport_reserve=0):
            raise BeatportRateLimited(429, "/catalog/genres/")

        monkeypatch.setattr(beatport_curation, "run_beatport", _run)
        with pytest.raises(seed.TaxonomyFetchError, match="429"):
            seed.fetch_taxonomy_payload()

    def test_fetch_reads_sub_genre_endpoint_when_not_nested(self, monkeypatch):
        import asyncio

        from workers import beatport_curation

        calls = []

        class _Pool:
            async def beatport_api_get(self, path, params=None):
                calls.append(path)
                if path == "/catalog/genres/":
                    return {"results": [{"id": 5, "name": "House"}], "next": None}
                return {"results": [{"id": 1, "name": "Acid", "genre": {"id": 5}}]}

        def _run(factory, beatport_reserve=0):
            assert beatport_reserve == 0
            return asyncio.run(factory(_Pool()))

        monkeypatch.setattr(beatport_curation, "run_beatport", _run)
        payload = seed.fetch_taxonomy_payload()
        assert calls == ["/catalog/genres/", "/catalog/sub-genres/"]
        _g, subs, source = seed.parse_taxonomy(payload)
        assert source == "endpoint" and subs[0]["parent_beatport_id"] == 5
