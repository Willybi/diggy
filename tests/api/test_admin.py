"""Tests for /api/admin endpoints."""
import pytest
from models import Artist, ArtistAlias, ArtistFlag, DJSet, SetArtist, WatchedEntity
from sqlalchemy import select


class TestAdminRequired:
    async def test_link_deezer_requires_admin(self, client):
        r = await client.post("/api/admin/artists/link-deezer")
        assert r.status_code == 401

    async def test_link_deezer_rejected_for_non_admin(self, auth_client):
        r = await auth_client.post("/api/admin/artists/link-deezer")
        assert r.status_code == 403


class TestRemovedEndpoints:
    """D13 L1: lot triggers with no admin UI left were removed (the Celery tasks
    themselves stay). POST /admin/enrich-beatport/{catalog_id} is KEPT."""

    @pytest.mark.parametrize(
        "path",
        [
            "/api/admin/artists/sync",
            "/api/admin/enrich-beatport",
            "/api/admin/reset-beatport",
            "/api/admin/genres/reclassify",
        ],
    )
    async def test_gone(self, admin_client, path):
        r = await admin_client.post(path)
        assert r.status_code in (404, 405)

    async def test_single_track_beatport_enrich_kept(self, admin_client):
        # Unknown id → the route exists and answers its own 404 (LookupError).
        r = await admin_client.post("/api/admin/enrich-beatport/999999")
        assert r.status_code == 404
        assert r.json()["detail"] == "Track not found"


class TestFetchArtworks:
    async def test_fires_task(self, admin_client):
        r = await admin_client.post("/api/admin/artists/fetch-artworks")
        assert r.status_code == 200
        assert r.json()["status"] == "queued"


class TestFetchPlaylistArtworks:
    async def test_persists_has_artwork_flag(self, admin_client, db, mocker):
        """The has_artwork flag set during the fetch must survive the request's
        session closing: get_db does not commit on exit, so the service's own
        commit is what persists it (A1-04). Assert the DB state, not the dict."""
        pl = WatchedEntity(
            external_id="pl-123", source="deezer", title="PL", has_artwork=False
        )
        db.add(pl)
        await db.commit()
        await db.refresh(pl)
        pl_id = pl.id

        # Deezer returns a cover URL and the MinIO upload succeeds.
        mocker.patch(
            "services.image_service.requests.get",
            return_value=type(
                "R", (), {"json": lambda self: {"picture_xl": "http://img/xl.jpg"}}
            )(),
        )
        mocker.patch(
            "services.image_service.ImageService.ensure_bucket", return_value=None
        )
        mocker.patch(
            "services.image_service.ImageService.upload_from_url", return_value=True
        )

        r = await admin_client.post("/api/admin/playlists/fetch-artworks")
        assert r.status_code == 200
        assert r.json()["fetched"] == 1

        # Fresh read: without the commit, the flag would be rolled back when the
        # request session closes and this would still read False.
        db.expire_all()
        refreshed = (
            await db.execute(select(WatchedEntity).where(WatchedEntity.id == pl_id))
        ).scalar_one()
        assert refreshed.has_artwork is True


class TestLinkArtistsDeezerTask:
    async def test_fires_task(self, admin_client):
        r = await admin_client.post("/api/admin/artists/link-deezer")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "queued"
        assert "task_id" in data

    async def test_requires_admin(self, client):
        r = await client.post("/api/admin/artists/link-deezer")
        assert r.status_code == 401


