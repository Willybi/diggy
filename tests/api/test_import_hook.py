"""Tests for L5: import hook — title normalization + matching triggered on import."""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

from models import DJSet, SetFlag, SetFlagStatus, SetTrack
from services.set_dedup_service import (
    apply_match_results,
    backfill_normalized_titles,
    match_set,
)
from sqlalchemy import select

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_set(
    db,
    title="Test Set",
    source="trackid",
    played_date=None,
    normalized_title=None,
    is_virtual=False,
    external_id=None,
):
    s = DJSet(
        title=title,
        source=source,
        played_date=played_date,
        normalized_title=normalized_title,
        is_virtual=is_virtual,
        external_id=external_id,
    )
    db.add(s)
    await db.flush()
    return s


async def _add_tracks(db, set_id, mtids):
    """Add identified tracks with sequential mtids. mtids = list of int."""
    for pos, mtid in enumerate(mtids, start=1):
        db.add(
            SetTrack(
                set_id=set_id,
                position=pos,
                timecode_ms=pos * 60_000,
                raw_title=f"Track {mtid}",
                raw_artist="DJ X",
                is_id=False,
                trackid_music_track_id=mtid,
            )
        )
    await db.flush()


# ---------------------------------------------------------------------------
# TestImportHookNormalizesTitle
# ---------------------------------------------------------------------------


class TestImportHookNormalizesTitle:
    async def test_backfill_fills_null_normalized_title(self, db):
        """A DJSet without normalized_title gets it filled by backfill_normalized_titles."""
        s = await _make_set(db, title="Boiler Room London [Full Set HD]")
        assert s.normalized_title is None

        s_id = s.id  # capture before expire_all
        count = await backfill_normalized_titles(db)

        assert count >= 1
        db.expire_all()
        refreshed = (
            await db.execute(select(DJSet).where(DJSet.id == s_id))
        ).scalar_one()
        assert refreshed.normalized_title is not None
        assert refreshed.normalized_title != ""
        # decorative tag stripped
        assert "[full set hd]" not in refreshed.normalized_title

    async def test_backfill_skips_already_normalized(self, db):
        """DJSet with an existing normalized_title is not overwritten."""
        s = await _make_set(
            db,
            title="Raw Title",
            normalized_title="already normalized",
        )

        s_id = s.id  # capture before expire_all
        count = await backfill_normalized_titles(db)

        assert count == 0
        db.expire_all()
        refreshed = (
            await db.execute(select(DJSet).where(DJSet.id == s_id))
        ).scalar_one()
        assert refreshed.normalized_title == "already normalized"

    async def test_backfill_skips_virtual_sets(self, db):
        """Virtual sets (is_virtual=True) are excluded from backfill."""
        virtual = await _make_set(db, title="Virtual Parent", is_virtual=True)
        virtual_id = virtual.id  # capture before expire_all

        count = await backfill_normalized_titles(db)

        assert count == 0
        db.expire_all()
        refreshed = (
            await db.execute(select(DJSet).where(DJSet.id == virtual_id))
        ).scalar_one()
        assert refreshed.normalized_title is None


# ---------------------------------------------------------------------------
# TestImportHookTriggersMatching
# ---------------------------------------------------------------------------


class TestImportHookTriggersMatching:
    async def test_high_overlap_auto_attach(self, db):
        """Two sets sharing >=80% mtids + same date → AUTO_ATTACH → shared parent_set_id."""
        today = date(2024, 6, 15)
        s1 = await _make_set(
            db,
            title="Charlotte de Witte @ Awakenings",
            played_date=today,
            normalized_title="charlotte de witte @ awakenings",
        )
        # 10 shared mtids
        mtids = list(range(100, 110))
        await _add_tracks(db, s1.id, mtids)

        s2 = await _make_set(
            db,
            title="Charlotte de Witte @ Awakenings",
            played_date=today,
            normalized_title="charlotte de witte @ awakenings",
        )
        # same 10 mtids → 100% overlap
        await _add_tracks(db, s2.id, mtids)

        pair_results, group_results = await match_set(db, s2.id)
        assert pair_results, "Expected at least one match candidate"

        auto_results = [r for r in pair_results if r.verdict.value == "auto_attach"]
        assert auto_results, "Expected AUTO_ATTACH verdict"

        s1_id, s2_id = s1.id, s2.id  # capture before expire_all
        counts = await apply_match_results(db, s2_id, pair_results, group_results)
        assert counts["attached"] >= 1

        db.expire_all()
        s1_ref = (await db.execute(select(DJSet).where(DJSet.id == s1_id))).scalar_one()
        s2_ref = (await db.execute(select(DJSet).where(DJSet.id == s2_id))).scalar_one()
        assert s1_ref.parent_set_id is not None
        assert s2_ref.parent_set_id is not None
        assert s1_ref.parent_set_id == s2_ref.parent_set_id


