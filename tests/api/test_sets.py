"""Tests for /api/sets endpoints."""
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from main import app
from models import (
    Artist,
    CatalogEntry,
    DJSet,
    SetArtist,
    SetTrack,
    User,
    UserOpinion,
    UserSetFollow,
    UserTrack,
)
from sqlalchemy import select


async def _attach_identified_track(
    db, set_obj, *, position=1, title=None, artist=None, genres=None, is_id=False
):
    """Attach an identified catalog track to a set so it clears the list's
    ``having(identified > 0)`` gate. normalized_key is derived from the set id +
    position to stay globally unique across a test."""
    title = title or f"trk-{set_obj.id}-{position}"
    artist = artist or f"art-{set_obj.id}-{position}"
    cat = CatalogEntry(
        title=title,
        artist=artist,
        normalized_key=f"{artist}|{title}".lower(),
        genres=genres or [],
        scope="shared",
    )
    db.add(cat)
    await db.flush()
    db.add(
        SetTrack(
            set_id=set_obj.id, position=position, catalog_id=cat.id,
            raw_title=title, is_id=is_id,
        )
    )
    return cat


class TestListSets:
    async def test_empty_returns_zero(self, client):
        r = await client.get("/api/sets/")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 0
        assert data["items"] == []

    async def test_returns_sets(self, client, db):
        s = DJSet(source="trackid", title="Boiler Room London")
        db.add(s)
        await db.flush()
        await _attach_identified_track(db, s)
        await db.commit()
        r = await client.get("/api/sets/")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        assert data["items"][0]["title"] == "Boiler Room London"

    async def test_filter_by_title(self, client, db):
        s1 = DJSet(source="trackid", title="Boiler Room London")
        s2 = DJSet(source="trackid", title="Cercle Paris")
        db.add_all([s1, s2])
        await db.flush()
        await _attach_identified_track(db, s1)
        await _attach_identified_track(db, s2)
        await db.commit()
        r = await client.get("/api/sets/?q=boiler")
        data = r.json()
        assert data["total"] == 1
        assert data["items"][0]["title"] == "Boiler Room London"

    async def test_filter_escapes_like_wildcards(self, client, db):
        """A6-06: a literal % in the set-title filter matches literally — 'A%B'
        must not also match 'AXB' (a raw LIKE wildcard would)."""
        s1 = DJSet(source="trackid", title="A%B")
        s2 = DJSet(source="trackid", title="AXB")
        db.add_all([s1, s2])
        await db.flush()
        await _attach_identified_track(db, s1)
        await _attach_identified_track(db, s2)
        await db.commit()
        r = await client.get("/api/sets/", params={"q": "A%B"})
        assert r.status_code == 200
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"A%B"}

    async def test_includes_track_counts(self, client, db):
        s = DJSet(source="trackid", title="Test Set")
        db.add(s)
        await db.flush()
        # Track 1 is identified (catalog-linked) so the set clears the gate; the
        # count stays 2 because we don't add a 3rd track.
        cat = CatalogEntry(
            title="Track 1", artist="A1", normalized_key="a1|track 1", scope="shared"
        )
        db.add(cat)
        await db.flush()
        db.add(SetTrack(set_id=s.id, position=1, catalog_id=cat.id, raw_title="Track 1"))
        db.add(SetTrack(set_id=s.id, position=2, raw_title="ID", is_id=True))
        await db.commit()
        r = await client.get("/api/sets/")
        data = r.json()
        assert data["items"][0]["total_tracks"] == 2

    async def test_includes_artists(self, client, db):
        a = Artist(name="ANNA", normalized_name="anna")
        db.add(a)
        s = DJSet(source="trackid", title="ANNA at Boiler Room")
        db.add(s)
        await db.flush()
        db.add(SetArtist(set_id=s.id, artist_id=a.id, role="main", position=1))
        await _attach_identified_track(db, s)
        await db.commit()
        r = await client.get("/api/sets/")
        data = r.json()
        artist = data["items"][0]["artists"][0]
        assert artist["name"] == "ANNA"
        assert artist["id"] == a.id

    async def test_pagination(self, client, db):
        for i in range(5):
            s = DJSet(source="trackid", title=f"Set {i}")
            db.add(s)
            await db.flush()
            await _attach_identified_track(db, s)
        await db.commit()
        r = await client.get("/api/sets/?limit=2")
        data = r.json()
        assert len(data["items"]) == 2
        assert data["total"] == 5

    async def test_pagination_offset(self, client, db):
        for i in range(5):
            s = DJSet(source="trackid", title=f"Set {i}")
            db.add(s)
            await db.flush()
            await _attach_identified_track(db, s)
        await db.commit()
        r = await client.get("/api/sets/?offset=3&limit=10")
        data = r.json()
        assert len(data["items"]) == 2
        assert data["total"] == 5


class TestListSetsReliability:
    """C8 (L2): a set flagged `unreliable` is hidden from the list and its total,
    while the underlying tracks stay untouched. The flag ADDS to the roots-only
    filter — a reliable set is unaffected."""

    async def test_unreliable_set_absent_from_list_and_total(self, client, db):
        good = DJSet(source="trackid", title="Trusted Set")
        bad = DJSet(source="trackid", title="Flagged Set", unreliable=True)
        db.add_all([good, bad])
        await db.flush()
        # both carry an identified track, so only the flag separates them
        await _attach_identified_track(db, good)
        await _attach_identified_track(db, bad)
        await db.commit()

        r = await client.get("/api/sets/")
        assert r.status_code == 200
        data = r.json()
        assert [it["title"] for it in data["items"]] == ["Trusted Set"]
        assert data["total"] == 1

    async def test_two_reliable_sets_both_present(self, client, db):
        # Control: without the flag both identical sets appear (isolates the flag
        # as the sole cause of the exclusion above).
        s1 = DJSet(source="trackid", title="Set One")
        s2 = DJSet(source="trackid", title="Set Two")
        db.add_all([s1, s2])
        await db.flush()
        await _attach_identified_track(db, s1)
        await _attach_identified_track(db, s2)
        await db.commit()

        r = await client.get("/api/sets/")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"Set One", "Set Two"}
        assert data["total"] == 2


