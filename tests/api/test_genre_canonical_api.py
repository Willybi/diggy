"""C16 L9 — canonical genre API: exposed fields, « Autre » filters on the 5 lists,
public taxonomy, admin corrections on Track Detail."""

from datetime import datetime, timezone

import pytest
from models import (
    AdminAuditLog,
    Artist,
    CatalogArtist,
    CatalogEntry,
    DJSet,
    GenreTaxonomy,
    RadarTrack,
    RadarTrend,
    WatchedEntity,
)
from sqlalchemy import select
from workers.genre_families import FAMILY_ORDER
from workers.genre_taxonomy import clear_taxonomy_cache


@pytest.fixture(autouse=True)
def _fresh_taxonomy_cache():
    # The taxonomy is cached per process: these tests seed genre_taxonomy, so the
    # cache is emptied around each one (here, not in the conftest).
    clear_taxonomy_cache()
    yield
    clear_taxonomy_cache()


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _taxonomy(db):
    rows = {
        "house": GenreTaxonomy(
            beatport_id=5, kind="genre", name="House", family="house",
            category="electronic", description="Four on the floor",
        ),
        "techno": GenreTaxonomy(
            beatport_id=6, kind="genre", name="Techno (Peak Time / Driving)",
            family="techno", category="electronic",
        ),
        "pop": GenreTaxonomy(
            beatport_id=107, kind="genre", name="Pop", family="other",
            category="open_format",
        ),
    }
    db.add_all(rows.values())
    await db.flush()
    rows["deep"] = GenreTaxonomy(
        beatport_id=500, kind="sub_genre", name="Deep Tech", family="house",
        category="electronic", parent_id=rows["house"].id, description="Deeper",
    )
    rows["indie_pop"] = GenreTaxonomy(
        beatport_id=501, kind="sub_genre", name="Indie Pop", family="other",
        category="open_format", parent_id=rows["pop"].id,
    )
    db.add_all([rows["deep"], rows["indie_pop"]])
    await db.commit()
    return {k: v.id for k, v in rows.items()}


async def _track(db, title, *, family=None, genre_id=None, sub_genre_id=None,
                 source=None, detail=None, forced=False, **extra):
    c = CatalogEntry(
        title=title, artist="Artist", normalized_key=f"artist|{title.lower()}",
        scope="shared", genre_family=family, genre_id=genre_id,
        sub_genre_id=sub_genre_id, genre_source=source, genre_detail=detail,
        genre_forced=forced, **extra,
    )
    db.add(c)
    await db.commit()
    await db.refresh(c)
    return c


def _ids(resp):
    return {it["id"] for it in resp.json()["items"]}


# ── Exposed fields ───────────────────────────────────────────────────────────