class TestLinkDeezer:
    async def test_link_artist(self, admin_client, db, mocker):
        a = Artist(name="Test Artist", normalized_name="test artist")
        db.add(a)
        await db.commit()
        await db.refresh(a)

        # link_to_deezer now fetches over httpx (async), not requests: stub the
        # AsyncClient async-context-manager instead of requests.get.
        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, *a, **k):
                return type(
                    "R", (), {"json": lambda self: {"name": "Official Name", "picture_xl": None}}
                )()

        mocker.patch("services.artist_service.httpx.AsyncClient", return_value=_FakeClient())
        mocker.patch("services.image_service.ImageService.upload_from_url", return_value=False)

        r = await admin_client.patch(f"/api/admin/artists/{a.id}/deezer", json={"deezer_id": "12345"})
        assert r.status_code == 200
        data = r.json()
        assert data["deezer_id"] == "12345"
        assert data["name"] == "Official Name"
        assert data["merged"] is False

    async def test_unlink_artist(self, admin_client, db):
        a = Artist(name="Test", normalized_name="test", deezer_id="123")
        db.add(a)
        await db.commit()
        await db.refresh(a)

        r = await admin_client.patch(f"/api/admin/artists/{a.id}/deezer", json={"deezer_id": ""})
        assert r.status_code == 200
        assert r.json()["deezer_id"] is None

    async def test_404_for_unknown_artist(self, admin_client):
        r = await admin_client.patch("/api/admin/artists/9999/deezer", json={"deezer_id": "123"})
        assert r.status_code == 404


class TestMarkNoDeezer:
    async def test_sets_not_found_sentinel(self, admin_client, db):
        a = Artist(name="Unknown", normalized_name="unknown")
        db.add(a)
        await db.commit()
        await db.refresh(a)

        r = await admin_client.patch(f"/api/admin/artists/{a.id}/no-deezer")
        assert r.status_code == 200
        assert r.json()["name"] == "Unknown"


class TestFlags:
    async def test_create_manual_flag(self, admin_client, db):
        r = await admin_client.post("/api/admin/artists/flags/manual", json={
            "raw_artist_string": "A / B",
            "tokens": ["A", "B"],
            "reason": "manual",
        })
        assert r.status_code == 200
        data = r.json()
        assert data["raw_artist_string"] == "A / B"
        assert data["status"] == "pending"

    async def test_list_pending_flags(self, admin_client, db):
        db.add(ArtistFlag(
            raw_artist_string="X / Y",
            reason="feat",
            tokens=["X", "Y"],
            deezer_ids={},
            status="pending",
        ))
        await db.commit()

        r = await admin_client.get("/api/admin/artists/flags?status=pending")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        assert len(data["items"]) == 1

    async def test_list_flags_paginated(self, admin_client, db):
        for i in range(5):
            db.add(ArtistFlag(
                raw_artist_string=f"A{i} / B{i}",
                reason="feat",
                tokens=[f"A{i}", f"B{i}"],
                deezer_ids={},
                status="pending",
            ))
        await db.commit()

        r = await admin_client.get(
            "/api/admin/artists/flags?status=pending&page=1&per_page=2"
        )
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 5
        assert len(data["items"]) == 2

        r2 = await admin_client.get(
            "/api/admin/artists/flags?status=pending&page=3&per_page=2"
        )
        assert r2.json()["total"] == 5
        assert len(r2.json()["items"]) == 1

    async def test_resolve_flag_skip(self, admin_client, db):
        flag = ArtistFlag(
            raw_artist_string="X / Y",
            reason="feat",
            tokens=["X", "Y"],
            deezer_ids={},
            status="pending",
        )
        db.add(flag)
        await db.commit()
        await db.refresh(flag)

        r = await admin_client.post(f"/api/admin/artists/flags/{flag.id}/resolve", json={"action": "skip"})
        assert r.status_code == 200
        assert r.json()["status"] == "skipped"

    async def test_resolve_flag_split(self, admin_client, db):
        # N2.a — a split must dispose of the combined row and fan its catalog
        # links out to the two tokens. Set up the combined artist + a catalog
        # link so we can assert both.
        from datetime import datetime, timezone

        from models import CatalogArtist, CatalogEntry
        from sqlalchemy import select
        from utils import normalize

        combined = Artist(
            name="X feat Y", normalized_name=normalize("X feat Y")
        )
        entry = CatalogEntry(
            title="Song",
            artist="X feat Y",
            normalized_key="song - x feat y",
            created_at=datetime.now(timezone.utc),
        )
        db.add_all([combined, entry])
        await db.flush()
        db.add(
            CatalogArtist(
                catalog_id=entry.id, artist_id=combined.id, role="primary", position=0
            )
        )
        flag = ArtistFlag(
            raw_artist_string="X feat Y",
            reason="feat",
            tokens=["X", "Y"],
            deezer_ids={},
            status="pending",
        )
        db.add(flag)
        await db.commit()
        await db.refresh(flag)
        combined_id = combined.id
        entry_id = entry.id

        r = await admin_client.post(f"/api/admin/artists/flags/{flag.id}/resolve", json={"action": "split"})
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "validated"
        assert len(data["resolved_artist_ids"]) == 2

        # The combined row no longer shows in the no-deezer admin list (endpoint
        # call first — it shares the in-memory connection, so the local `db`
        # reads below must come last to avoid holding a transaction on it).
        list_r = await admin_client.get("/api/artists/?no_deezer=true")
        names = [a["name"] for a in list_r.json()["items"]]
        assert "X feat Y" not in names

        # It is gone from the DB (see the endpoint's committed state) …
        db.expire_all()
        assert (
            await db.execute(select(Artist).where(Artist.id == combined_id))
        ).scalar_one_or_none() is None
        # … and both tokens now link the catalog row.
        linked = set(
            (
                await db.execute(
                    select(CatalogArtist.artist_id).where(
                        CatalogArtist.catalog_id == entry_id
                    )
                )
            ).scalars().all()
        )
        assert set(data["resolved_artist_ids"]).issubset(linked)