class TestListSetsEnriched:
    """Lot 0 enriched list: 0-identified exclusion, sort keys/direction,
    ids/exclude_ids filters, batch top_genres (catalog_visible), artists shape."""

    async def test_zero_identified_set_absent_from_list_and_total(self, client, db):
        visible = DJSet(source="trackid", title="Has Identified")
        db.add(visible)
        await db.flush()
        await _attach_identified_track(db, visible)
        # A set whose only tracks are ID placeholders / uncatalogued -> excluded
        empty = DJSet(source="trackid", title="All Unknown")
        db.add(empty)
        await db.flush()
        db.add(SetTrack(set_id=empty.id, position=1, raw_title="ID", is_id=True))
        db.add(SetTrack(set_id=empty.id, position=2, raw_title="Mystery"))
        await db.commit()

        r = await client.get("/api/sets/")
        data = r.json()
        assert [it["title"] for it in data["items"]] == ["Has Identified"]
        assert data["total"] == 1

    async def test_sort_by_date(self, client, db):
        old = DJSet(source="trackid", title="Old", played_date=date(2020, 1, 1))
        new = DJSet(source="trackid", title="New", played_date=date(2024, 1, 1))
        db.add_all([old, new])
        await db.flush()
        await _attach_identified_track(db, old)
        await _attach_identified_track(db, new)
        await db.commit()

        # default -date -> most recent first
        r = await client.get("/api/sets/")
        assert [it["title"] for it in r.json()["items"]] == ["New", "Old"]
        # date asc -> oldest first
        r = await client.get("/api/sets/?sort=date")
        assert [it["title"] for it in r.json()["items"]] == ["Old", "New"]

    async def test_sort_by_title(self, client, db):
        alpha = DJSet(source="trackid", title="Alpha")
        zeta = DJSet(source="trackid", title="Zeta")
        db.add_all([alpha, zeta])
        await db.flush()
        await _attach_identified_track(db, alpha)
        await _attach_identified_track(db, zeta)
        await db.commit()

        r = await client.get("/api/sets/?sort=title")
        assert [it["title"] for it in r.json()["items"]] == ["Alpha", "Zeta"]
        r = await client.get("/api/sets/?sort=-title")
        assert [it["title"] for it in r.json()["items"]] == ["Zeta", "Alpha"]

    async def test_sort_by_duration(self, client, db):
        short = DJSet(source="trackid", title="Short", duration_ms=100)
        long_ = DJSet(source="trackid", title="Long", duration_ms=200)
        db.add_all([short, long_])
        await db.flush()
        await _attach_identified_track(db, short)
        await _attach_identified_track(db, long_)
        await db.commit()

        r = await client.get("/api/sets/?sort=duration")
        assert [it["title"] for it in r.json()["items"]] == ["Short", "Long"]
        r = await client.get("/api/sets/?sort=-duration")
        assert [it["title"] for it in r.json()["items"]] == ["Long", "Short"]

    async def test_sort_by_tracks_count(self, client, db):
        # "tracks" sorts by the total track COUNT (not the identified ratio, which
        # is always ~100% since the import stores only identified tracks).
        full = DJSet(source="trackid", title="Full")  # 1 track
        half = DJSet(source="trackid", title="Half")  # 2 tracks
        db.add_all([full, half])
        await db.flush()
        await _attach_identified_track(db, full, position=1)
        await _attach_identified_track(db, half, position=1)
        db.add(SetTrack(set_id=half.id, position=2, raw_title="ID", is_id=True))
        await db.commit()

        # -tracks -> most tracks first (Half has 2 > Full's 1)
        r = await client.get("/api/sets/?sort=-tracks")
        assert [it["title"] for it in r.json()["items"]] == ["Half", "Full"]
        # tracks -> fewest tracks first
        r = await client.get("/api/sets/?sort=tracks")
        assert [it["title"] for it in r.json()["items"]] == ["Full", "Half"]

    async def test_unknown_sort_falls_back_to_date(self, client, db):
        old = DJSet(source="trackid", title="Old", played_date=date(2020, 1, 1))
        new = DJSet(source="trackid", title="New", played_date=date(2024, 1, 1))
        db.add_all([old, new])
        await db.flush()
        await _attach_identified_track(db, old)
        await _attach_identified_track(db, new)
        await db.commit()

        r = await client.get("/api/sets/?sort=bogus")
        assert [it["title"] for it in r.json()["items"]] == ["New", "Old"]

    async def test_ids_restricts_and_exclude_ids_removes(self, client, db):
        s1 = DJSet(source="trackid", title="One")
        s2 = DJSet(source="trackid", title="Two")
        s3 = DJSet(source="trackid", title="Three")
        db.add_all([s1, s2, s3])
        await db.flush()
        for s in (s1, s2, s3):
            await _attach_identified_track(db, s)
        await db.commit()

        r = await client.get(f"/api/sets/?ids={s1.id},{s3.id}")
        data = r.json()
        assert {it["id"] for it in data["items"]} == {s1.id, s3.id}
        assert data["total"] == 2

        r = await client.get(f"/api/sets/?exclude_ids={s2.id}")
        data = r.json()
        assert s2.id not in {it["id"] for it in data["items"]}
        assert data["total"] == 2

        # junk tokens are ignored; an all-junk CSV drops the filter entirely
        r = await client.get("/api/sets/?ids=abc,")
        assert r.json()["total"] == 3

    async def test_items_carry_top_genres(self, client, db):
        s = DJSet(source="trackid", title="Genre Set")
        db.add(s)
        await db.flush()
        await _attach_identified_track(db, s, position=1, genres=["techno"])
        await _attach_identified_track(db, s, position=2, genres=["techno"])
        await _attach_identified_track(db, s, position=3, genres=["house"])
        await db.commit()

        r = await client.get("/api/sets/")
        item = r.json()["items"][0]
        assert [g["name"] for g in item["top_genres"]] == ["techno", "house"]
        by_name = {g["name"]: g for g in item["top_genres"]}
        assert by_name["techno"]["pct"] == 67  # round(100 * 2 / 3)

    async def test_top_genres_respect_catalog_visible(self, auth_client, db, auth_user):
        other = User(email="o2@test.com", username="o2", google_id="g-o2", is_active=True)
        db.add(other)
        await db.flush()
        s = DJSet(source="trackid", title="Visibility Set")
        db.add(s)
        await db.flush()
        # shared techno track (visible) + foreign private house track (hidden)
        cat_shared = CatalogEntry(
            title="Shared", artist="Alpha", normalized_key="alpha|shared",
            genres=["techno"], scope="shared",
        )
        cat_private = CatalogEntry(
            title="Secret", artist="Beta", normalized_key="beta|secret",
            genres=["house"], scope="private", owner_id=other.id,
        )
        db.add_all([cat_shared, cat_private])
        await db.flush()
        db.add(SetTrack(set_id=s.id, position=1, catalog_id=cat_shared.id, raw_title="Shared"))
        db.add(SetTrack(set_id=s.id, position=2, catalog_id=cat_private.id, raw_title="Secret"))
        await db.commit()

        r = await auth_client.get("/api/sets/")
        item = r.json()["items"][0]
        # foreign private "house" is excluded from the aggregate
        assert {g["name"] for g in item["top_genres"]} == {"techno"}

    async def test_artists_shape_is_id_name(self, client, db):
        a = Artist(name="ANNA", normalized_name="anna")
        db.add(a)
        s = DJSet(source="trackid", title="ANNA set")
        db.add(s)
        await db.flush()
        db.add(SetArtist(set_id=s.id, artist_id=a.id, role="main", position=1))
        await _attach_identified_track(db, s)
        await db.commit()

        r = await client.get("/api/sets/")
        artists = r.json()["items"][0]["artists"]
        assert artists == [
            {"id": a.id, "name": "ANNA", "role": None, "has_artwork": False}
        ]