class TestTrackFields:
    async def test_list_resolves_genre_names(self, client, db):
        tax = await _taxonomy(db)
        house = await _track(
            db, "Classified", family="house", genre_id=tax["house"],
            sub_genre_id=tax["deep"], source="beatport",
        )
        raw = await _track(db, "Unclassified")

        r = await client.get("/api/catalog/")
        assert r.status_code == 200
        items = {it["id"]: it for it in r.json()["items"]}
        it = items[house.id]
        assert it["genre"] == {"id": tax["house"], "name": "House"}
        assert it["sub_genre"] == {"id": tax["deep"], "name": "Deep Tech"}
        assert it["genre_family"] == "house"
        assert it["genre_source"] == "beatport"
        assert it["genre_detail"] is None
        un = items[raw.id]
        assert un["genre"] is None and un["sub_genre"] is None
        assert un["genre_family"] is None and un["genre_source"] is None

    async def _forced(self, db):
        tax = await _taxonomy(db)
        return await _track(
            db, "Forced", family="house", genre_id=tax["house"], source="admin",
            forced=True, ai_flagged_at=datetime.now(timezone.utc),
        )

    async def test_detail_admin_fields_for_admin(self, admin_client, db):
        t = await self._forced(db)
        admin = (await admin_client.get(f"/api/catalog/{t.id}")).json()
        assert admin["genre"]["name"] == "House"
        assert admin["genre_forced"] is True
        assert admin["ai_flagged_at"] is not None

    # (auth_client and admin_client share the same dependency overrides, so each
    # viewer gets its own test.)
    async def _assert_no_admin_fields(self, c, t):
        data = (await c.get(f"/api/catalog/{t.id}")).json()
        assert data["genre"]["name"] == "House"
        assert data["genre_forced"] is None
        assert data["genre_confidence"] is None
        assert data["ai_flagged_at"] is None

    async def test_detail_no_admin_fields_for_user(self, auth_client, db):
        await self._assert_no_admin_fields(auth_client, await self._forced(db))

    async def test_detail_no_admin_fields_for_guest(self, client, db):
        await self._assert_no_admin_fields(client, await self._forced(db))

    async def test_detail_unclassified(self, client, db):
        await _taxonomy(db)
        t = await _track(db, "Nothing")
        data = (await client.get(f"/api/catalog/{t.id}")).json()
        assert data["genre"] is None and data["genre_family"] is None

    async def test_similarity_rows_carry_genre(self, db):
        from services.similarity_service import _build_result_items

        tax = await _taxonomy(db)
        t = await _track(db, "Sim", family="techno", genre_id=tax["techno"],
                         source="model")
        comps = {"sets": 0.0, "playlists": 0.0, "style": 0.0, "context": 0.0}
        rows = await _build_result_items(db, [(t.id, 0.5, comps, [])], None)
        assert rows[0]["genre"]["name"] == "Techno (Peak Time / Driving)"
        assert rows[0]["genre_family"] == "techno"
        assert rows[0]["sub_genre"] is None


# ── Explorer ─────────────────────────────────────────────────────────────────