class TestSetArtists:
    async def test_add_set_artist(self, admin_client, db):
        a = Artist(name="ANNA", normalized_name="anna")
        s = DJSet(source="trackid", title="Test Set")
        db.add_all([a, s])
        await db.commit()
        await db.refresh(a)
        await db.refresh(s)

        r = await admin_client.post(f"/api/admin/sets/{s.id}/artists", json={
            "artist_id": a.id, "role": "dj",
        })
        assert r.status_code == 200
        assert r.json()["artist_id"] == a.id

    async def test_add_set_artist_duplicate_409(self, admin_client, db):
        a = Artist(name="ANNA", normalized_name="anna")
        s = DJSet(source="trackid", title="Test Set")
        db.add_all([a, s])
        await db.flush()
        db.add(SetArtist(set_id=s.id, artist_id=a.id, role="dj", position=0))
        await db.commit()
        await db.refresh(a)
        await db.refresh(s)

        r = await admin_client.post(f"/api/admin/sets/{s.id}/artists", json={
            "artist_id": a.id, "role": "dj",
        })
        assert r.status_code == 409

    async def test_remove_set_artist(self, admin_client, db):
        a = Artist(name="ANNA", normalized_name="anna")
        s = DJSet(source="trackid", title="Test Set")
        db.add_all([a, s])
        await db.flush()
        db.add(SetArtist(set_id=s.id, artist_id=a.id, role="dj", position=0))
        await db.commit()
        await db.refresh(a)
        await db.refresh(s)

        r = await admin_client.delete(f"/api/admin/sets/{s.id}/artists/{a.id}")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    async def test_remove_nonexistent_returns_404(self, admin_client, db):
        s = DJSet(source="trackid", title="Test Set")
        db.add(s)
        await db.commit()
        await db.refresh(s)

        r = await admin_client.delete(f"/api/admin/sets/{s.id}/artists/9999")
        assert r.status_code == 404


class TestLinkSetArtistsTask:
    async def test_fires_task(self, admin_client):
        r = await admin_client.post("/api/admin/sets/link-artists")
        assert r.status_code == 200
        assert r.json()["status"] == "queued"