# ---------------------------------------------------------------------------
# TestImportHookFlagLowOverlap
# ---------------------------------------------------------------------------


class TestImportHookFlagLowOverlap:
    async def test_medium_overlap_inserts_flag(self, db):
        """Two sets with overlap in [0.50, 0.79) → FLAG (duplicate_candidate), not AUTO_ATTACH."""
        today = date(2024, 8, 20)

        # Set A: 10 tracks (mtids 200-209)
        s1 = await _make_set(
            db,
            title="Amelie Lens @ Tomorrowland",
            played_date=today,
            normalized_title="amelie lens @ tomorrowland",
        )
        mtids_a = list(range(200, 210))
        await _add_tracks(db, s1.id, mtids_a)

        # Set B: 6 shared tracks (overlap = 6/10 = 0.60) + 4 unique tracks
        s2 = await _make_set(
            db,
            title="Amelie Lens @ Tomorrowland",
            played_date=today,
            normalized_title="amelie lens @ tomorrowland",
        )
        # 6 shared + 4 unique (mtids 300-303)
        mtids_b = list(range(200, 206)) + list(range(300, 304))
        await _add_tracks(db, s2.id, mtids_b)

        pair_results, group_results = await match_set(db, s2.id)
        assert pair_results, "Expected at least one match candidate"

        flag_results = [r for r in pair_results if r.verdict.value == "flag"]
        assert flag_results, "Expected FLAG verdict for medium overlap"

        counts = await apply_match_results(db, s2.id, pair_results, group_results)
        assert counts["flagged"] >= 1
        assert counts["attached"] == 0

        flags = (await db.execute(select(SetFlag))).scalars().all()
        assert len(flags) >= 1
        flag = flags[0]
        assert flag.status == SetFlagStatus.pending
        # No parent assigned (FLAG, not AUTO_ATTACH)
        s2_id = s2.id  # capture before expire_all
        db.expire_all()
        s2_ref = (await db.execute(select(DJSet).where(DJSet.id == s2_id))).scalar_one()
        assert s2_ref.parent_set_id is None


# ---------------------------------------------------------------------------
# TestImportHookFailSafe
# ---------------------------------------------------------------------------


def _make_mock_client(tracks=None):
    """Build a minimal TrackIDClient mock for import_audiostream tests."""
    if tracks is None:
        tracks = []
    mock_client = MagicMock()
    mock_client.get_set_detail = AsyncMock()
    mock_client.merge_tracklist = MagicMock(return_value=tracks)
    return mock_client


class TestImportHookFailSafe:
    async def test_matching_exception_does_not_abort_import(self, db):
        """If match_set raises, import_audiostream still returns (DJSet, int) normally."""
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 99999,
            "title": "FailSafe Test Set",
            "slug": "failsafe-test-set",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/failsafe-test-set",
            "artworkUrl": None,
            "createdOn": "2024-01-15T20:00:00Z",
            "detectionProcesses": [],
        }
        two_tracks = [
            {"title": "Track One", "artist": "DJ Safe", "startTime": "00:00:00.0000000", "musicTrackId": 1},
            {"title": "Track Two", "artist": "DJ Safe", "startTime": "00:10:00.0000000", "musicTrackId": 2},
        ]
        mock_client = _make_mock_client(tracks=two_tracks)
        mock_client.get_set_detail.return_value = fake_detail

        audiostream = {"id": 99999, "slug": "failsafe-test-set"}

        with patch(
            "services.set_dedup_service.match_set",
            new=AsyncMock(side_effect=RuntimeError("simulated dedup failure")),
        ):
            dj_set, track_count = await import_audiostream(
                db, mock_client, audiostream
            )

        assert dj_set is not None
        assert isinstance(dj_set, DJSet)
        assert track_count == 2

    async def test_normalize_exception_does_not_abort_import(self, db):
        """If the inline title normalization raises, import_audiostream still
        returns normally (AV12: the fail-safe now wraps the inline normalize +
        match, since the full-table backfill call was removed)."""
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 88888,
            "title": "FailSafe Normalize Set",
            "slug": "failsafe-normalize-set",
            "duration": "00:30:00.0000000",
            "url": "https://trackid.net/failsafe-normalize-set",
            "artworkUrl": None,
            "createdOn": "2024-02-20T18:00:00Z",
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        audiostream = {"id": 88888, "slug": "failsafe-normalize-set"}

        with patch(
            "services.set_dedup_service.normalize_set_title",
            side_effect=ValueError("simulated normalize failure"),
        ):
            dj_set, track_count = await import_audiostream(
                db, mock_client, audiostream
            )

        assert dj_set is not None
        assert isinstance(dj_set, DJSet)
        assert track_count == 0