class TestExplorerFilters:
    async def _seed(self, db):
        tax = await _taxonomy(db)
        house = await _track(db, "H", family="house", genre_id=tax["house"],
                             sub_genre_id=tax["deep"], source="beatport")
        techno = await _track(db, "T", family="techno", genre_id=tax["techno"],
                              source="beatport")
        other = await _track(db, "O", family="other", genre_id=tax["pop"],
                             source="beatport")
        other_detail = await _track(db, "OD", family="other", detail="Jazz",
                                    source="admin")
        raw = await _track(db, "U")
        return tax, house, techno, other, other_detail, raw

    async def test_other_hidden_by_default(self, client, db):
        _, house, techno, other, od, raw = await self._seed(db)
        r = await client.get("/api/catalog/")
        assert _ids(r) == {house.id, techno.id, raw.id}
        assert r.json()["total"] == 3

    async def test_include_other(self, client, db):
        _, house, techno, other, od, raw = await self._seed(db)
        r = await client.get("/api/catalog/", params={"include_other": "true"})
        assert _ids(r) == {house.id, techno.id, other.id, od.id, raw.id}
        assert r.json()["total"] == 5

    async def test_family_filter(self, client, db):
        _, house, techno, other, od, raw = await self._seed(db)
        r = await client.get("/api/catalog/", params={"family": "house,techno"})
        assert _ids(r) == {house.id, techno.id}
        assert r.json()["total"] == 2

    async def test_family_other_implies_include_other(self, client, db):
        _, house, techno, other, od, raw = await self._seed(db)
        r = await client.get("/api/catalog/", params={"family": "other"})
        assert _ids(r) == {other.id, od.id}
        r = await client.get("/api/catalog/", params={"family": "house,other"})
        assert _ids(r) == {house.id, other.id, od.id}

    async def test_genre_id_matches_genre_or_sub_genre(self, client, db):
        tax, house, techno, other, od, raw = await self._seed(db)
        r = await client.get("/api/catalog/", params={"genre_id": str(tax["deep"])})
        assert _ids(r) == {house.id}
        r = await client.get(
            "/api/catalog/", params={"genre_id": f"{tax['house']},{tax['techno']}"}
        )
        assert _ids(r) == {house.id, techno.id}
        # A genre id of the « Autre » family stays hidden without include_other.
        r = await client.get("/api/catalog/", params={"genre_id": str(tax["pop"])})
        assert _ids(r) == set()
        r = await client.get(
            "/api/catalog/",
            params={"genre_id": str(tax["pop"]), "include_other": "true"},
        )
        assert _ids(r) == {other.id}

    async def test_whole_family_union_genre_of_another_family(self, client, db):
        # A family-only title (no fine genre) of the whole-checked family must
        # stay: family ∪ genre_id, never family ∩ genre_id.
        tax, house, techno, other, od, raw = await self._seed(db)
        techno_fam = await _track(db, "TF", family="techno", source="model")
        await _track(db, "HF", family="house", source="model")
        r = await client.get(
            "/api/catalog/", params={"family": "techno", "genre_id": str(tax["deep"])}
        )
        assert _ids(r) == {house.id, techno.id, techno_fam.id}
        assert r.json()["total"] == 3

    async def test_other_union_genre(self, client, db):
        tax, house, techno, other, od, raw = await self._seed(db)
        await _track(db, "HF", family="house", source="model")
        r = await client.get(
            "/api/catalog/", params={"family": "other", "genre_id": str(tax["house"])}
        )
        assert _ids(r) == {house.id, other.id, od.id}
        assert r.json()["total"] == 3

    async def test_single_selection_unchanged(self, client, db):
        tax, house, techno, other, od, raw = await self._seed(db)
        techno_fam = await _track(db, "TF", family="techno", source="model")
        r = await client.get("/api/catalog/", params={"family": "techno"})
        assert _ids(r) == {techno.id, techno_fam.id}
        assert r.json()["total"] == 2
        r = await client.get("/api/catalog/", params={"genre_id": str(tax["deep"])})
        assert _ids(r) == {house.id}
        assert r.json()["total"] == 1

    async def test_unknown_family_400(self, client, db):
        r = await client.get("/api/catalog/", params={"family": "house,polka"})
        assert r.status_code == 400


# ── Radar ────────────────────────────────────────────────────────────────────