class TestTaskStatus:
    """The generic Celery task poller, renamed from /artists/sync/status/{id}."""

    async def test_poll_pending_task(self, admin_client):
        # An unknown task_id resolves to PENDING → reported as "running".
        r = await admin_client.get("/api/admin/tasks/some-task-id")
        assert r.status_code == 200
        assert r.json()["status"] == "running"

    async def test_requires_admin(self, client):
        r = await client.get("/api/admin/tasks/some-task-id")
        assert r.status_code == 401


class TestAuditLog:
    async def _add_entry(self, db, admin_id, action, target_id, created_at):
        from models import AdminAuditLog

        db.add(
            AdminAuditLog(
                user_id=admin_id,
                action=action,
                target_type="artist",
                target_id=target_id,
                details={"note": action},
                created_at=created_at,
            )
        )

    async def test_lists_entries_newest_first(self, admin_client, admin_user, db):
        from datetime import datetime, timezone

        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        await self._add_entry(db, admin_user.id, "old", 1, base)
        await self._add_entry(db, admin_user.id, "new", 2, base.replace(day=3))
        await self._add_entry(db, admin_user.id, "mid", 3, base.replace(day=2))
        await db.commit()

        r = await admin_client.get("/api/admin/audit-log")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 3
        assert [i["action"] for i in data["items"]] == ["new", "mid", "old"]
        # Author email is resolved via the LEFT JOIN.
        assert data["items"][0]["user_email"] == "admin@test.com"
        assert data["items"][0]["details"] == {"note": "new"}

    async def test_pagination_bounds_items(self, admin_client, admin_user, db):
        from datetime import datetime, timezone

        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for i in range(5):
            await self._add_entry(
                db, admin_user.id, f"a{i}", i, base.replace(day=i + 1)
            )
        await db.commit()

        r = await admin_client.get("/api/admin/audit-log?page=1&per_page=2")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 5
        assert len(data["items"]) == 2
        # Newest two first.
        assert [i["action"] for i in data["items"]] == ["a4", "a3"]

        r2 = await admin_client.get("/api/admin/audit-log?page=2&per_page=2")
        assert [i["action"] for i in r2.json()["items"]] == ["a2", "a1"]

    async def test_user_email_none_when_author_absent(self, admin_client, db):
        from datetime import datetime, timezone

        # user_id NULL mirrors an author deleted under ON DELETE SET NULL.
        await self._add_entry(
            db, None, "orphan", 9, datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        await db.commit()

        r = await admin_client.get("/api/admin/audit-log")
        assert r.status_code == 200
        item = r.json()["items"][0]
        assert item["user_id"] is None
        assert item["user_email"] is None

    async def test_requires_admin(self, auth_client):
        r = await auth_client.get("/api/admin/audit-log")
        assert r.status_code == 403





class TestEnrichSingleBeatportAuthDown:
    """E3 — no usable Beatport token must surface as a French 503, not a 500."""

    async def test_auth_error_maps_to_503(self, admin_client, monkeypatch):
        from beatport.auth import BeatportAuthError
        from services import artist_service

        async def _raise(*args, **kwargs):
            raise BeatportAuthError("login refused")

        monkeypatch.setattr(artist_service, "enrich_single_beatport", _raise)

        r = await admin_client.post("/api/admin/enrich-beatport/1")
        assert r.status_code == 503
        assert r.json()["detail"] == (
            "Beatport indisponible : authentification impossible, "
            "voir Admin › Système › Santé"
        )

    async def test_lookup_error_still_404(self, admin_client, monkeypatch):
        from services import artist_service

        async def _raise(*args, **kwargs):
            raise LookupError("Track not found")

        monkeypatch.setattr(artist_service, "enrich_single_beatport", _raise)

        r = await admin_client.post("/api/admin/enrich-beatport/1")
        assert r.status_code == 404
