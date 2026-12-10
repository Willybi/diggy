"""Tests for /api/admin/channels/proposals endpoints (C14.d, L7 — admin back)."""
from datetime import datetime, timedelta, timezone

from models import Artist, ArtistCohort, Channel, ChannelLinkProposal
from sqlalchemy import select

_T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


async def _artist(db, name):
    a = Artist(name=name, normalized_name=name.lower())
    db.add(a)
    await db.flush()
    return a


async def _cohort(db, artist, *, tier=1, excluded=False):
    db.add(
        ArtistCohort(
            artist_id=artist.id,
            tier=tier,
            computed_tier=tier,
            excluded=excluded,
            signals={},
        )
    )
    await db.flush()


async def _channel(
    db, external_id, *, name="Chan", artist_id=None, watched=True, excluded=False,
    signals=None, channel_type=None,
):
    c = Channel(
        platform="youtube",
        external_id=external_id,
        name=name,
        artist_id=artist_id,
        watched=watched,
        excluded=excluded,
        signals=signals,
        channel_type=channel_type,
        last_checked_at=_T0,
    )
    db.add(c)
    await db.flush()
    return c


async def _proposal(
    db, *, artist=None, org_name=None, external_id="UCnew", name="New chan",
    kind="link", current=None, decision="review", state="pending", reason="r1",
    created_at=None,
):
    if artist is not None:
        subject_kind, key = "artist", f"artist:{artist.id}"
    else:
        subject_kind, key = "organizer", f"org:{org_name.lower()}"
    p = ChannelLinkProposal(
        subject_kind=subject_kind,
        subject_key=key,
        artist_id=artist.id if artist is not None else None,
        org_name=org_name,
        proposal_kind=kind,
        platform="youtube",
        proposed_external_id=external_id,
        proposed_name=name,
        current_channel_id=current.id if current is not None else None,
        decision=decision,
        reason=reason,
        sources={"wikidata": True},
        state=state,
        created_at=created_at or _T0,
    )
    db.add(p)
    await db.flush()
    return p