class TestRadarFilters:
    async def _seed(self, db, mocker):
        from schemas import RecommendationItem, RecommendationList

        tax = await _taxonomy(db)
        trend_house = await _track(db, "TH", family="house", genre_id=tax["house"],
                                   source="beatport")
        trend_other = await _track(db, "TO", family="other", genre_id=tax["pop"],
                                   source="beatport")
        reco_other = await _track(db, "RO", family="other", genre_id=tax["pop"],
                                  sub_genre_id=tax["indie_pop"], source="model")
        reco_deep = await _track(db, "RD", family="house", genre_id=tax["house"],
                                 sub_genre_id=tax["deep"], source="model")
        reco_raw = await _track(db, "RU")
        for rank, t in enumerate((trend_house, trend_other), start=1):
            db.add(RadarTrend(catalog_id=t.id, trend_score=5.0, family="house",
                              rank_in_family=rank, rank_global=rank))
        await db.commit()

        def _reco(c, score):
            # Built WITHOUT genre fields, like a reco cached before C16: the feed
            # must re-read the canonical genre from the DB.
            return RecommendationItem(
                id=c.id, title=c.title, artist=c.artist, isrc=None, bpm=None,
                key=None, duration_ms=None, release_date=None, created_at=None,
                reco_score=score,
            )

        mocker.patch(
            "services.recommendation_service.get_recommendations",
            return_value=RecommendationList(
                items=[_reco(reco_other, 3.0), _reco(reco_deep, 2.0),
                       _reco(reco_raw, 1.0)]
            ),
        )
        return tax, trend_house, trend_other, reco_other, reco_deep, reco_raw

    async def test_other_hidden_by_default_on_trend_and_reco(
        self, auth_client, db, mocker
    ):
        _, th, to, ro, rd, ru = await self._seed(db, mocker)
        r = await auth_client.get("/api/radar/feed")
        assert r.status_code == 200
        assert _ids(r) == {th.id, rd.id, ru.id}
        assert r.json()["total"] == 3
        items = {it["id"]: it for it in r.json()["items"]}
        assert items[rd.id]["sub_genre"] == {"id": rd.sub_genre_id, "name": "Deep Tech"}

    async def test_include_other(self, auth_client, db, mocker):
        _, th, to, ro, rd, ru = await self._seed(db, mocker)
        r = await auth_client.get("/api/radar/feed", params={"include_other": "true"})
        assert _ids(r) == {th.id, to.id, ro.id, rd.id, ru.id}
        assert r.json()["total"] == 5

    async def test_family_and_genre_id_on_reco_rows(self, auth_client, db, mocker):
        tax, th, to, ro, rd, ru = await self._seed(db, mocker)
        r = await auth_client.get("/api/radar/feed", params={"family": "other"})
        assert _ids(r) == {to.id, ro.id}
        r = await auth_client.get("/api/radar/feed",
                                  params={"genre_id": str(tax["deep"])})
        assert _ids(r) == {rd.id}
        r = await auth_client.get(
            "/api/radar/feed",
            params={"genre_id": str(tax["indie_pop"]), "include_other": "true"},
        )
        assert _ids(r) == {ro.id}

    async def _seed_union(self, db, mocker):
        """Trend AND reco rows, each with a family-only title (no fine genre)."""
        from schemas import RecommendationItem, RecommendationList

        tax, th, to, ro, rd, ru = await self._seed(db, mocker)
        trend_tf = await _track(db, "TTF", family="techno", source="model")
        reco_tf = await _track(db, "RTF", family="techno", source="model")
        db.add(RadarTrend(catalog_id=trend_tf.id, trend_score=4.0, family="techno",
                          rank_in_family=1, rank_global=3))
        await db.commit()

        def _reco(c, score):
            return RecommendationItem(
                id=c.id, title=c.title, artist=c.artist, isrc=None, bpm=None,
                key=None, duration_ms=None, release_date=None, created_at=None,
                reco_score=score,
            )

        mocker.patch(
            "services.recommendation_service.get_recommendations",
            return_value=RecommendationList(
                items=[_reco(ro, 3.0), _reco(rd, 2.0), _reco(ru, 1.0),
                       _reco(reco_tf, 0.5)]
            ),
        )
        return tax, th, to, ro, rd, ru, trend_tf, reco_tf

    async def test_whole_family_union_genre_of_another_family(
        self, auth_client, db, mocker
    ):
        tax, th, to, ro, rd, ru, ttf, rtf = await self._seed_union(db, mocker)
        r = await auth_client.get(
            "/api/radar/feed",
            params={"family": "techno", "genre_id": str(tax["deep"])},
        )
        # Trend family-only (TTF) + reco family-only (RTF) + reco deep (RD).
        assert _ids(r) == {ttf.id, rtf.id, rd.id}
        assert r.json()["total"] == 3

    async def test_other_union_genre(self, auth_client, db, mocker):
        tax, th, to, ro, rd, ru, ttf, rtf = await self._seed_union(db, mocker)
        r = await auth_client.get(
            "/api/radar/feed",
            params={"family": "other", "genre_id": str(tax["house"])},
        )
        # « Autre » trend + reco rows, plus the house-genre trend + reco rows.
        assert _ids(r) == {to.id, ro.id, th.id, rd.id}
        assert r.json()["total"] == 4

    async def test_single_selection_unchanged(self, auth_client, db, mocker):
        tax, th, to, ro, rd, ru, ttf, rtf = await self._seed_union(db, mocker)
        r = await auth_client.get("/api/radar/feed", params={"family": "techno"})
        assert _ids(r) == {ttf.id, rtf.id}
        assert r.json()["total"] == 2
        r = await auth_client.get("/api/radar/feed",
                                  params={"genre_id": str(tax["deep"])})
        assert _ids(r) == {rd.id}
        assert r.json()["total"] == 1

    async def test_unknown_family_400(self, auth_client, db, mocker):
        await self._seed(db, mocker)
        r = await auth_client.get("/api/radar/feed", params={"family": "nope"})
        assert r.status_code == 400