class TestListSetsSourceAware:
    """C14.b (L6): the `identified > 0` gate is TrackID-only. A non-trackid
    source (YouTube) may legitimately be a metadata-only set (0 tracks) and must
    stay visible, while a trackid set with no identified track stays excluded
    (non-regression of the TrackID behaviour)."""

    async def test_youtube_zero_track_set_visible_trackid_still_excluded(
        self, client, db
    ):
        # YouTube metadata-only set: no SetTrack rows at all → visible.
        yt = DJSet(source="youtube", title="YouTube Live Set")
        # TrackID set whose only track is an unidentified ID placeholder → hidden.
        tid = DJSet(source="trackid", title="Trackid No ID")
        db.add_all([yt, tid])
        await db.flush()
        db.add(SetTrack(set_id=tid.id, position=1, raw_title="ID", is_id=True))
        await db.commit()

        r = await client.get("/api/sets/")
        assert r.status_code == 200
        data = r.json()
        titles = {it["title"] for it in data["items"]}
        assert "YouTube Live Set" in titles
        assert "Trackid No ID" not in titles
        assert data["total"] == 1

    async def test_sort_by_tracks_handles_zero_track_youtube_set(self, client, db):
        # The "tracks" sort must not choke on a 0-track youtube set (count 0, not
        # NULL — nulls_last keeps it ordered next to a track-carrying trackid set).
        yt = DJSet(source="youtube", title="YT Zero")
        tid = DJSet(source="trackid", title="TID Two")
        db.add_all([yt, tid])
        await db.flush()
        await _attach_identified_track(db, tid, position=1)
        db.add(SetTrack(set_id=tid.id, position=2, raw_title="ID", is_id=True))
        await db.commit()

        # -tracks desc → TID (2 tracks) before YT (0); no crash on the empty set.
        r = await client.get("/api/sets/?sort=-tracks")
        assert r.status_code == 200
        assert [it["title"] for it in r.json()["items"]] == ["TID Two", "YT Zero"]
        # tracks asc → YT (0) first.
        r = await client.get("/api/sets/?sort=tracks")
        assert [it["title"] for it in r.json()["items"]] == ["YT Zero", "TID Two"]


