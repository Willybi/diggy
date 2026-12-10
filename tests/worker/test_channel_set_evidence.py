"""Tests for C14.d L5 — set-derived channel evidence (workers.channel_set_evidence).

  * ``video_id_from_url`` (pure).
  * ``fill_set_channel_ids``: batching, missing video, quota stop, max_units,
    deadline, virtual parents skipped — against an in-memory aiosqlite engine
    with a fake ``videos.list`` client.
  * ``load_artist_set_channels``: video counting, virtual parent not counted
    twice, unreliable set excluded, twins collapse.
  * ``load_organizer_candidates``: threshold, known / proposed channels excluded,
    artist-named channel excluded, dominant_share.

Parallel-safe: each test builds its own engine; zero real network.
"""
import asyncio
import datetime
import os
import sys

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

import pytest  # noqa: E402
from workers import channel_set_evidence as cse  # noqa: E402
from workers.channel_set_evidence import video_id_from_url  # noqa: E402

UTC = datetime.timezone.utc
_UC_A = "UC" + "a" * 22
_UC_B = "UC" + "b" * 22
_UC_C = "UC" + "c" * 22


# ── Harness ───────────────────────────────────────────────────────────────────


def _with_db(seed_fn, body):
    """Build an aiosqlite engine, seed it (sync), run ``body(factory)``."""
    from database import Base
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    async def _go():
        engine = create_async_engine(
            "sqlite+aiosqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as db:
            await db.run_sync(seed_fn)
            await db.commit()
        try:
            return await body(factory)
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def _add_set(session, set_id, *, source="youtube", external_id=None,
             source_url=None, channel=None, channel_external_id=None,
             parent_set_id=None, is_virtual=False, unreliable=False,
             created_day=1):
    from models import DJSet

    if external_id is None:
        external_id = f"VID{set_id:08d}" if source == "youtube" else str(set_id)
    if source_url is None and source == "youtube":
        source_url = f"https://www.youtube.com/watch?v={external_id}"
    session.add(
        DJSet(
            id=set_id,
            source=source,
            external_id=external_id,
            source_url=source_url,
            title=f"Set {set_id}",
            channel=channel,
            channel_external_id=channel_external_id,
            parent_set_id=parent_set_id,
            is_virtual=is_virtual,
            unreliable=unreliable,
            created_at=datetime.datetime(2026, 1, created_day, tzinfo=UTC),
        )
    )
    session.flush()


def _add_artist(session, artist_id, name, *, cohort=True, excluded=False):
    from models import Artist, ArtistCohort

    session.add(Artist(id=artist_id, name=name, normalized_name=f"{name.lower()}#{artist_id}"))
    session.flush()
    if cohort:
        session.add(ArtistCohort(artist_id=artist_id, tier=1, excluded=excluded))
        session.flush()


def _link(session, set_id, artist_id, role="dj"):
    from models import SetArtist

    session.add(SetArtist(set_id=set_id, artist_id=artist_id, role=role))
    session.flush()


# ── video_id_from_url ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/watch?v=abc_DEF-123", "abc_DEF-123"),
        ("https://m.youtube.com/watch?feature=x&v=abc123", "abc123"),
        ("youtube.com/watch?v=abc123", "abc123"),
        ("https://youtu.be/abc123?t=42", "abc123"),
        ("https://www.youtube.com/live/abc123", "abc123"),
        ("https://www.youtube.com/embed/abc123", "abc123"),
        ("https://www.youtube.com/channel/UCxyz", None),
        ("https://www.youtube.com/watch", None),
        ("https://example.com/watch?v=abc123", None),
        ("https://trackid.net/audiostream/foo", None),
        ("https://youtu.be/", None),
        ("https://www.youtube.com/watch?v=bad%20id", None),
        (None, None),
        ("", None),
    ],
)
def test_video_id_from_url(url, expected):
    assert video_id_from_url(url) == expected


# ── fill_set_channel_ids ──────────────────────────────────────────────────────


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = ""

    def json(self):
        return self._payload