# ── Sets ─────────────────────────────────────────────────────────────────────


class TestSetFilters:
    async def _seed(self, db):
        # YouTube sets: metadata-only rows stay listed with 0 tracks.
        sets = {
            fam or "none": DJSet(source="youtube", title=f"Set {fam}", genre_family=fam)
            for fam in ("house", "other", None)
        }
        db.add_all(sets.values())
        await db.commit()
        return {k: v.id for k, v in sets.items()}

    async def test_other_hidden_by_default(self, client, db):
        ids = await self._seed(db)
        r = await client.get("/api/sets/")
        assert _ids(r) == {ids["house"], ids["none"]}
        assert r.json()["total"] == 2
        items = {it["id"]: it for it in r.json()["items"]}
        assert items[ids["house"]]["genre_family"] == "house"
        assert items[ids["none"]]["genre_family"] is None

    async def test_include_other_and_family(self, client, db):
        ids = await self._seed(db)
        r = await client.get("/api/sets/", params={"include_other": "true"})
        assert r.json()["total"] == 3
        r = await client.get("/api/sets/", params={"family": "other"})
        assert _ids(r) == {ids["other"]}
        r = await client.get("/api/sets/", params={"family": "house"})
        assert _ids(r) == {ids["house"]}
        assert r.json()["total"] == 1

    async def test_unknown_family_400(self, client, db):
        r = await client.get("/api/sets/", params={"family": "bogus"})
        assert r.status_code == 400

    async def test_detail_exposes_family(self, client, db):
        ids = await self._seed(db)
        data = (await client.get(f"/api/sets/{ids['other']}")).json()
        assert data["genre_family"] == "other"


# ── Artists ──────────────────────────────────────────────────────────────────


class TestArtistFilters:
    async def _seed(self, db):
        artists = {
            fam or "none": Artist(name=f"Artist {fam}", normalized_name=f"artist {fam}",
                                  genre_family=fam)
            for fam in ("house", "other", None)
        }
        db.add_all(artists.values())
        await db.commit()
        return {k: v.id for k, v in artists.items()}

    async def test_other_hidden_by_default(self, client, db):
        ids = await self._seed(db)
        r = await client.get("/api/artists/", params={"sort": "alpha"})
        data = r.json()
        assert _ids(r) == {ids["house"], ids["none"]}
        assert data["total"] == 2
        assert sum(data["pillarCounts"].values()) == 2
        items = {it["id"]: it for it in data["items"]}
        assert items[ids["house"]]["genre_family"] == "house"

    async def test_include_other_and_genre_family(self, client, db):
        ids = await self._seed(db)
        r = await client.get("/api/artists/", params={"include_other": "true"})
        assert r.json()["total"] == 3
        assert sum(r.json()["pillarCounts"].values()) == 3
        r = await client.get("/api/artists/", params={"genre_family": "other"})
        assert _ids(r) == {ids["other"]}
        r = await client.get("/api/artists/", params={"genre_family": "house"})
        assert _ids(r) == {ids["house"]}

    async def test_unknown_family_400(self, client, db):
        r = await client.get("/api/artists/", params={"genre_family": "x"})
        assert r.status_code == 400

    async def test_admin_link_panel_keeps_other(self, client, db):
        a = Artist(name="Pop Singer", normalized_name="pop singer", genre_family="other")
        db.add(a)
        t = await _track(db, "Song")
        db.add(CatalogArtist(catalog_id=t.id, artist_id=a.id, role="main", position=0))
        await db.commit()
        r = await client.get("/api/artists/", params={"no_deezer": "true"})
        assert a.id in _ids(r)

    async def test_detail_exposes_family(self, client, db):
        ids = await self._seed(db)
        data = (await client.get(f"/api/artists/{ids['other']}")).json()
        assert data["genre_family"] == "other"