class TestListSetsFilters:
    """Panel filters (D-play chantier): duration/year/genres/tracks bounds. Each
    filter narrows the same list query and is honoured by the total count."""

    async def test_filter_by_duration_bounds(self, client, db):
        short = DJSet(source="trackid", title="Short", duration_ms=1_800_000)  # 30min
        mid = DJSet(source="trackid", title="Mid", duration_ms=5_400_000)  # 90min
        long_ = DJSet(source="trackid", title="Long", duration_ms=10_800_000)  # 3h
        nodur = DJSet(source="trackid", title="NoDur", duration_ms=None)
        db.add_all([short, mid, long_, nodur])
        await db.flush()
        for s in (short, mid, long_, nodur):
            await _attach_identified_track(db, s)
        await db.commit()

        # >= 1h keeps Mid + Long; the null-duration set drops out under any bound.
        r = await client.get("/api/sets/?duration_min=3600000")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"Mid", "Long"}
        assert data["total"] == 2

        # 1h..2h window keeps Mid only.
        r = await client.get("/api/sets/?duration_min=3600000&duration_max=7200000")
        assert {it["title"] for it in r.json()["items"]} == {"Mid"}

    async def test_filter_by_year_bounds(self, client, db):
        old = DJSet(source="trackid", title="Old", played_date=date(2020, 6, 1))
        new = DJSet(source="trackid", title="New", played_date=date(2024, 6, 1))
        nodate = DJSet(source="trackid", title="NoDate", played_date=None)
        db.add_all([old, new, nodate])
        await db.flush()
        for s in (old, new, nodate):
            await _attach_identified_track(db, s)
        await db.commit()

        # year_min excludes the older set AND the null-date one.
        r = await client.get("/api/sets/?year_min=2023")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"New"}
        assert data["total"] == 1

        # A closed window around 2020 keeps only Old.
        r = await client.get("/api/sets/?year_min=2019&year_max=2021")
        assert {it["title"] for it in r.json()["items"]} == {"Old"}

    async def test_filter_by_genres(self, client, db):
        techno = DJSet(source="trackid", title="Techno Night")
        house = DJSet(source="trackid", title="House Party")
        db.add_all([techno, house])
        await db.flush()
        await _attach_identified_track(db, techno, genres=["techno"])
        await _attach_identified_track(db, house, genres=["house"])
        await db.commit()

        r = await client.get("/api/sets/?genres=techno")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"Techno Night"}
        assert data["total"] == 1

    async def test_genre_filter_requires_dominance(self, client, db):
        """The style must be DOMINANT (>= GENRE_MIN_SHARE_PCT of the identified
        tracks), not merely present — a single house track in a hip-hop set does
        NOT make it a house set."""
        # 1 house track out of 10 (10 % share) → below the 25 % threshold.
        incidental = DJSet(source="trackid", title="Mostly HipHop")
        db.add(incidental)
        await db.flush()
        await _attach_identified_track(db, incidental, position=1, genres=["House"])
        for pos in range(2, 11):
            await _attach_identified_track(db, incidental, position=pos, genres=["Hip-Hop"])
        # 3 house tracks out of 4 (75 %) → a genuine house set.
        housey = DJSet(source="trackid", title="House All Night")
        db.add(housey)
        await db.flush()
        for pos in (1, 2, 3):
            await _attach_identified_track(db, housey, position=pos, genres=["House"])
        await _attach_identified_track(db, housey, position=4, genres=["Techno"])
        await db.commit()

        r = await client.get("/api/sets/?genres=House")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"House All Night"}
        assert data["total"] == 1

    async def test_filter_by_genres_multiple_is_or(self, client, db):
        techno = DJSet(source="trackid", title="Techno Night")
        house = DJSet(source="trackid", title="House Party")
        trance = DJSet(source="trackid", title="Trance Journey")
        db.add_all([techno, house, trance])
        await db.flush()
        await _attach_identified_track(db, techno, genres=["techno"])
        await _attach_identified_track(db, house, genres=["house"])
        await _attach_identified_track(db, trance, genres=["trance"])
        await db.commit()

        # CSV of styles = OR: a set matching either techno or house is kept.
        r = await client.get("/api/sets/?genres=techno,house")
        assert {it["title"] for it in r.json()["items"]} == {"Techno Night", "House Party"}

        # blank tokens are dropped; an all-blank CSV drops the filter entirely.
        r = await client.get("/api/sets/?genres=,")
        assert r.json()["total"] == 3

    async def test_genre_filter_respects_catalog_visible(self, auth_client, db, auth_user):
        """A style carried ONLY by a foreign private track must not make the set
        match for another viewer (C3 perimeter, mirrors the top_genres rule)."""
        other = User(email="gf@test.com", username="gf", google_id="g-gf", is_active=True)
        db.add(other)
        await db.flush()
        s = DJSet(source="trackid", title="Hidden Genre Set")
        db.add(s)
        await db.flush()
        cat_shared = CatalogEntry(
            title="Shared", artist="Alpha", normalized_key="alpha|shared",
            genres=["techno"], scope="shared",
        )
        cat_private = CatalogEntry(
            title="Secret", artist="Beta", normalized_key="beta|secret",
            genres=["house"], scope="private", owner_id=other.id,
        )
        db.add_all([cat_shared, cat_private])
        await db.flush()
        db.add(SetTrack(set_id=s.id, position=1, catalog_id=cat_shared.id, raw_title="Shared"))
        db.add(SetTrack(set_id=s.id, position=2, catalog_id=cat_private.id, raw_title="Secret"))
        await db.commit()

        # techno is visible -> the set matches
        r = await auth_client.get("/api/sets/?genres=techno")
        assert {it["title"] for it in r.json()["items"]} == {"Hidden Genre Set"}
        # house is only on the foreign private track -> the set must NOT match
        r = await auth_client.get("/api/sets/?genres=house")
        assert r.json()["items"] == []
        assert r.json()["total"] == 0

    async def test_filter_by_tracks_count(self, client, db):
        one = DJSet(source="trackid", title="One Track")
        three = DJSet(source="trackid", title="Three Tracks")
        db.add_all([one, three])
        await db.flush()
        await _attach_identified_track(db, one, position=1)
        for pos in (1, 2, 3):
            await _attach_identified_track(db, three, position=pos)
        await db.commit()

        # tracks_min keeps only the 3-track set.
        r = await client.get("/api/sets/?tracks_min=2")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"Three Tracks"}
        assert data["total"] == 1

        # tracks_max keeps only the 1-track set.
        r = await client.get("/api/sets/?tracks_max=1")
        assert {it["title"] for it in r.json()["items"]} == {"One Track"}