class _VideosClient:
    """Fake ``videos.list``: ``channels`` maps video id → channel id; a video
    absent from the map is absent from the response (deleted / private)."""

    def __init__(self, channels, *, fail_on_call=None, status=403,
                 reason="quotaExceeded"):
        self.channels = channels
        self.calls = []
        self.fail_on_call = fail_on_call
        self.status = status
        self.reason = reason

    async def get(self, url, params=None):
        self.calls.append(params["id"].split(","))
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            return _Resp(
                self.status,
                {"error": {"errors": [{"reason": self.reason}]}},
            )
        items = [
            {"id": vid, "snippet": {"channelId": self.channels[vid]}}
            for vid in params["id"].split(",")
            if vid in self.channels
        ]
        return _Resp(200, {"items": items})


def _read_channel_ids(factory):
    async def _read():
        from models import DJSet
        from sqlalchemy import select

        async with factory() as db:
            rows = await db.execute(select(DJSet.id, DJSet.channel_external_id))
            return dict(rows.all())

    return _read()


def _fill(seed, client, *, api_key="KEY", max_units=100, deadline=float("inf")):
    async def body(factory):
        stats = await cse.fill_set_channel_ids(
            factory, client, api_key, max_units=max_units, deadline=deadline
        )
        return stats, await _read_channel_ids(factory)

    return _with_db(seed, body)


def test_fill_writes_channel_ids_and_twins():
    def seed(s):
        _add_set(s, 1, external_id="vid1")
        # TrackID twin of the same video (youtu.be form) → filled too.
        _add_set(s, 2, source="trackid", source_url="https://youtu.be/vid1")
        _add_set(s, 3, external_id="vid3")
        _add_set(s, 4, source="trackid", source_url="https://trackid.net/x")
        # Already filled → untouched.
        _add_set(s, 5, external_id="vid5", channel_external_id=_UC_C)

    client = _VideosClient({"vid1": _UC_A, "vid3": _UC_B, "vid5": _UC_A})
    stats, ids = _fill(seed, client)
    assert stats["units"] == 1
    assert stats["filled"] == 3
    assert stats["missing"] == 0
    assert stats["quota_stopped"] is False
    assert ids == {1: _UC_A, 2: _UC_A, 3: _UC_B, 4: None, 5: _UC_C}
    assert sorted(client.calls[0]) == ["vid1", "vid3"]


def test_fill_skips_virtual_parent():
    def seed(s):
        _add_set(s, 1, source="virtual", is_virtual=True,
                 source_url="https://www.youtube.com/watch?v=vid2")
        _add_set(s, 2, external_id="vid2", parent_set_id=1)

    stats, ids = _fill(seed, _VideosClient({"vid2": _UC_A}))
    assert ids == {1: None, 2: _UC_A}
    assert stats["filled"] == 1


def test_fill_missing_video_stays_null():
    def seed(s):
        _add_set(s, 1, external_id="vid1")
        _add_set(s, 2, external_id="gone")

    stats, ids = _fill(seed, _VideosClient({"vid1": _UC_A}))
    assert stats["missing"] == 1
    assert stats["filled"] == 1
    assert ids == {1: _UC_A, 2: None}


def test_fill_batches_of_50_newest_first_and_max_units():
    def seed(s):
        for i in range(1, 121):
            # Higher id = more recent created_at.
            _add_set(s, i, external_id=f"v{i:04d}", created_day=1 + i % 28)

    channels = {f"v{i:04d}": _UC_A for i in range(1, 121)}
    client = _VideosClient(channels)
    stats, ids = _fill(seed, client, max_units=2)
    assert stats["units"] == 2
    assert len(client.calls) == 2
    assert all(len(c) == 50 for c in client.calls)
    assert stats["filled"] == 100
    assert sum(1 for v in ids.values() if v is None) == 20


def test_fill_quota_stop():
    def seed(s):
        for i in range(1, 101):
            _add_set(s, i, external_id=f"v{i:04d}")

    client = _VideosClient(
        {f"v{i:04d}": _UC_A for i in range(1, 101)}, fail_on_call=2
    )
    stats, ids = _fill(seed, client)
    assert stats["quota_stopped"] is True
    assert stats["units"] == 2
    assert stats["filled"] == 50
    assert sum(1 for v in ids.values() if v is None) == 50


def test_fill_http_error_skips_batch_only():
    def seed(s):
        for i in range(1, 101):
            _add_set(s, i, external_id=f"v{i:04d}")

    client = _VideosClient(
        {f"v{i:04d}": _UC_A for i in range(1, 101)},
        fail_on_call=1,
        status=500,
        reason="backendError",
    )
    stats, ids = _fill(seed, client)
    assert stats["quota_stopped"] is False
    assert stats["errors"] == 50
    assert stats["filled"] == 50