# ── Playlists ────────────────────────────────────────────────────────────────


class TestPlaylistFilters:
    async def _playlist(self, db, name, families):
        p = WatchedEntity(external_id=f"pl-{name}", source="deezer", title=name)
        db.add(p)
        await db.commit()
        for i, fam in enumerate(families):
            t = await _track(db, f"{name}-{i}", family=fam)
            db.add(RadarTrack(watched_entity_id=p.id, external_track_id=f"{name}-{i}",
                              source="deezer", title=t.title, catalog_id=t.id))
            if i == 0:  # a repeated radar row never counts the track twice
                db.add(RadarTrack(watched_entity_id=p.id,
                                  external_track_id=f"{name}-{i}-dup",
                                  source="deezer", title=t.title, catalog_id=t.id))
        await db.commit()
        return p.id

    async def _seed(self, db):
        return {
            # 3 Autre / 4 classified = 0.75 → « mostly Autre »
            "other": await self._playlist(db, "other", ["other"] * 3 + ["house"]),
            # 2/2 tie → House wins (Autre last in the tie-break) → shown
            "tie": await self._playlist(db, "tie", ["other", "other", "house", "house"]),
            # Under GENRE_FAMILY_MIN_TRACKS (3) classified tracks → no family
            "small": await self._playlist(db, "small", ["other", "other", None]),
            "raw": await self._playlist(db, "raw", [None, None, None]),
        }

    async def test_mostly_other_hidden_by_default(self, client, db, monkeypatch):
        monkeypatch.delenv("GENRE_FAMILY_MIN_SHARE", raising=False)
        monkeypatch.delenv("GENRE_FAMILY_MIN_TRACKS", raising=False)
        ids = await self._seed(db)
        r = await client.get("/api/watchlist/browse")
        assert _ids(r) == {ids["tie"], ids["small"], ids["raw"]}
        assert r.json()["total"] == 3
        fams = {it["id"]: it["genre_family"] for it in r.json()["items"]}
        assert fams == {ids["tie"]: "house", ids["small"]: None, ids["raw"]: None}

    async def test_include_other(self, client, db, monkeypatch):
        monkeypatch.delenv("GENRE_FAMILY_MIN_SHARE", raising=False)
        monkeypatch.delenv("GENRE_FAMILY_MIN_TRACKS", raising=False)
        ids = await self._seed(db)
        r = await client.get("/api/watchlist/browse", params={"include_other": "true"})
        assert r.json()["total"] == 4
        fams = {it["id"]: it["genre_family"] for it in r.json()["items"]}
        assert fams[ids["other"]] == "other"

    async def test_shared_thresholds(self, client, db, monkeypatch):
        ids = await self._seed(db)
        # A stricter share (read by genre_dominance) un-hides the 0.75 playlist.
        monkeypatch.setenv("GENRE_FAMILY_MIN_SHARE", "0.8")
        monkeypatch.delenv("GENRE_FAMILY_MIN_TRACKS", raising=False)
        r = await client.get("/api/watchlist/browse")
        assert ids["other"] in _ids(r)
        fams = {it["id"]: it["genre_family"] for it in r.json()["items"]}
        assert fams[ids["other"]] is None
        # A lower track minimum makes the 2-track playlist « mostly Autre ».
        monkeypatch.setenv("GENRE_FAMILY_MIN_SHARE", "0.5")
        monkeypatch.setenv("GENRE_FAMILY_MIN_TRACKS", "2")
        r = await client.get("/api/watchlist/browse")
        assert ids["small"] not in _ids(r)
        assert ids["other"] not in _ids(r)