class TestListSetsArtistFilter:
    """D8.c: /sets?artist_id= filters to sets crediting the DJ via SetArtist —
    the SAME relation Artist Detail's Sets section lists (contextual renvoi)."""

    async def test_filter_by_artist_id(self, client, db):
        a1 = Artist(name="ANNA", normalized_name="anna")
        a2 = Artist(name="Zeta", normalized_name="zeta")
        db.add_all([a1, a2])
        s_anna = DJSet(source="trackid", title="ANNA Live")
        s_zeta = DJSet(source="trackid", title="Zeta Live")
        db.add_all([s_anna, s_zeta])
        await db.flush()
        db.add(SetArtist(set_id=s_anna.id, artist_id=a1.id, role="main", position=1))
        db.add(SetArtist(set_id=s_zeta.id, artist_id=a2.id, role="main", position=1))
        await _attach_identified_track(db, s_anna)
        await _attach_identified_track(db, s_zeta)
        await db.commit()

        r = await client.get(f"/api/sets/?artist_id={a1.id}")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"ANNA Live"}
        assert data["total"] == 1

        # CSV of several ids = OR.
        r = await client.get(f"/api/sets/?artist_id={a1.id},{a2.id}")
        assert {it["title"] for it in r.json()["items"]} == {"ANNA Live", "Zeta Live"}

        # an all-junk CSV drops the filter entirely.
        r = await client.get("/api/sets/?artist_id=abc")
        assert r.json()["total"] == 2

    async def test_artist_filter_is_roots_only(self, client, db):
        """A child set credited to the artist stays out of the listing (roots-only
        is enforced by the main query, so the artist filter inherits it)."""
        a = Artist(name="ANNA", normalized_name="anna")
        db.add(a)
        parent = DJSet(source="trackid", title="Parent")
        db.add(parent)
        await db.flush()
        child = DJSet(source="trackid", title="Child", parent_set_id=parent.id)
        db.add(child)
        await db.flush()
        db.add(SetArtist(set_id=child.id, artist_id=a.id, role="main", position=1))
        await _attach_identified_track(db, parent)
        await _attach_identified_track(db, child)
        await db.commit()

        r = await client.get(f"/api/sets/?artist_id={a.id}")
        assert r.json()["items"] == []
        assert r.json()["total"] == 0


class TestListSetsChannelFilter:
    """C13.e: /sets?channel= filters to sets whose canonical channel matches, and
    the item carries channel_canonical + event_date."""

    async def test_filter_by_channel_canonical(self, client, db):
        br = DJSet(
            source="trackid",
            title="Boiler Room Berlin",
            channel="Boiler Room: Berlin",
            channel_canonical="Boiler Room",
        )
        nts = DJSet(
            source="trackid",
            title="NTS Session",
            channel="NTS Radio",
            channel_canonical="NTS Radio",
        )
        db.add_all([br, nts])
        await db.flush()
        await _attach_identified_track(db, br)
        await _attach_identified_track(db, nts)
        await db.commit()

        r = await client.get("/api/sets/?channel=Boiler Room")
        data = r.json()
        assert {it["title"] for it in data["items"]} == {"Boiler Room Berlin"}
        assert data["total"] == 1
        assert data["items"][0]["channel_canonical"] == "Boiler Room"

    async def test_blank_channel_drops_the_filter(self, client, db):
        s = DJSet(source="trackid", title="Any", channel_canonical="Cercle")
        db.add(s)
        await db.flush()
        await _attach_identified_track(db, s)
        await db.commit()

        r = await client.get("/api/sets/?channel=%20%20")
        assert r.json()["total"] == 1

    async def test_item_carries_event_date(self, client, db):
        s = DJSet(
            source="trackid",
            title="Dated Set",
            played_date=date(2020, 1, 1),
            event_date=date(2021, 12, 25),
        )
        db.add(s)
        await db.flush()
        await _attach_identified_track(db, s)
        await db.commit()

        r = await client.get("/api/sets/")
        assert r.json()["items"][0]["event_date"] == "2021-12-25"


class TestSetDetail:
    async def test_returns_set(self, client, db):
        s = DJSet(source="trackid", title="Test Set")
        db.add(s)
        await db.commit()
        await db.refresh(s)
        r = await client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        assert r.json()["title"] == "Test Set"

    async def test_404_when_not_found(self, client):
        r = await client.get("/api/sets/9999")
        assert r.status_code == 404

    async def test_includes_tracklist(self, client, db):
        s = DJSet(source="trackid", title="Test Set")
        db.add(s)
        await db.flush()
        db.add(SetTrack(set_id=s.id, position=1, raw_title="Cola", raw_artist="CamelPhat"))
        await db.commit()
        await db.refresh(s)
        r = await client.get(f"/api/sets/{s.id}")
        data = r.json()
        assert len(data["tracklist"]) == 1
        assert data["tracklist"][0]["raw_title"] == "Cola"

    async def test_tracklist_source_null_by_default(self, client, db):
        s = DJSet(source="trackid", title="Test Set")
        db.add(s)
        await db.commit()
        await db.refresh(s)
        r = await client.get(f"/api/sets/{s.id}")
        assert r.json()["tracklist_source"] is None

    async def test_tracklist_source_community(self, client, db):
        # C14.c: a YouTube set with a community tracklist exposes its source.
        s = DJSet(source="youtube", title="YT Set", tracklist_source="community")
        db.add(s)
        await db.commit()
        await db.refresh(s)
        r = await client.get(f"/api/sets/{s.id}")
        assert r.json()["tracklist_source"] == "community"