def test_fill_deadline_and_no_key():
    def seed(s):
        _add_set(s, 1, external_id="vid1")

    client = _VideosClient({"vid1": _UC_A})
    stats, ids = _fill(seed, client, deadline=0.0)
    assert stats["deadline_hit"] is True
    assert stats["units"] == 0 and client.calls == []

    stats, ids = _fill(seed, client, api_key="")
    assert stats["units"] == 0 and ids == {1: None}


# ── load_artist_set_channels ──────────────────────────────────────────────────


def _load_artists(seed, artist_ids):
    async def body(factory):
        async with factory() as db:
            return await cse.load_artist_set_channels(db, artist_ids)

    return _with_db(seed, body)


def test_artist_channels_count_videos():
    def seed(s):
        _add_artist(s, 10, "Amelie Lens")
        _add_artist(s, 11, "Other DJ")
        # Two videos on channel A, one on B.
        _add_set(s, 1, channel="Amelie Lens", channel_external_id=_UC_A)
        _add_set(s, 2, channel="Amelie Lens", channel_external_id=_UC_A)
        _add_set(s, 3, channel="Boiler Room", channel_external_id=_UC_B)
        # No channel id → ignored.
        _add_set(s, 4, channel="X")
        # Non-DJ role → ignored.
        _add_set(s, 5, channel="Y", channel_external_id=_UC_C)
        for sid in (1, 2, 3, 4):
            _link(s, sid, 10)
        _link(s, 5, 10, role="guest")
        _link(s, 3, 11)

    out = _load_artists(seed, [10, 11, 12])
    assert out[10] == [
        {"external_id": _UC_A, "channel_name": "Amelie Lens", "n_videos": 2},
        {"external_id": _UC_B, "channel_name": "Boiler Room", "n_videos": 1},
    ]
    assert out[11] == [
        {"external_id": _UC_B, "channel_name": "Boiler Room", "n_videos": 1}
    ]
    assert 12 not in out


def test_artist_channels_virtual_parent_not_double_counted():
    def seed(s):
        _add_artist(s, 10, "DJ")
        # Virtual parent copies the YouTube source_url + DJ link of its children.
        _add_set(s, 1, source="virtual", is_virtual=True,
                 source_url="https://www.youtube.com/watch?v=vidX",
                 channel="Chan", channel_external_id=_UC_A)
        # YouTube child and TrackID twin of the same video.
        _add_set(s, 2, external_id="vidX", channel="Chan",
                 channel_external_id=_UC_A, parent_set_id=1)
        _add_set(s, 3, source="trackid", source_url="https://youtu.be/vidX",
                 channel="Chan", channel_external_id=_UC_A, parent_set_id=1)
        _link(s, 1, 10)
        _link(s, 3, 10)

    out = _load_artists(seed, [10])
    assert out[10] == [{"external_id": _UC_A, "channel_name": "Chan", "n_videos": 1}]


def test_artist_channels_link_on_parent_only_credits_child_video():
    def seed(s):
        _add_artist(s, 10, "DJ")
        _add_set(s, 1, source="virtual", is_virtual=True)
        _add_set(s, 2, external_id="vidY", channel="Chan",
                 channel_external_id=_UC_A, parent_set_id=1)
        _link(s, 1, 10)

    out = _load_artists(seed, [10])
    assert out[10] == [{"external_id": _UC_A, "channel_name": "Chan", "n_videos": 1}]


def test_artist_channels_unreliable_excluded():
    def seed(s):
        _add_artist(s, 10, "DJ")
        _add_set(s, 1, channel="Chan", channel_external_id=_UC_A, unreliable=True)
        _link(s, 1, 10)

    assert _load_artists(seed, [10]) == {}


def test_artist_channels_empty_input():
    assert _load_artists(lambda s: None, []) == {}


# ── load_organizer_candidates ─────────────────────────────────────────────────


def _load_orgs(seed, min_artists):
    async def body(factory):
        async with factory() as db:
            return await cse.load_organizer_candidates(db, min_artists=min_artists)

    return _with_db(seed, body)