# ── Public taxonomy ──────────────────────────────────────────────────────────


class TestTaxonomy:
    async def test_public_and_ordered(self, client, db):
        tax = await _taxonomy(db)
        r = await client.get("/api/genres/taxonomy")
        assert r.status_code == 200
        data = r.json()
        assert [f["key"] for f in data["families"]] == list(FAMILY_ORDER)
        fam = {f["key"]: f for f in data["families"]}
        assert fam["other"]["label"] == "Autre"
        assert fam["house"]["genre_count"] == 1
        assert fam["trance"]["genre_count"] == 0
        assert [g["name"] for g in data["genres"]] == [
            "House", "Techno (Peak Time / Driving)", "Pop",
        ]
        house = data["genres"][0]
        assert house["category"] == "electronic"
        assert house["description"] == "Four on the floor"
        assert house["sub_genres"] == [
            {"id": tax["deep"], "name": "Deep Tech", "description": "Deeper"}
        ]

    async def test_family_track_counts(self, client, db, fake_redis):
        tax = await _taxonomy(db)
        await _track(db, "H1", family="house", genre_id=tax["house"], source="beatport")
        await _track(db, "H2", family="house", genre_id=tax["house"], source="beatport")
        await _track(db, "P1", family="other", genre_id=tax["pop"], source="beatport")
        await _track(db, "Masked", family="house", hidden_reason="farm_fort")
        await _track(db, "Unclassified")
        r = await client.get("/api/genres/taxonomy")
        fam = {f["key"]: f for f in r.json()["families"]}
        assert fam["house"]["track_count"] == 2  # masked row not counted
        assert fam["other"]["track_count"] == 1
        assert fam["techno"]["track_count"] == 0

        # Cached: a new track does not move the count until the TTL expires.
        await _track(db, "H3", family="house", genre_id=tax["house"], source="beatport")
        r = await client.get("/api/genres/taxonomy")
        fam = {f["key"]: f for f in r.json()["families"]}
        assert fam["house"]["track_count"] == 2
        assert await fake_redis.get("genres:family_track_counts")

    def test_allowlisted_in_jwt_middleware(self):
        from auth_middleware import _is_exempt

        assert _is_exempt("GET", "/api/genres/taxonomy")


# ── Admin corrections ────────────────────────────────────────────────────────


async def _audit_actions(db, catalog_id):
    rows = await db.execute(
        select(AdminAuditLog.action).where(AdminAuditLog.target_id == catalog_id)
    )
    return [r[0] for r in rows.all()]