class TestSetDetailSourceUrls:
    async def _source_urls(self, client, set_id):
        r = await client.get(f"/api/sets/{set_id}")
        assert r.status_code == 200
        return r.json()["source_urls"]

    async def _make_parent(self, db, *, source_url=None):
        parent = DJSet(
            source="virtual", title="Parent", is_virtual=True, source_url=source_url
        )
        db.add(parent)
        await db.flush()
        return parent

    def _child(self, parent, source, source_url):
        return DJSet(
            source=source,
            title=f"Child {source}",
            parent_set_id=parent.id,
            source_url=source_url,
        )

    async def test_single_set_returns_its_own_link(self, client, db):
        s = DJSet(source="trackid", title="Solo", source_url="https://trackid.net/a")
        db.add(s)
        await db.commit()
        assert await self._source_urls(client, s.id) == ["https://trackid.net/a"]

    async def test_no_link_returns_empty_list(self, client, db):
        s = DJSet(source="trackid", title="Solo")
        db.add(s)
        await db.commit()
        assert await self._source_urls(client, s.id) == []

    async def test_blank_link_is_ignored(self, client, db):
        s = DJSet(source="trackid", title="Solo", source_url="   ")
        db.add(s)
        await db.commit()
        assert await self._source_urls(client, s.id) == []

    async def test_youtube_comes_first_even_with_a_higher_child_id(self, client, db):
        parent = await self._make_parent(db)
        db.add(self._child(parent, "trackid", "https://soundcloud.com/dj/set"))
        await db.flush()
        db.add(self._child(parent, "youtube", "https://www.youtube.com/watch?v=abc"))
        await db.commit()
        assert await self._source_urls(client, parent.id) == [
            "https://www.youtube.com/watch?v=abc",
            "https://soundcloud.com/dj/set",
        ]

    async def test_youtube_is_also_detected_from_the_url(self, client, db):
        parent = await self._make_parent(db)
        db.add(self._child(parent, "trackid", "https://soundcloud.com/dj/set"))
        await db.flush()
        db.add(self._child(parent, "trackid", "https://youtu.be/abc"))
        await db.commit()
        assert await self._source_urls(client, parent.id) == [
            "https://youtu.be/abc",
            "https://soundcloud.com/dj/set",
        ]

    async def test_other_links_keep_ascending_child_id_order(self, client, db):
        parent = await self._make_parent(db)
        db.add(self._child(parent, "trackid", "https://soundcloud.com/dj/set"))
        await db.flush()
        db.add(self._child(parent, "trackid", "https://www.mixcloud.com/dj/set"))
        await db.commit()
        assert await self._source_urls(client, parent.id) == [
            "https://soundcloud.com/dj/set",
            "https://www.mixcloud.com/dj/set",
        ]

    async def test_duplicate_links_collapse_after_stripping_spaces(self, client, db):
        # The parent's own link is copied from a child by sync_parent_metadata.
        url = "https://www.youtube.com/watch?v=abc"
        parent = await self._make_parent(db, source_url=url)
        db.add(self._child(parent, "youtube", url))
        db.add(self._child(parent, "trackid", f"  {url} "))
        await db.commit()
        assert await self._source_urls(client, parent.id) == [url]

    async def test_source_url_field_stays_the_sets_own(self, client, db):
        parent = await self._make_parent(db, source_url="https://soundcloud.com/own")
        db.add(self._child(parent, "youtube", "https://www.youtube.com/watch?v=abc"))
        await db.commit()
        r = await client.get(f"/api/sets/{parent.id}")
        assert r.json()["source_url"] == "https://soundcloud.com/own"

    async def test_only_direct_children_are_included(self, client, db):
        parent = await self._make_parent(db)
        child = self._child(parent, "trackid", "https://soundcloud.com/child")
        db.add(child)
        await db.flush()
        db.add(self._child(child, "trackid", "https://soundcloud.com/grandchild"))
        db.add(DJSet(source="trackid", title="Other", source_url="https://x.test/o"))
        await db.commit()
        assert await self._source_urls(client, parent.id) == [
            "https://soundcloud.com/child"
        ]


class TestSetDetailInLib:
    """in_lib in the tracklist must be scoped to the requesting user (M1)."""

    async def _make_set_with_track(self, db):
        cat = CatalogEntry(title="Cola", artist="CamelPhat", normalized_key="cola - camelphat")
        db.add(cat)
        await db.flush()
        s = DJSet(source="trackid", title="In-Lib Set")
        db.add(s)
        await db.flush()
        db.add(SetTrack(set_id=s.id, position=1, catalog_id=cat.id, raw_title="Cola"))
        return s, cat

    async def test_guest_in_lib_is_false_even_if_others_own_it(self, client, db, auth_user):
        """Guests own nothing: in_lib must be False even when a user has the track."""
        s, cat = await self._make_set_with_track(db)
        db.add(UserTrack(user_id=auth_user.id, catalog_id=cat.id, source="test"))
        await db.commit()

        r = await client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        assert r.json()["tracklist"][0]["in_lib"] is False

    async def test_in_lib_true_for_owner(self, auth_client, db, auth_user):
        s, cat = await self._make_set_with_track(db)
        db.add(UserTrack(user_id=auth_user.id, catalog_id=cat.id, source="test"))
        await db.commit()

        r = await auth_client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        assert r.json()["tracklist"][0]["in_lib"] is True

    async def test_in_lib_false_when_only_another_user_owns_it(self, auth_client, db, auth_user):
        """A track owned by a different user must not leak into auth_user's in_lib."""
        s, cat = await self._make_set_with_track(db)
        other = User(
            email="other@test.com", username="other", google_id="g-other", is_active=True
        )
        db.add(other)
        await db.flush()
        db.add(UserTrack(user_id=other.id, catalog_id=cat.id, source="test"))
        await db.commit()

        r = await auth_client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        assert r.json()["tracklist"][0]["in_lib"] is False