class TestImportHookInlineNormalize:
    """AV12 memory fix: the import normalizes THIS set inline, and no longer
    full-table-backfills every NULL-title set (the removed memory landmine)."""

    async def test_import_normalizes_current_set_only(self, db):
        from trackid.importer import import_audiostream

        # A pre-existing, unrelated set with a NULL normalized_title. The old
        # global backfill would have normalized it on the next import; the new
        # inline path must leave it untouched (no full-table scan).
        other = await _make_set(
            db, title="Unrelated NULL set", external_id="other-null"
        )
        assert other.normalized_title is None
        other_id = other.id

        fake_detail = {
            "id": 77100,
            "title": "Inline Normalized Set [HD]",
            "slug": "inline-normalized-set",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/inline-normalized-set",
            "artworkUrl": None,
            "createdOn": "2024-06-01T20:00:00Z",
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, _ = await import_audiostream(
            db, mock_client, {"id": 77100, "slug": "inline-normalized-set"}
        )

        # The imported set IS normalized inline (decorative tag stripped)...
        assert dj_set.normalized_title
        assert "[hd]" not in dj_set.normalized_title
        # ...but the unrelated NULL set is left untouched.
        db.expire_all()
        other_ref = (
            await db.execute(select(DJSet).where(DJSet.id == other_id))
        ).scalar_one()
        assert other_ref.normalized_title is None


class TestImportDetailCapture:
    """L7: label / end_time_ms (track-level) + can_reprocess (set-level) persisted."""

    async def test_new_set_persists_detail_fields(self, db):
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 77001,
            "title": "Detail Capture Set",
            "slug": "detail-capture-set",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/detail-capture-set",
            "artworkUrl": None,
            "createdOn": "2024-03-10T20:00:00Z",
            "canReprocess": True,
            "detectionProcesses": [],
        }
        tracks = [
            {
                "title": "Track One",
                "artist": "DJ Detail",
                "startTime": "00:00:00.0000000",
                "endTime": "00:05:00.0000000",
                "musicTrackId": 1,
                "label": "Drumcode",
            },
            # endTime + label absent → NULL
            {
                "title": "Track Two",
                "artist": "DJ Detail",
                "startTime": "00:05:00.0000000",
                "musicTrackId": 2,
            },
        ]
        mock_client = _make_mock_client(tracks=tracks)
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, track_count = await import_audiostream(
            db, mock_client, {"id": 77001, "slug": "detail-capture-set"}
        )
        assert track_count == 2
        assert dj_set.can_reprocess is True

        rows = (
            (
                await db.execute(
                    select(SetTrack)
                    .where(SetTrack.set_id == dj_set.id)
                    .order_by(SetTrack.position)
                )
            )
            .scalars()
            .all()
        )
        assert rows[0].label == "Drumcode"
        assert rows[0].end_time_ms == 5 * 60_000
        assert rows[1].label is None
        assert rows[1].end_time_ms is None

    async def test_persists_set_signals(self, db):
        """C13.a: channel/styles + hit-rate/favourite/like counts written from detail."""
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 77010,
            "title": "Signals Set",
            "slug": "signals-set",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/audiostream/signals-set",
            "artworkUrl": None,
            "createdOn": "2024-03-10T20:00:00Z",
            "channel": "LaR'Akaï",
            # Real TrackID DETAIL payload gives style OBJECTS, not bare names
            # (the listing form is names). import_audiostream must extract names
            # onto the sets.styles StringArray — else asyncpg rejects the dicts.
            "styles": [
                {"id": 12, "name": "Techno", "audioStreamCount": None},
                {"id": 34, "name": "House", "audioStreamCount": None},
            ],
            "timeHitRate": 0.82,
            "trackHitRate": 0.71,
            "favouriteCount": 4,
            "likeCount": 9,
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, _ = await import_audiostream(
            db, mock_client, {"id": 77010, "slug": "signals-set"}
        )
        assert dj_set.channel == "LaR'Akaï"
        assert dj_set.styles == ["Techno", "House"]
        assert dj_set.time_hit_rate == 0.82
        assert dj_set.track_hit_rate == 0.71
        assert dj_set.favourite_count == 4
        assert dj_set.like_count == 9

    def test_normalize_styles_handles_both_shapes(self):
        """The style normalizer accepts DETAIL dicts and listing name-strings, and
        drops entries without a usable name."""
        from trackid.importer import _normalize_styles

        assert _normalize_styles(
            [{"id": 1, "name": "Techno"}, {"id": 2, "name": "House"}]
        ) == ["Techno", "House"]
        assert _normalize_styles(["Techno", "House"]) == ["Techno", "House"]
        assert _normalize_styles([{"id": 3}, {"name": ""}, None, "Ambient"]) == [
            "Ambient"
        ]
        assert _normalize_styles(None) == []
        assert _normalize_styles([]) == []

    async def test_missing_signals_are_null_or_empty(self, db):
        """A detail without the signals leaves channel NULL and styles []."""
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 77011,
            "title": "No Signals Set",
            "slug": "no-signals-set",
            "duration": "00:30:00.0000000",
            "url": "https://trackid.net/audiostream/no-signals-set",
            "artworkUrl": None,
            "createdOn": "2024-04-01T18:00:00Z",
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, _ = await import_audiostream(
            db, mock_client, {"id": 77011, "slug": "no-signals-set"}
        )
        assert dj_set.channel is None
        assert dj_set.styles == []
        # No timeHitRate in the payload → recomputed from the track timecodes:
        # a known duration with no identified track is 0 % covered.
        assert dj_set.time_hit_rate == 0.0
        assert dj_set.favourite_count is None

    async def test_persists_derived_metadata(self, db):
        """C13.e: event_date parsed from the title + canonical channel written."""
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 77020,
            "title": "Boiler Room Berlin 25/12/2021",
            "slug": "br-berlin-251221",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/audiostream/br-berlin-251221",
            "artworkUrl": None,
            "createdOn": "2024-03-10T20:00:00Z",
            "channel": "Boiler Room: Berlin",
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, _ = await import_audiostream(
            db, mock_client, {"id": 77020, "slug": "br-berlin-251221"}
        )
        assert dj_set.event_date == date(2021, 12, 25)
        assert dj_set.channel_canonical == "Boiler Room"

    async def test_derived_metadata_null_when_absent(self, db):
        """No date in the title + no channel → event_date NULL, channel_canonical NULL."""
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 77021,
            "title": "Charlotte de Witte @ Awakenings",
            "slug": "cdw-awakenings",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/audiostream/cdw-awakenings",
            "artworkUrl": None,
            "createdOn": "2024-03-10T20:00:00Z",
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, _ = await import_audiostream(
            db, mock_client, {"id": 77021, "slug": "cdw-awakenings"}
        )
        assert dj_set.event_date is None
        assert dj_set.channel_canonical is None

    async def test_missing_can_reprocess_is_null(self, db):
        from trackid.importer import import_audiostream

        fake_detail = {
            "id": 77002,
            "title": "No CanReprocess Set",
            "slug": "no-canreprocess-set",
            "duration": "00:30:00.0000000",
            "url": "https://trackid.net/no-canreprocess-set",
            "artworkUrl": None,
            "createdOn": "2024-04-01T18:00:00Z",
            "detectionProcesses": [],
        }
        mock_client = _make_mock_client(tracks=[])
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, _ = await import_audiostream(
            db, mock_client, {"id": 77002, "slug": "no-canreprocess-set"}
        )
        assert dj_set.can_reprocess is None

    async def test_reimport_refreshes_detail_fields(self, db):
        """Re-import path (existing set) also persists the three fields."""
        from datetime import datetime, timezone

        from trackid.importer import import_audiostream

        existing = DJSet(
            external_id="77003",
            source="trackid",
            title="Old Title",
            last_crawled_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
        )
        db.add(existing)
        await db.flush()
        set_id = existing.id

        fake_detail = {
            "id": 77003,
            "title": "Refreshed Set",
            "slug": "refreshed-set",
            "duration": "01:00:00.0000000",
            "url": "https://trackid.net/refreshed-set",
            "artworkUrl": None,
            "createdOn": "2024-05-01T20:00:00Z",
            "canReprocess": False,
            "detectionProcesses": [],
        }
        tracks = [
            {
                "title": "Refreshed Track",
                "artist": "DJ Detail",
                "startTime": "00:00:00.0000000",
                "endTime": "00:03:30.0000000",
                "musicTrackId": 10,
                "label": "Afterlife",
            },
        ]
        mock_client = _make_mock_client(tracks=tracks)
        mock_client.get_set_detail.return_value = fake_detail

        dj_set, track_count = await import_audiostream(
            db, mock_client, {"id": 77003, "slug": "refreshed-set"}, min_age_hours=0
        )
        assert dj_set.id == set_id  # same row, re-imported
        assert dj_set.can_reprocess is False

        row = (
            await db.execute(select(SetTrack).where(SetTrack.set_id == set_id))
        ).scalar_one()
        assert row.label == "Afterlife"
        assert row.end_time_ms == 3 * 60_000 + 30_000