class TestAdminGenre:
    async def test_set_genre_and_sub_genre(self, admin_client, db):
        tax = await _taxonomy(db)
        t = await _track(db, "Raw")
        r = await admin_client.patch(
            f"/api/admin/catalog/{t.id}/genre",
            json={"genre_id": tax["house"], "sub_genre_id": tax["deep"]},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["genre"]["name"] == "House"
        assert data["sub_genre"]["name"] == "Deep Tech"
        assert data["genre_family"] == "house"
        assert data["genre_source"] == "admin"
        assert data["genre_forced"] is False
        assert "catalog_genre_set" in await _audit_actions(db, t.id)

    async def test_sub_genre_of_another_genre_400(self, admin_client, db):
        tax = await _taxonomy(db)
        t = await _track(db, "Raw")
        r = await admin_client.patch(
            f"/api/admin/catalog/{t.id}/genre",
            json={"genre_id": tax["techno"], "sub_genre_id": tax["deep"]},
        )
        assert r.status_code == 400

    async def test_unknown_genre_400(self, admin_client, db):
        tax = await _taxonomy(db)
        t = await _track(db, "Raw")
        r = await admin_client.patch(f"/api/admin/catalog/{t.id}/genre",
                                     json={"genre_id": tax["deep"]})
        assert r.status_code == 400

    async def test_family_alone_only_for_other(self, admin_client, db):
        await _taxonomy(db)
        t = await _track(db, "Raw")
        r = await admin_client.patch(f"/api/admin/catalog/{t.id}/genre",
                                     json={"family": "house"})
        assert r.status_code == 400
        r = await admin_client.patch(f"/api/admin/catalog/{t.id}/genre",
                                     json={"family": "other", "detail": "Jazz"})
        assert r.status_code == 200
        data = r.json()
        assert data["genre"] is None
        assert data["genre_family"] == "other"
        assert data["genre_detail"] == "Jazz"

    async def test_beatport_genre_needs_force(self, admin_client, db):
        tax = await _taxonomy(db)
        t = await _track(db, "BP", family="house", genre_id=tax["house"],
                         source="beatport")
        r = await admin_client.patch(f"/api/admin/catalog/{t.id}/genre",
                                     json={"genre_id": tax["techno"]})
        assert r.status_code == 409
        r = await admin_client.patch(f"/api/admin/catalog/{t.id}/genre",
                                     json={"genre_id": tax["techno"], "force": True})
        assert r.status_code == 200
        assert r.json()["genre_forced"] is True
        assert r.json()["genre_family"] == "techno"
        await db.refresh(t)
        assert t.genre_source == "admin" and t.genre_forced is True

    async def test_delete_clears_forced_and_requeues_model(self, admin_client, db):
        tax = await _taxonomy(db)
        t = await _track(db, "F", family="house", genre_id=tax["house"],
                         source="admin", forced=True,
                         genre_model_at=datetime.now(timezone.utc))
        r = await admin_client.delete(f"/api/admin/catalog/{t.id}/genre")
        assert r.status_code == 200
        data = r.json()
        assert data["genre"] is None and data["genre_source"] is None
        assert data["genre_forced"] is False
        await db.refresh(t)
        assert t.genre_model_at is None
        assert t.genre_family is None
        assert "catalog_genre_clear" in await _audit_actions(db, t.id)

    async def test_delete_leaves_beatport_genre(self, admin_client, db):
        tax = await _taxonomy(db)
        t = await _track(db, "BP", family="house", genre_id=tax["house"],
                         source="beatport")
        r = await admin_client.delete(f"/api/admin/catalog/{t.id}/genre")
        assert r.status_code == 200
        assert r.json()["genre_source"] == "beatport"

    async def test_ai_flag_set_and_unset(self, admin_client, db):
        await _taxonomy(db)
        t = await _track(db, "AI")
        r = await admin_client.post(f"/api/admin/catalog/{t.id}/ai-flag",
                                    json={"flagged": True})
        assert r.status_code == 200
        assert r.json()["ai_flagged_at"] is not None
        await db.refresh(t)
        assert t.ai_flagged_at is not None
        assert t.hidden_reason is None  # a marker, never a masking
        r = await admin_client.post(f"/api/admin/catalog/{t.id}/ai-flag",
                                    json={"flagged": False})
        assert r.json()["ai_flagged_at"] is None
        assert (await _audit_actions(db, t.id)).count("catalog_ai_flag") == 2

    async def test_unknown_track_404(self, admin_client, db):
        await _taxonomy(db)
        assert (await admin_client.patch("/api/admin/catalog/999999/genre",
                                         json={"family": "other"})).status_code == 404
        assert (await admin_client.delete(
            "/api/admin/catalog/999999/genre")).status_code == 404
        assert (await admin_client.post("/api/admin/catalog/999999/ai-flag",
                                        json={"flagged": True})).status_code == 404

    async def test_non_admin_403(self, auth_client, db):
        t = await _track(db, "X")
        assert (await auth_client.patch(f"/api/admin/catalog/{t.id}/genre",
                                        json={"family": "other"})).status_code == 403
        assert (await auth_client.delete(
            f"/api/admin/catalog/{t.id}/genre")).status_code == 403
        assert (await auth_client.post(f"/api/admin/catalog/{t.id}/ai-flag",
                                       json={"flagged": True})).status_code == 403