class TestSetDetailEnriched:
    """Lot 0 enriched detail: bpm/key/duration_ms on the tracklist + top_genres
    deduced from the identified, viewer-visible tracks."""

    async def _add_identified(
        self, db, s, position, *, title, artist,
        bpm=None, key=None, duration_ms=None, genres=None,
        scope="shared", owner_id=None, is_id=False,
    ):
        cat = CatalogEntry(
            title=title,
            artist=artist,
            normalized_key=f"{artist}|{title}".lower(),
            bpm=bpm,
            key=key,
            duration_ms=duration_ms,
            genres=genres or [],
            scope=scope,
            owner_id=owner_id,
        )
        db.add(cat)
        await db.flush()
        db.add(
            SetTrack(
                set_id=s.id, position=position, catalog_id=cat.id,
                raw_title=title, is_id=is_id,
            )
        )
        return cat

    async def test_tracklist_carries_bpm_key_duration(self, client, db):
        s = DJSet(source="trackid", title="Enriched Set")
        db.add(s)
        await db.flush()
        cat = await self._add_identified(
            db, s, 1, title="Cola", artist="CamelPhat",
            bpm=124.0, key="8A", duration_ms=210000,
        )
        cat.beatport_id = "9016814"
        await db.commit()
        await db.refresh(s)

        r = await client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        tr = r.json()["tracklist"][0]
        assert tr["bpm"] == 124.0
        assert tr["key"] == "8A"
        assert tr["duration_ms"] == 210000
        assert tr["beatport_id"] == "9016814"

    async def test_tracklist_fields_none_without_catalog(self, client, db):
        s = DJSet(source="trackid", title="Raw Set")
        db.add(s)
        await db.flush()
        db.add(SetTrack(set_id=s.id, position=1, raw_title="ID", is_id=True))
        await db.commit()
        await db.refresh(s)

        r = await client.get(f"/api/sets/{s.id}")
        tr = r.json()["tracklist"][0]
        assert tr["bpm"] is None
        assert tr["key"] is None
        assert tr["duration_ms"] is None
        assert tr["beatport_id"] is None

    async def test_top_genres_count_pct_and_order(self, client, db):
        s = DJSet(source="trackid", title="Genre Set")
        db.add(s)
        await db.flush()
        pos, n = 1, 0
        for genre, cnt in [("techno", 3), ("house", 2), ("trance", 1)]:
            for _ in range(cnt):
                await self._add_identified(
                    db, s, pos, title=f"t{n}", artist=f"a{n}", genres=[genre]
                )
                pos, n = pos + 1, n + 1
        # a genre-less identified track: excluded from the pct denominator (=6)
        await self._add_identified(db, s, pos, title=f"t{n}", artist=f"a{n}", genres=[])
        await db.commit()
        await db.refresh(s)

        r = await client.get(f"/api/sets/{s.id}")
        tg = r.json()["top_genres"]
        assert [g["name"] for g in tg] == ["techno", "house", "trance"]
        by_name = {g["name"]: g for g in tg}
        assert by_name["techno"]["pct"] == 50  # round(100 * 3 / 6)
        assert by_name["house"]["pct"] == 33  # round(100 * 2 / 6)
        assert by_name["trance"]["pct"] == 17  # round(100 * 1 / 6)

    async def test_top_genres_capped_at_five(self, client, db):
        s = DJSet(source="trackid", title="Many Genres")
        db.add(s)
        await db.flush()
        pos, n = 1, 0
        for genre, cnt in [("g6", 6), ("g5", 5), ("g4", 4), ("g3", 3), ("g2", 2), ("g1", 1)]:
            for _ in range(cnt):
                await self._add_identified(
                    db, s, pos, title=f"x{n}", artist=f"y{n}", genres=[genre]
                )
                pos, n = pos + 1, n + 1
        await db.commit()
        await db.refresh(s)

        r = await client.get(f"/api/sets/{s.id}")
        tg = r.json()["top_genres"]
        assert [g["name"] for g in tg] == ["g6", "g5", "g4", "g3", "g2"]
        assert len(tg) == 5

    async def test_top_genres_ignores_unidentified_tracks(self, client, db):
        s = DJSet(source="trackid", title="Mixed Set")
        db.add(s)
        await db.flush()
        await self._add_identified(db, s, 1, title="Real", artist="A", genres=["techno"])
        # catalog-linked but flagged is_id: must NOT contribute genres
        await self._add_identified(
            db, s, 2, title="Guess", artist="B", genres=["house"], is_id=True
        )
        await db.commit()
        await db.refresh(s)

        r = await client.get(f"/api/sets/{s.id}")
        assert {g["name"] for g in r.json()["top_genres"]} == {"techno"}

    async def test_top_genres_excludes_foreign_private_track(self, auth_client, db, auth_user):
        other = User(
            email="o@test.com", username="o", google_id="g-o", is_active=True
        )
        db.add(other)
        await db.flush()
        s = DJSet(source="trackid", title="Isolation Set")
        db.add(s)
        await db.flush()
        await self._add_identified(db, s, 1, title="Shared", artist="Alpha", genres=["techno"])
        await self._add_identified(
            db, s, 2, title="Secret", artist="Beta", genres=["house"],
            scope="private", owner_id=other.id,
        )
        await db.commit()
        await db.refresh(s)

        r = await auth_client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        data = r.json()
        # foreign private "house" is excluded from the aggregate…
        assert {g["name"] for g in data["top_genres"]} == {"techno"}
        # …while the tracklist itself stays unfiltered (accepted C3 residual)
        assert {t["catalog_title"] for t in data["tracklist"]} == {"Shared", "Secret"}

    async def test_top_genres_guest_access(self, client, db):
        s = DJSet(source="trackid", title="Guest Genre Set")
        db.add(s)
        await db.flush()
        await self._add_identified(db, s, 1, title="Cola", artist="CamelPhat", genres=["techno"])
        await db.commit()
        await db.refresh(s)

        r = await client.get(f"/api/sets/{s.id}")
        assert r.status_code == 200
        assert {g["name"] for g in r.json()["top_genres"]} == {"techno"}


