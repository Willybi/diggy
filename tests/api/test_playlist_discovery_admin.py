"""Tests for /api/admin/playlists endpoints (C15.0, L5 — discovery curation)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from celery_client import celery
from models import AdminAuditLog, PlaylistCandidate, WatchedEntity
from sqlalchemy import func, select


async def _cand(db, external_id, *, score=None, state="candidate", source="deezer"):
    row = PlaylistCandidate(
        source=source,
        external_id=external_id,
        title=f"Playlist {external_id}",
        owner="Deezer Editors",
        track_count=42,
        fans=1000,
        state=state,
        score=score,
        signals={"freshness": 0.5},
    )
    db.add(row)
    await db.flush()
    return row


async def _watched(db, external_id, *, origin="auto", watched=True, signals=None, title=None):
    row = WatchedEntity(
        external_id=external_id,
        source="deezer",
        title=title,
        origin=origin,
        watched=watched,
        signals=signals,
    )
    db.add(row)
    await db.flush()
    return row


async def _audit_actions(db):
    rows = (
        await db.execute(select(AdminAuditLog.action).order_by(AdminAuditLog.id))
    ).scalars().all()
    return list(rows)


@pytest.fixture
def send_task(mocker):
    fake = MagicMock()
    fake.return_value.id = "task-123"
    mocker.patch.object(celery, "send_task", fake)
    return fake


class TestPlaylistDiscoveryAuth:
    @pytest.mark.parametrize(
        "method,path",
        [
            ("get", "/api/admin/playlists/candidates"),
            ("get", "/api/admin/playlists/auto"),
            ("get", "/api/admin/playlists/manual"),
            ("get", "/api/admin/playlists/dismissed"),
            ("post", "/api/admin/playlists/discover"),
            ("post", "/api/admin/playlists/candidates/1/accept"),
            ("post", "/api/admin/playlists/candidates/1/dismiss"),
            ("post", "/api/admin/playlists/candidates/1/reinstate"),
            ("post", "/api/admin/playlists/1/retire"),
            ("post", "/api/admin/playlists/1/reinstate"),
        ],
    )
    async def test_rejected_for_non_admin(self, auth_client, method, path):
        r = await getattr(auth_client, method)(path)
        assert r.status_code == 403

    async def test_requires_auth(self, client):
        r = await client.get("/api/admin/playlists/candidates")
        assert r.status_code == 401


class TestCandidateList:
    async def test_sorted_by_score_nulls_last(self, admin_client, db):
        await _cand(db, "a", score=0.2)
        await _cand(db, "b", score=None)
        await _cand(db, "c", score=0.9)
        await _cand(db, "d", score=0.5, state="dismissed")
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/candidates")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 3
        assert [i["external_id"] for i in data["items"]] == ["c", "a", "b"]
        item = data["items"][0]
        assert item["state"] == "candidate"
        assert item["fans"] == 1000
        assert item["signals"] == {"freshness": 0.5}

    async def test_pagination(self, admin_client, db):
        for i in range(5):
            await _cand(db, f"p{i}", score=float(i))
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/candidates?limit=2&offset=2")
        data = r.json()
        assert data["total"] == 5
        assert [i["external_id"] for i in data["items"]] == ["p2", "p1"]

    async def test_state_filter(self, admin_client, db):
        await _cand(db, "keep", state="candidate")
        await _cand(db, "gone", state="dismissed")
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/candidates?state=dismissed")
        data = r.json()
        assert data["total"] == 1
        assert data["items"][0]["external_id"] == "gone"

    async def test_unknown_state_rejected(self, admin_client):
        r = await admin_client.get("/api/admin/playlists/candidates?state=bogus")
        assert r.status_code == 422


class TestAutoAndDismissedLists:
    async def test_auto_lists_only_watched_auto(self, admin_client, db):
        await _watched(db, "auto1", signals={"score": 0.7, "low_streak": 1})
        await _watched(db, "auto-retired", watched=False)
        await _watched(db, "manual1", origin="manual")
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/auto")
        data = r.json()
        assert data["total"] == 1
        item = data["items"][0]
        assert item["external_id"] == "auto1"
        assert item["origin"] == "auto"
        assert item["watched"] is True
        assert item["signals"] == {"score": 0.7, "low_streak": 1}

    async def test_auto_pagination(self, admin_client, db):
        for i in range(3):
            await _watched(db, f"a{i}")
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/auto?limit=2&offset=2")
        assert r.json()["total"] == 3
        assert len(r.json()["items"]) == 1

    async def test_manual_lists_only_watched_manual(self, admin_client, db):
        await _watched(db, "manual1", origin="manual", signals={"note": 1})
        await _watched(db, "manual-retired", origin="manual", watched=False)
        await _watched(db, "auto1", origin="auto")
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/manual")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        item = data["items"][0]
        assert item["external_id"] == "manual1"
        assert item["origin"] == "manual"
        assert item["watched"] is True
        assert item["signals"] == {"note": 1}

    async def test_manual_newest_first_and_pagination(self, admin_client, db):
        base = datetime(2026, 12, 1, tzinfo=timezone.utc)
        rows = []
        for i in range(4):
            row = await _watched(db, f"m{i}", origin="manual")
            row.created_at = base + timedelta(days=i)
            rows.append(row)
        # Same created_at as m3 → id desc tie-break puts the later row first.
        tie = await _watched(db, "m-tie", origin="manual")
        tie.created_at = rows[3].created_at
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/manual")
        assert [i["external_id"] for i in r.json()["items"]] == [
            "m-tie",
            "m3",
            "m2",
            "m1",
            "m0",
        ]

        r2 = await admin_client.get("/api/admin/playlists/manual?limit=2&offset=2")
        data = r2.json()
        assert data["total"] == 5
        assert [i["external_id"] for i in data["items"]] == ["m2", "m1"]

    async def test_dismissed_two_lists(self, admin_client, db):
        await _cand(db, "c-dismissed", state="dismissed")
        await _cand(db, "c-open", state="candidate")
        await _watched(
            db, "w-old", watched=False, signals={"retired_at": "2026-10-01T00:00:00+00:00"}
        )
        await _watched(
            db,
            "w-new",
            origin="manual",
            watched=False,
            signals={"retired_at": "2026-11-01T00:00:00+00:00"},
        )
        await _watched(db, "w-live")
        await db.commit()

        r = await admin_client.get("/api/admin/playlists/dismissed")
        assert r.status_code == 200
        data = r.json()
        assert [c["external_id"] for c in data["candidates"]] == ["c-dismissed"]
        assert [p["external_id"] for p in data["retired"]] == ["w-new", "w-old"]


class TestAccept:
    async def test_accept_creates_manual_playlist(self, admin_client, db, send_task):
        cand = await _cand(db, "new-pl", score=0.8)
        await db.commit()

        r = await admin_client.post(f"/api/admin/playlists/candidates/{cand.id}/accept")
        assert r.status_code == 200
        data = r.json()
        assert data["candidate"]["state"] == "accepted"
        assert data["candidate"]["decided_at"] is not None

        db.expire_all()
        entity = (
            await db.execute(
                select(WatchedEntity).where(WatchedEntity.external_id == "new-pl")
            )
        ).scalar_one()
        assert entity.id == data["playlist_id"]
        assert entity.origin == "manual"
        assert entity.watched is True
        assert entity.title == "Playlist new-pl"
        assert entity.owner == "Deezer Editors"
        assert entity.track_count == 42
        assert entity.current_task_id == "task-123"

        send_task.assert_called_once_with(
            "workers.tasks.crawl_single_playlist", args=[entity.id]
        )
        assert await _audit_actions(db) == ["playlist_candidate_accept"]

    async def test_accept_reactivates_retired_playlist(self, admin_client, db, send_task):
        existing = await _watched(
            db, "old-pl", watched=False, title="Known title", signals={"low_streak": 3}
        )
        cand = await _cand(db, "old-pl")
        existing_id, cand_id = existing.id, cand.id
        await db.commit()

        r = await admin_client.post(f"/api/admin/playlists/candidates/{cand_id}/accept")
        assert r.status_code == 200
        assert r.json()["playlist_id"] == existing_id

        db.expire_all()
        count = (
            await db.execute(select(func.count()).select_from(WatchedEntity))
        ).scalar_one()
        assert count == 1
        entity = await db.get(WatchedEntity, existing_id)
        assert entity.watched is True
        assert entity.origin == "manual"
        assert entity.title == "Known title"  # known metadata kept
        send_task.assert_called_once()

    async def test_accept_twice_is_400(self, admin_client, db, send_task):
        cand = await _cand(db, "twice", state="accepted")
        await db.commit()
        r = await admin_client.post(f"/api/admin/playlists/candidates/{cand.id}/accept")
        assert r.status_code == 400
        send_task.assert_not_called()

    async def test_accept_unknown_is_404(self, admin_client, send_task):
        r = await admin_client.post("/api/admin/playlists/candidates/999/accept")
        assert r.status_code == 404

    async def test_crawl_dispatch_failure_does_not_fail_accept(
        self, admin_client, db, mocker
    ):
        mocker.patch.object(celery, "send_task", side_effect=RuntimeError("broker down"))
        cand = await _cand(db, "brokerless")
        await db.commit()

        r = await admin_client.post(f"/api/admin/playlists/candidates/{cand.id}/accept")
        assert r.status_code == 200
        assert r.json()["candidate"]["state"] == "accepted"


class TestDismissReinstateCandidate:
    async def test_dismiss_then_reinstate(self, admin_client, db):
        cand = await _cand(db, "dr")
        await db.commit()

        r = await admin_client.post(f"/api/admin/playlists/candidates/{cand.id}/dismiss")
        assert r.status_code == 200
        assert r.json()["state"] == "dismissed"
        assert r.json()["decided_at"] is not None

        r = await admin_client.post(
            f"/api/admin/playlists/candidates/{cand.id}/reinstate"
        )
        assert r.status_code == 200
        assert r.json()["state"] == "candidate"

        assert await _audit_actions(db) == [
            "playlist_candidate_dismiss",
            "playlist_candidate_reinstate",
        ]

    async def test_reinstate_non_dismissed_is_400(self, admin_client, db):
        cand = await _cand(db, "open")
        await db.commit()
        r = await admin_client.post(
            f"/api/admin/playlists/candidates/{cand.id}/reinstate"
        )
        assert r.status_code == 400
        assert await _audit_actions(db) == []

    async def test_unknown_ids_are_404(self, admin_client):
        for action in ("dismiss", "reinstate"):
            r = await admin_client.post(
                f"/api/admin/playlists/candidates/999/{action}"
            )
            assert r.status_code == 404


class TestRetireReinstatePlaylist:
    async def test_retire_then_reinstate(self, admin_client, db):
        pl = await _watched(db, "rr", signals={"score": 0.4, "low_streak": 2})
        pl_id = pl.id
        await db.commit()

        r = await admin_client.post(f"/api/admin/playlists/{pl_id}/retire")
        assert r.status_code == 200
        data = r.json()
        assert data["watched"] is False
        assert data["origin"] == "auto"
        assert data["signals"]["retired_by"] == "admin"
        assert data["signals"]["retired_at"]
        assert data["signals"]["score"] == 0.4

        r = await admin_client.post(f"/api/admin/playlists/{pl_id}/reinstate")
        assert r.status_code == 200
        data = r.json()
        assert data["watched"] is True
        assert data["origin"] == "auto"
        assert data["signals"]["low_streak"] == 0

        db.expire_all()
        entity = await db.get(WatchedEntity, pl_id)
        assert entity.watched is True
        assert entity.signals["low_streak"] == 0
        assert await _audit_actions(db) == ["playlist_retire", "playlist_reinstate"]

    async def test_unknown_ids_are_404(self, admin_client):
        for action in ("retire", "reinstate"):
            r = await admin_client.post(f"/api/admin/playlists/999/{action}")
            assert r.status_code == 404


class TestDiscover:
    async def test_discover_sends_task(self, admin_client, db, send_task):
        r = await admin_client.post("/api/admin/playlists/discover")
        assert r.status_code == 200
        assert r.json() == {"status": "queued", "task_id": "task-123"}
        send_task.assert_called_once_with(
            "workers.tasks.discover_playlists", queue="enrich"
        )
        assert await _audit_actions(db) == ["playlist_discover"]