def _seed_org(s, ext, name_by_set, artist_ids, *, start_id):
    """One video per entry of ``name_by_set``, each DJ'd by every artist id."""
    sid = start_id
    for name in name_by_set:
        _add_set(s, sid, channel=name, channel_external_id=ext)
        for aid in artist_ids:
            _link(s, sid, aid)
        sid += 1
    return sid


def test_organizer_threshold_and_dominant_share():
    def seed(s):
        for aid in range(1, 5):
            _add_artist(s, aid, f"Artist {aid}")
        _add_artist(s, 9, "Excluded One", excluded=True)
        _add_artist(s, 8, "Not In Cohort", cohort=False)
        # Channel A: 4 cohort artists over 4 videos, 3 named "Boiler Room".
        nxt = 100
        for i, aid in enumerate(range(1, 5)):
            name = "Boiler Room" if i < 3 else "Boiler Room Berlin"
            _add_set(s, nxt, channel=name, channel_external_id=_UC_A)
            _link(s, nxt, aid)
            nxt += 1
        # Channel B: only 1 cohort artist (+ excluded / non-cohort ones).
        _add_set(s, 200, channel="Small Club", channel_external_id=_UC_B)
        for aid in (1, 9, 8):
            _link(s, 200, aid)

    out = _load_orgs(seed, min_artists=3)
    assert out == [
        {
            "external_id": _UC_A,
            "name": "Boiler Room",
            "n_artists": 4,
            "n_videos": 4,
            "dominant_share": 0.75,
        }
    ]
    assert _load_orgs(seed, min_artists=5) == []
    # Channel B: excluded / non-cohort artists never count.
    out = _load_orgs(seed, min_artists=1)
    assert {c["external_id"]: c["n_artists"] for c in out} == {_UC_A: 4, _UC_B: 1}


def test_organizer_excludes_known_and_proposed_channels():
    def seed(s):
        from models import Channel, ChannelLinkProposal

        for aid in range(1, 3):
            _add_artist(s, aid, f"Artist {aid}")
        nxt = _seed_org(s, _UC_A, ["Org A"], [1, 2], start_id=100)
        nxt = _seed_org(s, _UC_B, ["Org B"], [1, 2], start_id=nxt)
        _seed_org(s, _UC_C, ["Org C"], [1, 2], start_id=nxt)
        # A known channel, excluded (curation flag) — still excluded from candidates.
        s.add(Channel(platform="youtube", external_id=_UC_A, name="Org A",
                      excluded=True))
        s.add(ChannelLinkProposal(
            subject_kind="organizer", subject_key="org:org b", org_name="Org B",
            proposed_external_id=_UC_B, decision="review", state="rejected",
        ))
        s.flush()

    out = _load_orgs(seed, min_artists=2)
    assert [c["external_id"] for c in out] == [_UC_C]


def test_organizer_excludes_artist_named_channel():
    def seed(s):
        _add_artist(s, 1, "Wayne Stevens")
        _add_artist(s, 2, "Guest One")
        _add_artist(s, 3, "Guest Two")
        _seed_org(s, _UC_A, ["WAYNE STEVENS", "Wayne Stevens"], [1, 2, 3],
                  start_id=100)
        _seed_org(s, _UC_B, ["Real Org"], [1, 2, 3], start_id=200)

    out = _load_orgs(seed, min_artists=3)
    assert [c["external_id"] for c in out] == [_UC_B]


def test_organizer_parent_links_and_twins():
    def seed(s):
        for aid in range(1, 4):
            _add_artist(s, aid, f"Artist {aid}")
        # Virtual parent holds the DJ links; a YouTube child + TrackID twin of
        # one video carry the channel id.
        _add_set(s, 1, source="virtual", is_virtual=True,
                 source_url="https://www.youtube.com/watch?v=vidZ",
                 channel="Org", channel_external_id=_UC_A)
        _add_set(s, 2, external_id="vidZ", channel="Org",
                 channel_external_id=_UC_A, parent_set_id=1)
        _add_set(s, 3, source="trackid", source_url="https://youtu.be/vidZ",
                 channel="Org", channel_external_id=_UC_A, parent_set_id=1)
        for aid in (1, 2, 3):
            _link(s, 1, aid)

    out = _load_orgs(seed, min_artists=3)
    assert out == [
        {
            "external_id": _UC_A,
            "name": "Org",
            "n_artists": 3,
            "n_videos": 1,
            "dominant_share": 1.0,
        }
    ]