class TestImportSet:
    async def test_invalid_input_returns_422(self, auth_client):
        r = await auth_client.post("/api/sets/import", json={})
        assert r.status_code == 422

    async def test_import_with_slug(self, auth_client, db, mocker):
        fake_detail = {
            "id": 12345,
            "title": "Test Set from TrackID",
            "slug": "test-set",
            "duration": "01:30:00.0000000",
            "tracks": [],
        }
        mock_client_instance = AsyncMock()
        mock_client_instance.get_set_detail = AsyncMock(return_value=fake_detail)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        mocker.patch("trackid.client.TrackIDClient", return_value=mock_ctx)

        # Pre-create the set in the DB so refresh works
        dj_set = DJSet(source="trackid", title="Test Set from TrackID", external_id="12345")
        db.add(dj_set)
        await db.commit()
        await db.refresh(dj_set)

        mock_import = AsyncMock(return_value=(dj_set, []))
        mocker.patch("trackid.importer.import_audiostream", mock_import)

        r = await auth_client.post("/api/sets/import", json={"slug": "test-set"})
        assert r.status_code == 200
        assert r.json()["title"] == "Test Set from TrackID"

    async def test_import_with_existing_follow_but_no_opinion(
        self, auth_client, db, auth_user, mocker
    ):
        """Follow already present but opinion missing: the auto-like must not
        insert a duplicate follow (sync_set_opinion checks existence first)."""
        fake_detail = {
            "id": 54321,
            "title": "Already Followed Set",
            "slug": "already-followed",
            "duration": "01:00:00.0000000",
            "tracks": [],
        }
        mock_client_instance = AsyncMock()
        mock_client_instance.get_set_detail = AsyncMock(return_value=fake_detail)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        mocker.patch("trackid.client.TrackIDClient", return_value=mock_ctx)

        dj_set = DJSet(source="trackid", title="Already Followed Set", external_id="54321")
        db.add(dj_set)
        await db.flush()
        db.add(
            UserSetFollow(
                user_id=auth_user.id,
                set_id=dj_set.id,
                followed_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()
        await db.refresh(dj_set)

        r = await auth_client.post("/api/sets/import", json={"slug": "already-followed"})
        assert r.status_code == 200

        follows = (
            await db.execute(
                select(UserSetFollow).where(
                    UserSetFollow.user_id == auth_user.id,
                    UserSetFollow.set_id == dj_set.id,
                )
            )
        ).scalars().all()
        assert len(follows) == 1

        opinion = (
            await db.execute(
                select(UserOpinion).where(
                    UserOpinion.user_id == auth_user.id,
                    UserOpinion.entity_type == "set",
                    UserOpinion.entity_key == str(dj_set.id),
                )
            )
        ).scalar_one_or_none()
        assert opinion is not None
        assert opinion.opinion == "liked"


class TestSetChildVisibility:
    """Un set enfant (parent_set_id non NULL) ne doit pas apparaître dans les listings."""

    async def test_list_sets_excludes_child(self, client, db):
        parent = DJSet(source="trackid", title="Parent Set")
        db.add(parent)
        await db.flush()
        await _attach_identified_track(db, parent)
        child = DJSet(source="trackid", title="Child Set", parent_set_id=parent.id)
        db.add(child)
        await db.commit()

        r = await client.get("/api/sets/")
        assert r.status_code == 200
        data = r.json()
        titles = [item["title"] for item in data["items"]]
        assert "Parent Set" in titles
        assert "Child Set" not in titles
        assert data["total"] == 1

    async def test_list_sets_with_q_excludes_child(self, client, db):
        parent = DJSet(source="trackid", title="Boiler Room Berlin")
        db.add(parent)
        await db.flush()
        await _attach_identified_track(db, parent)
        child = DJSet(source="trackid", title="Boiler Room Berlin Part 2", parent_set_id=parent.id)
        db.add(child)
        await db.commit()

        r = await client.get("/api/sets/?q=boiler")
        assert r.status_code == 200
        data = r.json()
        titles = [item["title"] for item in data["items"]]
        assert "Boiler Room Berlin" in titles
        assert "Boiler Room Berlin Part 2" not in titles
        assert data["total"] == 1


class TestSearchSets:
    async def test_search(self, client, mocker):
        mock_client_instance = AsyncMock()
        mock_client_instance.search_sets = AsyncMock(return_value=(
            [{"id": 1, "slug": "test", "title": "Test Set", "channel": None,
              "artworkUrl": None, "trackCount": 10, "duration": "01:00:00",
              "createdOn": "2024-01-01"}],
            1,
        ))

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        mocker.patch("trackid.client.TrackIDClient", return_value=mock_ctx)

        r = await client.get("/api/sets/search?q=test")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["title"] == "Test Set"
        assert data[0]["already_imported"] is False