async def _reload(db, model, row_id):
    return (
        await db.execute(
            select(model)
            .where(model.id == row_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _by_external_id(db, external_id):
    return (
        await db.execute(
            select(Channel)
            .where(Channel.external_id == external_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


class TestProposalAuth:
    async def test_list_requires_auth(self, client):
        r = await client.get("/api/admin/channels/proposals")
        assert r.status_code == 401

    async def test_list_rejected_for_non_admin(self, auth_client):
        r = await auth_client.get("/api/admin/channels/proposals")
        assert r.status_code == 403

    async def test_accept_rejected_for_non_admin(self, auth_client):
        r = await auth_client.post(
            "/api/admin/channels/proposals/1/accept", json={"watched": None}
        )
        assert r.status_code == 403

    async def test_reject_rejected_for_non_admin(self, auth_client):
        r = await auth_client.post("/api/admin/channels/proposals/1/reject")
        assert r.status_code == 403


class TestProposalList:
    async def test_empty(self, admin_client):
        r = await admin_client.get("/api/admin/channels/proposals")
        assert r.status_code == 200
        assert r.json() == {"total": 0, "items": []}

    async def test_fields_with_artist_tier_and_current_channel(self, admin_client, db):
        a = await _artist(db, "Ben Klock")
        await _cohort(db, a, tier=2)
        cur = await _channel(db, "UCvevo", name="BenKlockVEVO", artist_id=a.id)
        await _proposal(db, artist=a, kind="replace", current=cur)
        await db.commit()

        r = await admin_client.get("/api/admin/channels/proposals")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        item = data["items"][0]
        assert item["artist_name"] == "Ben Klock"
        assert item["tier"] == 2
        assert item["proposal_kind"] == "replace"
        assert item["proposed_external_id"] == "UCnew"
        assert item["sources"] == {"wikidata": True}
        assert item["current_channel"] == {
            "id": cur.id,
            "external_id": "UCvevo",
            "name": "BenKlockVEVO",
            "watched": True,
        }

    async def test_order_tier_then_newest_organizers_last(self, admin_client, db):
        t1 = await _artist(db, "T1")
        await _cohort(db, t1, tier=1)
        t2 = await _artist(db, "T2")
        await _cohort(db, t2, tier=2)
        t2b = await _artist(db, "T2b")
        await _cohort(db, t2b, tier=2)
        out = await _artist(db, "Outside")  # no cohort row
        await _proposal(db, org_name="Boiler Room", external_id="UCorg",
                        created_at=_T0 + timedelta(days=9))
        await _proposal(db, artist=out, external_id="UCout",
                        created_at=_T0 + timedelta(days=8))
        await _proposal(db, artist=t2, external_id="UCt2",
                        created_at=_T0 + timedelta(days=1))
        await _proposal(db, artist=t2b, external_id="UCt2b",
                        created_at=_T0 + timedelta(days=2))
        await _proposal(db, artist=t1, external_id="UCt1", created_at=_T0)
        await db.commit()

        r = await admin_client.get("/api/admin/channels/proposals")
        ids = [i["proposed_external_id"] for i in r.json()["items"]]
        assert ids == ["UCt1", "UCt2b", "UCt2", "UCout", "UCorg"]

    async def test_filters(self, admin_client, db):
        a = await _artist(db, "A")
        b = await _artist(db, "B")
        await _proposal(db, artist=a, external_id="UCrev", decision="review")
        await _proposal(db, artist=b, external_id="UCauto", decision="auto")
        await _proposal(db, artist=a, external_id="UCrej", state="rejected")
        await _proposal(db, org_name="Org", external_id="UCorg")
        await db.commit()

        r = await admin_client.get("/api/admin/channels/proposals?decision=auto")
        assert [i["proposed_external_id"] for i in r.json()["items"]] == ["UCauto"]

        r = await admin_client.get(
            "/api/admin/channels/proposals?subject_kind=organizer"
        )
        assert [i["proposed_external_id"] for i in r.json()["items"]] == ["UCorg"]

        r = await admin_client.get("/api/admin/channels/proposals?state=rejected")
        assert [i["proposed_external_id"] for i in r.json()["items"]] == ["UCrej"]

        r = await admin_client.get("/api/admin/channels/proposals")
        assert r.json()["total"] == 3

    async def test_invalid_filter_422(self, admin_client):
        r = await admin_client.get("/api/admin/channels/proposals?state=bogus")
        assert r.status_code == 422

    async def test_pagination(self, admin_client, db):
        for i in range(5):
            a = await _artist(db, f"P{i}")
            await _proposal(db, artist=a, external_id=f"UCp{i}",
                            created_at=_T0 + timedelta(days=i))
        await db.commit()

        r = await admin_client.get("/api/admin/channels/proposals?page=2&limit=2")
        data = r.json()
        assert data["total"] == 5
        assert [i["proposed_external_id"] for i in data["items"]] == ["UCp2", "UCp1"]


class TestAcceptArtistLink:
    async def test_creates_watched_channel_for_tier1(self, admin_client, db, mocker):
        a = await _artist(db, "Tier One")
        await _cohort(db, a, tier=1)
        p = await _proposal(db, artist=a, external_id="UCt1", name="Tier One TV")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 200
        body = r.json()
        assert body["proposal"]["state"] == "accepted"
        assert body["proposal"]["decided_at"] is not None
        ch = body["channel"]
        assert ch["external_id"] == "UCt1"
        assert ch["name"] == "Tier One TV"
        assert ch["artist_id"] == a.id
        assert ch["channel_type"] == "artist"
        assert ch["watched"] is True

        row = await _by_external_id(db, "UCt1")
        assert row.signals["method"] == "proposal"
        assert row.signals["reason"] == "r1"
        assert row.signals["auto_managed"] is True
        assert row.signals["watch_manual"] is False
        send.assert_called_once_with(
            "workers.tasks.backfill_youtube_channel", args=[row.id]
        )
        assert row.signals.get("backfill_dispatched_at")
        prop = await _reload(db, ChannelLinkProposal, p.id)
        assert prop.state == "accepted"

    async def test_tier2_default_unwatched_no_dispatch(self, admin_client, db, mocker):
        a = await _artist(db, "Tier Two")
        await _cohort(db, a, tier=2)
        p = await _proposal(db, artist=a, external_id="UCt2")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={}
        )
        assert r.status_code == 200
        assert r.json()["channel"]["watched"] is False
        send.assert_not_called()

    async def test_explicit_watched_overrides_rule(self, admin_client, db, mocker):
        a = await _artist(db, "Tier Two")
        await _cohort(db, a, tier=2)
        p = await _proposal(db, artist=a, external_id="UCforce")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": True}
        )
        assert r.status_code == 200
        assert r.json()["channel"]["watched"] is True
        row = await _by_external_id(db, "UCforce")
        assert row.signals["watch_manual"] is True
        assert row.signals["auto_managed"] is False
        send.assert_called_once()

    async def test_explicit_unwatched_on_tier1(self, admin_client, db, mocker):
        a = await _artist(db, "Tier One")
        await _cohort(db, a, tier=1)
        p = await _proposal(db, artist=a, external_id="UCoff")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": False}
        )
        assert r.status_code == 200
        assert r.json()["channel"]["watched"] is False
        send.assert_not_called()

    async def test_attaches_existing_channel_without_artist(
        self, admin_client, db, mocker
    ):
        a = await _artist(db, "Attach")
        await _cohort(db, a, tier=1)
        existing = await _channel(
            db, "UCex", name="Existing", watched=False,
            signals={"backfill_dispatched_at": "2026-11-01T00:00:00+00:00"},
        )
        p = await _proposal(db, artist=a, external_id="UCex")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 200
        ch = r.json()["channel"]
        assert ch["id"] == existing.id
        assert ch["artist_id"] == a.id
        assert ch["name"] == "Existing"  # curated name kept
        assert ch["watched"] is True
        # Already backfilled once → no second dispatch.
        send.assert_not_called()

    async def test_existing_excluded_is_400(self, admin_client, db):
        a = await _artist(db, "X")
        await _channel(db, "UCexcl", excluded=True, watched=False)
        p = await _proposal(db, artist=a, external_id="UCexcl")
        await db.commit()

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 400
        prop = await _reload(db, ChannelLinkProposal, p.id)
        assert prop.state == "pending"

    async def test_existing_owned_by_other_artist_is_400(self, admin_client, db):
        a = await _artist(db, "Mine")
        other = await _artist(db, "Other")
        await _channel(db, "UCother", artist_id=other.id)
        p = await _proposal(db, artist=a, external_id="UCother")
        await db.commit()

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 400

    async def test_dispatch_failure_does_not_fail_accept(
        self, admin_client, db, mocker
    ):
        a = await _artist(db, "Boom")
        await _cohort(db, a, tier=1)
        p = await _proposal(db, artist=a, external_id="UCboom")
        await db.commit()
        mocker.patch(
            "routers.admin.celery.send_task", side_effect=RuntimeError("broker down")
        )

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 200
        row = await _by_external_id(db, "UCboom")
        assert row is not None
        assert not (row.signals or {}).get("backfill_dispatched_at")


class TestAcceptReplace:
    async def test_simple_replace_swaps_current_row(self, admin_client, db, mocker):
        a = await _artist(db, "Swap")
        await _cohort(db, a, tier=1)
        cur = await _channel(
            db, "UCvevo", name="SwapVEVO", artist_id=a.id, channel_type="artist",
            signals={"backfill_dispatched_at": "2026-11-01T00:00:00+00:00",
                     "auto_managed": True},
        )
        p = await _proposal(db, artist=a, kind="replace", current=cur,
                            external_id="UCmain", name="Swap Official")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 200
        ch = r.json()["channel"]
        assert ch["id"] == cur.id
        assert ch["external_id"] == "UCmain"
        assert ch["name"] == "Swap Official"
        assert ch["last_checked_at"] is None
        row = await _reload(db, Channel, cur.id)
        assert row.signals["replaced_from"] == "UCvevo"
        # The new channel was never backfilled → dispatched + re-stamped.
        send.assert_called_once_with(
            "workers.tasks.backfill_youtube_channel", args=[cur.id]
        )
        assert row.signals.get("backfill_dispatched_at") != "2026-11-01T00:00:00+00:00"

    async def test_replace_when_new_id_already_exists(self, admin_client, db, mocker):
        a = await _artist(db, "Swap2")
        await _cohort(db, a, tier=1)
        cur = await _channel(db, "UCvevo2", name="VEVO", artist_id=a.id)
        main = await _channel(db, "UCmain2", name="Main", watched=False)
        p = await _proposal(db, artist=a, kind="replace", current=cur,
                            external_id="UCmain2")
        await db.commit()
        mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 200
        ch = r.json()["channel"]
        assert ch["id"] == main.id
        assert ch["artist_id"] == a.id
        assert ch["watched"] is True
        old = await _reload(db, Channel, cur.id)
        assert old.excluded is True
        assert old.watched is False
        assert old.external_id == "UCvevo2"
        new = await _reload(db, Channel, main.id)
        assert new.signals["replaced_from"] == "UCvevo2"

    async def test_replace_existing_other_artist_is_400(self, admin_client, db):
        a = await _artist(db, "Swap3")
        other = await _artist(db, "Owner")
        cur = await _channel(db, "UCvevo3", artist_id=a.id)
        await _channel(db, "UCtaken", artist_id=other.id)
        p = await _proposal(db, artist=a, kind="replace", current=cur,
                            external_id="UCtaken")
        await db.commit()

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 400
        old = await _reload(db, Channel, cur.id)
        assert old.excluded is False


class TestAcceptOrganizer:
    async def test_creates_watched_organizer(self, admin_client, db, mocker):
        p = await _proposal(db, org_name="Boiler Room", external_id="UCbr",
                            name=None)
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 200
        ch = r.json()["channel"]
        assert ch["channel_type"] == "organizer"
        assert ch["artist_id"] is None
        assert ch["name"] == "Boiler Room"
        assert ch["watched"] is True
        row = await _by_external_id(db, "UCbr")
        assert row.signals["auto_managed"] is False
        send.assert_called_once()

    async def test_organizer_explicit_unwatched(self, admin_client, db, mocker):
        p = await _proposal(db, org_name="Org", external_id="UCorg2")
        await db.commit()
        send = mocker.patch("routers.admin.celery.send_task")

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": False}
        )
        assert r.status_code == 200
        assert r.json()["channel"]["watched"] is False
        send.assert_not_called()

    async def test_organizer_on_artist_channel_is_400(self, admin_client, db):
        a = await _artist(db, "Owner")
        await _channel(db, "UCart", artist_id=a.id)
        p = await _proposal(db, org_name="Org", external_id="UCart")
        await db.commit()

        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 400


class TestAcceptRejectErrors:
    async def test_accept_unknown_404(self, admin_client):
        r = await admin_client.post(
            "/api/admin/channels/proposals/999999/accept", json={"watched": None}
        )
        assert r.status_code == 404

    async def test_reject_unknown_404(self, admin_client):
        r = await admin_client.post("/api/admin/channels/proposals/999999/reject")
        assert r.status_code == 404

    async def test_accept_decided_is_400(self, admin_client, db):
        a = await _artist(db, "Done")
        p = await _proposal(db, artist=a, state="rejected")
        await db.commit()
        r = await admin_client.post(
            f"/api/admin/channels/proposals/{p.id}/accept", json={"watched": None}
        )
        assert r.status_code == 400

    async def test_reject_decided_is_400(self, admin_client, db):
        a = await _artist(db, "Done")
        p = await _proposal(db, artist=a, state="accepted")
        await db.commit()
        r = await admin_client.post(f"/api/admin/channels/proposals/{p.id}/reject")
        assert r.status_code == 400


class TestReject:
    async def test_reject_sets_state_and_creates_no_channel(self, admin_client, db):
        a = await _artist(db, "Nope")
        p = await _proposal(db, artist=a, external_id="UCnope")
        await db.commit()

        r = await admin_client.post(f"/api/admin/channels/proposals/{p.id}/reject")
        assert r.status_code == 200
        assert r.json()["state"] == "rejected"
        assert r.json()["decided_at"] is not None
        prop = await _reload(db, ChannelLinkProposal, p.id)
        assert prop.state == "rejected"
        assert await _by_external_id(db, "UCnope") is None


class TestAudit:
    async def test_accept_and_reject_are_audited(self, admin_client, db, mocker):
        a = await _artist(db, "Aud")
        await _cohort(db, a, tier=2)
        p1 = await _proposal(db, artist=a, external_id="UCa1")
        p2 = await _proposal(db, artist=a, external_id="UCa2")
        await db.commit()
        mocker.patch("routers.admin.celery.send_task")

        await admin_client.post(
            f"/api/admin/channels/proposals/{p1.id}/accept", json={"watched": True}
        )
        await admin_client.post(f"/api/admin/channels/proposals/{p2.id}/reject")

        audit = (await admin_client.get("/api/admin/audit-log")).json()["items"]
        acc = [e for e in audit if e["action"] == "channel_proposal_accept"]
        rej = [e for e in audit if e["action"] == "channel_proposal_reject"]
        assert len(acc) == 1 and acc[0]["target_id"] == p1.id
        assert acc[0]["details"]["watched"] is True
        assert acc[0]["details"]["channel_id"] is not None
        assert len(rej) == 1 and rej[0]["target_id"] == p2.id


class TestBacklogCounter:
    async def test_proposals_pending_counted(self, admin_client, db):
        a = await _artist(db, "Back")
        await _proposal(db, artist=a, external_id="UCb1")
        await _proposal(db, artist=a, external_id="UCb2", decision="auto")
        await _proposal(db, artist=a, external_id="UCb3", state="accepted")
        await _proposal(db, artist=a, external_id="UCb4", state="rejected")
        await db.commit()

        r = await admin_client.get("/api/admin/backlog")
        assert r.status_code == 200
        assert r.json()["channels"] == {"proposals_pending": 2}
