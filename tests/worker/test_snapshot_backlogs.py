"""Test for the snapshot_backlogs Celery task (workers/tasks/monitoring).

Runs the real task function (celery ecosystem mocked, same pattern as
test_tasks_observability.py) against an in-memory SQLite engine and asserts it
writes ONE metric_snapshots row whose payload is structured by domain.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
_API_PATH = os.path.join(os.path.dirname(__file__), "../../server/api")
for _p in (_SERVER_PATH, _API_PATH):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Mock infra that isn't available outside Docker (same pattern as
# test_tasks_observability.py — the shared workers.celery_app mock is overwritten
# below, and re-imported per-test via the tasks_env fixture).
_MOCK_MODULES = [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions",
    "curl_cffi", "curl_cffi.requests",
    "requests",
    "workers.celery_app",
]
for _mod in _MOCK_MODULES:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

_celery_mock = MagicMock()


def _task_decorator(*args, **kwargs):
    def decorator(fn):
        fn.name = kwargs.get("name", fn.__name__)
        fn.autoretry_for = kwargs.get("autoretry_for", ())
        fn.bind = kwargs.get("bind", False)
        fn.soft_time_limit = kwargs.get("soft_time_limit")
        fn.time_limit = kwargs.get("time_limit")
        fn.delay = MagicMock()
        fn.s = MagicMock()
        return fn
    if args and callable(args[0]):
        return _task_decorator()(args[0])
    return decorator


_celery_mock.task.side_effect = _task_decorator
_celery_app_mod = MagicMock(celery_app=_celery_mock)
sys.modules["workers.celery_app"] = _celery_app_mod

from datetime import datetime, timedelta, timezone  # noqa: E402

from database import Base  # noqa: E402
from models import (  # noqa: E402
    EMBEDDING_DIM,
    MODEL_NAME,
    MODEL_VERSION,
    Album,
    Artist,
    CatalogAlbum,
    CatalogArtist,
    CatalogEntry,
    CrawlLog,
    DJSet,
    MetricSnapshot,
    TrackEmbedding,
)
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402


@pytest.fixture
def task_engine():
    engine = create_engine("sqlite:///:memory:", isolation_level="AUTOCOMMIT")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def monitoring_task(task_engine, monkeypatch):
    """Import the real monitoring task with celery mocked + engine redirected."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        del sys.modules[m]
    import workers.db as workers_db
    monkeypatch.setattr(workers_db, "get_engine", lambda: task_engine)
    import workers.tasks.monitoring as monitoring_mod
    return SimpleNamespace(mod=monitoring_mod, engine=task_engine)


@pytest.fixture
def fake_self():
    task_self = MagicMock()
    task_self.request.id = "task-snapshot"
    return task_self


class TestSnapshotBacklogs:
    def test_writes_one_snapshot_with_domain_payload(self, monitoring_task, fake_self):
        engine = monitoring_task.engine
        with Session(engine) as s:
            # never_tried deezer backlog + a linked artwork-missing artist +
            # an active root set + a plain catalog row.
            s.add(
                CatalogEntry(
                    title="Track", artist="A", normalized_key="track - a"
                )
            )
            # BPM analysis candidate: preview + real deezer_id + no bpm + not yet
            # analyzed → bpm_analysis_candidate_filter() matches it. Also both
            # rows below are embedding-ELIGIBLE (has_preview + real deezer_id);
            # one gets an embedding seeded after commit, the other stays missing.
            s.add(
                CatalogEntry(
                    title="Preview",
                    artist="B",
                    normalized_key="preview - b",
                    has_preview=True,
                    deezer_id="dz-preview",
                )
            )
            s.add(
                CatalogEntry(
                    title="Preview2",
                    artist="C",
                    normalized_key="preview2 - c",
                    has_preview=True,
                    deezer_id="dz-preview2",
                    bpm=128,  # not a BPM candidate, but still embedding-eligible
                )
            )
            s.add(
                Artist(name="Linked", normalized_name="linked", deezer_id="dz-1")
            )  # backlog_artwork (has_artwork NULL/False)
            s.add(
                Artist(name="Unlinked", normalized_name="unlinked")
            )  # backlog_link (deezer_id NULL)
            s.add(DJSet(source="trackid", title="Root set"))  # recrawl_backlog
            # C7 albums (L8): one album missing both cover + meta, one complete.
            s.add(Album(title="No cover no meta"))  # missing_cover + missing_meta
            s.add(
                Album(
                    title="Complete",
                    has_artwork=True,
                    record_type="album",
                )
            )
            s.commit()
            # One of the two eligible rows already has an embedding for the
            # frozen v1 model → covered=1, eligible=2, missing=1.
            preview_id = s.execute(
                select(CatalogEntry.id).where(CatalogEntry.title == "Preview")
            ).scalar_one()
            s.add(
                TrackEmbedding(
                    catalog_id=preview_id,
                    model_name=MODEL_NAME,
                    model_version=MODEL_VERSION,
                    embedding=[0.0] * EMBEDDING_DIM,
                )
            )
            s.commit()

        result = monitoring_task.mod.snapshot_backlogs(fake_self)

        # Exactly one snapshot row persisted
        with Session(engine) as s:
            rows = s.execute(select(MetricSnapshot)).scalars().all()
        assert len(rows) == 1
        snap = rows[0]
        assert snap.captured_at is not None

        payload = snap.payload
        # Same object is returned by the task
        assert result == payload
        # Structured by domain
        assert set(payload) == {
            "enrich",
            "artists",
            "sets",
            "catalog",
            "albums",
            "embeddings",
            # C14.c community tracklists of YouTube sets.
            "community_tracklists",
            "integrity",
            "coverage",
            # C16 L7: canonical genre coverage (heavy block).
            "genres",
            # AV14: timestamp of the last real integrity/coverage computation.
            "heavy_computed_at",
        }
        assert set(payload["enrich"]) == {"deezer", "beatport"}
        assert set(payload["enrich"]["deezer"]) == {
            "never_tried",
            "due_retry",
            "cooldown",
            "abandoned",
            "total_missing",
            "total_linked",
        }
        # The seeded rows land in the right buckets
        assert payload["enrich"]["deezer"]["never_tried"] == 1
        assert payload["artists"]["backlog_link"] == 1
        assert payload["artists"]["backlog_artwork"] == 1
        assert payload["sets"]["recrawl_backlog"] == 1
        assert payload["catalog"]["total"] == 3
        # E2.c: only the preview-without-bpm row is a BPM-analysis candidate
        # (Preview2 carries a bpm, so it is not).
        assert payload["catalog"]["bpm_missing"] == 1
        # C9.a embeddings: 2 eligible previews, 1 already vectorised → missing=1.
        assert set(payload["embeddings"]) == {"covered", "eligible", "missing"}
        assert payload["embeddings"]["eligible"] == 2
        assert payload["embeddings"]["covered"] == 1
        assert payload["embeddings"]["missing"] == 1
        assert all(isinstance(payload["embeddings"][k], int) for k in payload["embeddings"])
        # C7/L8 albums: additive block, integer counts.
        assert set(payload["albums"]) == {"missing_cover", "missing_meta", "total"}
        assert payload["albums"]["missing_cover"] == 1
        assert payload["albums"]["missing_meta"] == 1
        assert payload["albums"]["total"] == 2
        assert all(isinstance(payload["albums"][k], int) for k in payload["albums"])
        # Observabilité L1: integrity + coverage additive blocks. The enriched
        # rows (Preview/Preview2) carry no M2M link at all → no name to diverge
        # from; all three rows have a flat artist but no catalog_artists row.
        assert payload["integrity"] == {
            "artist_divergence": 0,
            "missing_m2m_link": 3,
        }
        cov = payload["coverage"]
        assert cov["total"] == 3
        assert cov["deezer"] == {"linked": 2, "abandoned": 0}
        assert cov["beatport"] == {"linked": 0, "abandoned": 0}
        assert cov["bpm"] == {"unknown": 1}  # Preview2 has a bpm, no bpm_source
        assert cov["key"] == {}
        assert cov["preview"] == {"covered": 2}
        assert cov["artwork"] == {"covered": 0}
        assert cov["genres"] == {"covered": 0}
        assert cov["embedding"] == {"covered": 1}
        assert cov["artist_link"] == {"covered": 0}
        assert cov["album"] == {"covered": 0}
        # 8-dim histogram: Track = 0 dims, Preview = deezer+embedding,
        # Preview2 = deezer+bpm → one row at 0, two rows at 2.
        assert cov["completeness"]["0"] == 1
        assert cov["completeness"]["2"] == 2
        assert sum(cov["completeness"].values()) == 3
        # Every seeded row is incomplete → one combo per distinct flag pattern.
        assert len(cov["top_combos"]) == 3
        assert all(set(c) == {"dims", "count"} for c in cov["top_combos"])
        assert sum(c["count"] for c in cov["top_combos"]) == 3

    def test_runs_on_empty_db(self, monitoring_task, fake_self):
        result = monitoring_task.mod.snapshot_backlogs(fake_self)

        with Session(monitoring_task.engine) as s:
            assert len(s.execute(select(MetricSnapshot)).scalars().all()) == 1
        assert result["catalog"]["total"] == 0
        assert result["catalog"]["bpm_missing"] == 0
        assert result["enrich"]["deezer"]["total_missing"] == 0
        assert result["embeddings"] == {"covered": 0, "eligible": 0, "missing": 0}
        # Observabilité L1: empty DB → zeros, empty maps/lists, no exception.
        assert result["integrity"] == {
            "artist_divergence": 0,
            "missing_m2m_link": 0,
        }
        cov = result["coverage"]
        assert cov["total"] == 0
        assert cov["deezer"] == {"linked": 0, "abandoned": 0}
        assert cov["bpm"] == {}
        assert cov["key"] == {}
        assert cov["top_combos"] == []
        assert set(cov["completeness"]) == {str(i) for i in range(9)}
        assert sum(cov["completeness"].values()) == 0

    def test_task_has_no_autoretry(self, monitoring_task):
        # Loop-safe: a transient DB blip is retried next hour, never re-looped.
        assert monitoring_task.mod.snapshot_backlogs.autoretry_for == ()


class TestCommunityTracklists:
    """C14.c counters mirror the fetch / link tasks' own selections."""

    def test_counts(self, monitoring_task, fake_self):
        from models import SetTrack

        now = datetime.now(timezone.utc)
        old = now - timedelta(days=400)  # before the 365-day re-link cutoff
        recent = now - timedelta(days=3)
        with Session(monitoring_task.engine) as s:
            # Readable YouTube sets: one never read, one read with a tracklist.
            unread = DJSet(source="youtube", title="unread", external_id="v1")
            read = DJSet(
                source="youtube", title="read", external_id="v2",
                tracklist_checked_at=now, tracklist_source="community",
            )
            # Not readable: no video id, virtual, child of a TrackID-backed parent.
            no_id = DJSet(source="youtube", title="no id")
            virtual = DJSet(source="youtube", title="v", external_id="v3",
                            is_virtual=True)
            vparent = DJSet(source="virtual", title="parent", is_virtual=True)
            s.add_all([unread, read, no_id, virtual, vparent])
            s.flush()
            s.add_all([
                DJSet(source="trackid", title="tid", parent_set_id=vparent.id),
                DJSet(source="youtube", title="yt child", external_id="v4",
                      parent_set_id=vparent.id),
            ])
            cat = CatalogEntry(artist="a", title="t", normalized_key="a|t")
            s.add(cat)
            s.flush()
            s.add_all([
                SetTrack(set_id=read.id, position=1, raw_artist="a",
                         raw_title="t", catalog_id=cat.id),          # linked
                SetTrack(set_id=read.id, position=2, raw_artist="b",
                         raw_title="u"),                             # to link
                SetTrack(set_id=read.id, position=3, raw_artist="c",
                         raw_title="v", match_attempted_at=old),     # to link
                SetTrack(set_id=read.id, position=4, raw_artist="d",
                         raw_title="w", match_attempted_at=recent),  # parked
                SetTrack(set_id=read.id, position=5, raw_title="ID",
                         is_id=True),                                # ID
                SetTrack(set_id=read.id, position=6, raw_title="unsplit"),
            ])
            s.commit()

        result = monitoring_task.mod.snapshot_backlogs(fake_self)

        assert result["community_tracklists"] == {
            "youtube_sets": 2,
            "never_read": 1,
            "with_tracklist": 1,
            "lines": 6,
            "lines_linked": 1,
            "lines_to_link": 2,
        }

    def test_empty_db(self, monitoring_task, fake_self):
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert set(result["community_tracklists"].values()) == {0}


class TestIntegrityBlock:
    """Observabilité L1: X4 integrity counters, snapshotted hourly (the sync
    twin of the late monitoring_service.get_integrity_counters, removed in L3 —
    the API now reads these from the snapshot payload).

    A frank divergence = enriched row whose folded flat artist and folded first
    M2M name (min position) do not contain each other; an accent-only or
    containment difference is NOT a divergence.
    """

    def test_divergence_fold_and_first_position(self, monitoring_task):
        engine = monitoring_task.engine
        with Session(engine) as s:
            radiohead = Artist(name="Radiohead", normalized_name="radiohead")
            beyonce = Artist(name="Beyonce", normalized_name="beyonce")
            first_act = Artist(name="First Act", normalized_name="first act")
            zed = Artist(name="Zed", normalized_name="zed")
            diverge = CatalogEntry(
                title="T1",
                artist="Björk",
                normalized_key="t1 - bjork",
                deezer_id="dz1",
            )
            accent_twin = CatalogEntry(
                title="T2",
                artist="Beyoncé",
                normalized_key="t2 - beyonce",
                deezer_id="dz2",
            )
            multi = CatalogEntry(
                title="T3",
                artist="First Act",
                normalized_key="t3 - first act",
                beatport_id="bp3",
            )
            unlinked = CatalogEntry(
                title="T4", artist="Solo", normalized_key="t4 - solo"
            )
            s.add_all(
                [radiohead, beyonce, first_act, zed, diverge, accent_twin,
                 multi, unlinked]
            )
            s.flush()
            # diverge: folded "bjork" vs "radiohead" → mutual non-containment.
            s.add(CatalogArtist(catalog_id=diverge.id, artist_id=radiohead.id))
            # accent_twin: differs under lower() but folds equal → no divergence.
            s.add(CatalogArtist(catalog_id=accent_twin.id, artist_id=beyonce.id))
            # multi: the MIN-position name ("First Act") matches the flat one; a
            # wrong ordering would pick "Zed" and wrongly count a divergence.
            s.add(
                CatalogArtist(catalog_id=multi.id, artist_id=zed.id, position=1)
            )
            s.add(
                CatalogArtist(
                    catalog_id=multi.id, artist_id=first_act.id, position=0
                )
            )
            s.commit()

        payload = monitoring_task.mod._run_snapshot_backlogs()

        # Only `diverge` counts; `unlinked` is the only row with a flat artist
        # and no catalog_artists link at all.
        assert payload["integrity"] == {
            "artist_divergence": 1,
            "missing_m2m_link": 1,
        }


    def test_divergence_join_then_window_equivalence(self, monitoring_task):
        """Join-then-window rewrite (2026-12-04): same first-M2M pick and the
        same row filters as the former correlated subquery."""
        engine = monitoring_task.engine
        with Session(engine) as s:
            # Added in this order → alpha.id < bravo.id < charlie.id < delta.id.
            alpha = Artist(name="Alpha", normalized_name="alpha")
            bravo = Artist(name="Bravo", normalized_name="bravo")
            charlie = Artist(name="Charlie", normalized_name="charlie")
            delta = Artist(name="Delta", normalized_name="delta")
            s.add_all([alpha, bravo, charlie, delta])
            s.flush()

            def _entry(key, artist, **ids):
                e = CatalogEntry(
                    title=key, artist=artist, normalized_key=key, **ids
                )
                s.add(e)
                s.flush()
                return e

            def _link(entry, artist, position=None):
                s.add(
                    CatalogArtist(
                        catalog_id=entry.id, artist_id=artist.id, position=position
                    )
                )

            # (1a) min position wins: Bravo(1) before Alpha(2) → "Bravo" == flat
            # → 0. Picking Alpha would wrongly count.
            min_pos = _entry("k-minpos", "Bravo", deezer_id="dz-a")
            _link(min_pos, alpha, 2)
            _link(min_pos, bravo, 1)
            # (1b) NULL position sorts LAST: Bravo(5) before Alpha(NULL) →
            # "Alpha" vs "Bravo" → +1. NULL-first would pick Alpha → 0.
            null_last = _entry("k-null", "Alpha", deezer_id="dz-b")
            _link(null_last, alpha, None)
            _link(null_last, bravo, 5)
            # (1c) equal position → lowest artist_id: Charlie before Delta →
            # "Delta" vs "Charlie" → +1. Picking Delta would give 0.
            tie = _entry("k-tie", "Delta", beatport_id="bp-c")
            _link(tie, delta, 0)
            _link(tie, charlie, 0)
            # (2) enriched but no M2M link → dropped by the inner join → 0
            # (counted in missing_m2m_link instead).
            _entry("k-nolink", "Zulu", deezer_id="dz-d")
            # (3) not enriched (no beatport_id/deezer_id) → 0 despite the
            # obvious divergence.
            not_enriched = _entry("k-noid", "Alpha")
            _link(not_enriched, delta, 0)
            # (4) empty / blank flat artist → ignored → 0.
            empty = _entry("k-empty", "", deezer_id="dz-e")
            _link(empty, delta, 0)
            blank = _entry("k-blank", "  ", deezer_id="dz-f")
            _link(blank, delta, 0)
            # (5) 3 artists, diverging first name "Alpha" vs "Echo" → counted
            # ONCE (+1), not once per joined artist row.
            multi = _entry("k-multi", "Echo", deezer_id="dz-g")
            _link(multi, alpha, 0)
            _link(multi, bravo, 1)
            _link(multi, charlie, 2)
            s.commit()

        payload = monitoring_task.mod._run_snapshot_backlogs()

        # null_last + tie + multi = 3. missing_m2m_link: only k-nolink has a
        # non-blank flat artist and no link at all.
        assert payload["integrity"] == {
            "artist_divergence": 3,
            "missing_m2m_link": 1,
        }


class TestCoverageBlock:
    """Observabilité L1: per-dimension coverage + 8-dim completeness matrix."""

    def test_dimensions_histogram_and_combos(self, monitoring_task):
        engine = monitoring_task.engine
        with Session(engine) as s:
            linker = Artist(name="Linker", normalized_name="linker")
            album = Album(title="Full album", deezer_album_id="alb-1")
            full = CatalogEntry(
                title="Full",
                artist="Linker",
                normalized_key="full - linker",
                deezer_id="dz-full",
                beatport_id="bp-full",
                bpm=128,
                bpm_source="beatport",
                key="8A",
                key_source="beatport",
                genres=["Techno"],
                has_artwork=True,
                has_preview=True,
            )
            partial = CatalogEntry(
                title="Partial",
                artist="P",
                normalized_key="partial - p",
                deezer_id="dz-part",
                bpm=120,  # bpm present, bpm_source NULL → "unknown" bucket
            )
            empty = CatalogEntry(
                title="Empty", artist="E", normalized_key="empty - e"
            )
            sentinel = CatalogEntry(
                title="Sentinel",
                artist="S",
                normalized_key="sentinel - s",
                deezer_id="NOT_FOUND",  # sentinel ≠ linked for coverage
            )
            s.add_all([linker, album, full, partial, empty, sentinel])
            s.flush()
            s.add(CatalogArtist(catalog_id=full.id, artist_id=linker.id))
            s.add(CatalogAlbum(catalog_id=full.id, album_id=album.id))
            s.add(
                TrackEmbedding(
                    catalog_id=full.id,
                    model_name=MODEL_NAME,
                    model_version=MODEL_VERSION,
                    embedding=[0.0] * EMBEDDING_DIM,
                )
            )
            # Wrong model version → must NOT count as embedding coverage.
            s.add(
                TrackEmbedding(
                    catalog_id=empty.id,
                    model_name=MODEL_NAME,
                    model_version="other-version",
                    embedding=[0.0] * EMBEDDING_DIM,
                )
            )
            s.commit()

        payload = monitoring_task.mod._run_snapshot_backlogs()

        cov = payload["coverage"]
        assert cov["total"] == 4
        assert cov["deezer"]["linked"] == 2  # full + partial, sentinel excluded
        assert cov["beatport"]["linked"] == 1
        assert cov["bpm"] == {"beatport": 1, "unknown": 1}
        assert cov["key"] == {"beatport": 1}
        assert cov["preview"] == {"covered": 1}
        assert cov["artwork"] == {"covered": 1}
        assert cov["genres"] == {"covered": 1}
        assert cov["embedding"] == {"covered": 1}  # frozen model only
        assert cov["artist_link"] == {"covered": 1}
        assert cov["album"] == {"covered": 1}
        # full = 8/8, partial = deezer+bpm = 2, empty + sentinel = 0.
        assert cov["completeness"]["8"] == 1
        assert cov["completeness"]["2"] == 1
        assert cov["completeness"]["0"] == 2
        assert sum(cov["completeness"].values()) == 4
        # top_combos: INCOMPLETE rows only, count desc — the two 0-dim rows
        # group together and rank first; the complete row never appears.
        assert len(cov["top_combos"]) == 2
        first, second = cov["top_combos"]
        assert first["count"] == 2
        assert not any(first["dims"].values())
        assert second["count"] == 1
        assert second["dims"]["deezer"] is True
        assert second["dims"]["bpm"] is True
        assert set(first["dims"]) == {
            "deezer", "beatport", "bpm", "key", "genres", "artwork",
            "embedding", "artist_link",
        }
        # JSON-serialisable payload: str keys, int/bool leaves.
        assert all(isinstance(k, str) for k in cov["bpm"])
        assert all(
            isinstance(v, bool) for c in cov["top_combos"]
            for v in c["dims"].values()
        )


    def test_in_subselects_count_each_title_once(self, monitoring_task):
        """IN rewrite (2026-12-04): another model's embedding is not coverage,
        and a multi-artist title counts once in artist_link/total/completeness."""
        engine = monitoring_task.engine
        with Session(engine) as s:
            a1 = Artist(name="A1", normalized_name="a1")
            a2 = Artist(name="A2", normalized_name="a2")
            a3 = Artist(name="A3", normalized_name="a3")
            multi = CatalogEntry(title="M", artist="A1", normalized_key="m - a1")
            single = CatalogEntry(title="S", artist="A1", normalized_key="s - a1")
            s.add_all([a1, a2, a3, multi, single])
            s.flush()
            for pos, a in enumerate((a1, a2, a3)):
                s.add(CatalogArtist(catalog_id=multi.id, artist_id=a.id, position=pos))
            s.add(CatalogArtist(catalog_id=single.id, artist_id=a1.id))
            # multi: embedding of ANOTHER model name → not covered.
            s.add(
                TrackEmbedding(
                    catalog_id=multi.id,
                    model_name="other-model",
                    model_version=MODEL_VERSION,
                    embedding=[0.0] * EMBEDDING_DIM,
                )
            )
            # single: frozen model → covered.
            s.add(
                TrackEmbedding(
                    catalog_id=single.id,
                    model_name=MODEL_NAME,
                    model_version=MODEL_VERSION,
                    embedding=[0.0] * EMBEDDING_DIM,
                )
            )
            s.commit()

        payload = monitoring_task.mod._run_snapshot_backlogs()

        cov = payload["coverage"]
        assert cov["total"] == 2
        assert cov["artist_link"] == {"covered": 2}
        assert cov["embedding"] == {"covered": 1}
        # multi = artist_link only (1 dim); single = artist_link + embedding (2).
        assert cov["completeness"]["1"] == 1
        assert cov["completeness"]["2"] == 1
        assert sum(cov["completeness"].values()) == cov["total"]
        by_count = {
            sum(c["dims"].values()): c for c in cov["top_combos"]
        }
        assert by_count[1]["count"] == 1
        assert by_count[1]["dims"]["artist_link"] is True
        assert by_count[1]["dims"]["embedding"] is False
        assert by_count[2]["dims"]["embedding"] is True


class TestFluxBudgetAlert:
    """C12 (L8): flux-vs-budget health signal on the Beatport source.

    A live-flux row = enrich_priority >= FLUX_BAND (100), beatport_id NULL,
    beatport_searched_at NULL. When those never-tried flux rows alone exceed the
    Beatport daily budget, the backfill is starved → payload flag + Sentry warn.
    """

    def _add_flux_rows(self, engine, n):
        with Session(engine) as s:
            for i in range(n):
                s.add(
                    CatalogEntry(
                        title=f"Flux{i}",
                        artist="A",
                        normalized_key=f"flux{i} - a",
                        enrich_priority=100,  # == FLUX_BAND, and beatport_* NULL
                    )
                )
            s.commit()

    def _flux_calls(self, fake_sentry):
        return [
            c for c in fake_sentry.capture_message.call_args_list
            if c.args and c.args[0].startswith("C12 flux backlog")
        ]

    def _fake_redis(self, monitoring_task, monkeypatch):
        store = {}

        class _R:
            def set(self, key, value, nx=False, ex=None):
                if nx and key in store:
                    return None
                store[key] = value
                return True

        monkeypatch.setattr(monitoring_task.mod, "_alert_redis", lambda: _R())
        return store

    def test_flux_over_capacity_sets_flag_and_alerts(
        self, monitoring_task, monkeypatch
    ):
        # Budget 0 → capacity 24 × min(550, 0) = 0, so 2 flux rows exceed it.
        monkeypatch.setenv("ENRICH_NIGHTLY_BUDGET_BEATPORT", "0")
        self._add_flux_rows(monitoring_task.engine, 2)
        self._fake_redis(monitoring_task, monkeypatch)

        fake_sentry = MagicMock()
        monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sentry)
        monkeypatch.setattr(monitoring_task.mod, "SENTRY_DSN", "fake-dsn")

        payload = monitoring_task.mod._run_snapshot_backlogs()

        bp = payload["enrich"]["beatport"]
        assert bp["flux_never_tried"] == 2
        assert bp["flux_budget"] == 0
        assert bp["flux_capacity"] == 0
        assert bp["flux_over_budget"] is True
        # Sentry warning raised with both numbers in the message.
        calls = self._flux_calls(fake_sentry)
        assert len(calls) == 1
        assert calls[0].kwargs.get("level") == "warning"
        assert calls[0].kwargs.get("fingerprint") == ["c12-flux-over-capacity"]
        msg = calls[0].args[0]
        assert "2 never-tried" in msg and "> 0/day" in msg

    def test_capacity_is_runs_per_day_times_per_run_cap(
        self, monitoring_task, monkeypatch
    ):
        # DIGGY-APP-26: the budget (6000) is a PER-RUN bound; the real daily
        # capacity is 24 × min(700, 6000) = 16800. Backlog above the budget but
        # below the capacity must NOT alert.
        monkeypatch.setenv("ENRICH_NIGHTLY_BUDGET_BEATPORT", "6000")
        self._add_flux_rows(monitoring_task.engine, 2)

        payload = monitoring_task.mod._run_snapshot_backlogs()

        bp = payload["enrich"]["beatport"]
        assert bp["flux_budget"] == 6000
        assert bp["flux_capacity"] == 16800
        assert bp["flux_over_budget"] is False

    def test_small_budget_bounds_capacity(self, monitoring_task, monkeypatch):
        # budget < batch_size: each run is capped by the budget → 24 × 1 = 24.
        monkeypatch.setenv("ENRICH_NIGHTLY_BUDGET_BEATPORT", "1")
        self._add_flux_rows(monitoring_task.engine, 2)

        payload = monitoring_task.mod._run_snapshot_backlogs()

        bp = payload["enrich"]["beatport"]
        assert bp["flux_capacity"] == 24
        assert bp["flux_over_budget"] is False

    def test_flux_alert_deduplicated_across_runs(self, monitoring_task, monkeypatch):
        # Hourly snapshots used to fire one Sentry event per run (371 events).
        monkeypatch.setenv("ENRICH_NIGHTLY_BUDGET_BEATPORT", "0")
        self._add_flux_rows(monitoring_task.engine, 2)
        self._fake_redis(monitoring_task, monkeypatch)

        fake_sentry = MagicMock()
        monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sentry)
        monkeypatch.setattr(monitoring_task.mod, "SENTRY_DSN", "fake-dsn")

        monitoring_task.mod._run_snapshot_backlogs()
        monitoring_task.mod._run_snapshot_backlogs()

        assert len(self._flux_calls(fake_sentry)) == 1

    def test_flux_within_budget_no_alert(self, monitoring_task, monkeypatch):
        monkeypatch.setenv("ENRICH_NIGHTLY_BUDGET_BEATPORT", "6000")
        self._add_flux_rows(monitoring_task.engine, 2)

        fake_sentry = MagicMock()
        monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sentry)
        monkeypatch.setattr(monitoring_task.mod, "SENTRY_DSN", "fake-dsn")

        payload = monitoring_task.mod._run_snapshot_backlogs()

        bp = payload["enrich"]["beatport"]
        assert bp["flux_never_tried"] == 2
        assert bp["flux_over_budget"] is False
        assert not fake_sentry.capture_message.called

    def test_null_priority_row_is_not_flux(self, monitoring_task, monkeypatch):
        # enrich_priority NULL coalesces to PRIORITY_BASELINE (75 < 100): the row
        # IS a Beatport never-tried backlog entry but NOT a flux row.
        monkeypatch.setenv("ENRICH_NIGHTLY_BUDGET_BEATPORT", "6000")
        with Session(monitoring_task.engine) as s:
            s.add(
                CatalogEntry(
                    title="Baseline",
                    artist="A",
                    normalized_key="baseline - a",
                    # enrich_priority left NULL
                )
            )
            s.commit()

        payload = monitoring_task.mod._run_snapshot_backlogs()

        bp = payload["enrich"]["beatport"]
        assert bp["never_tried"] == 1  # counted as a beatport never-tried row
        assert bp["flux_never_tried"] == 0  # but NOT flux
        assert bp["flux_over_budget"] is False


class TestHeavyMetricsCarryForward:
    """AV14: integrity + coverage (full-catalog scans, DIGGY-APP-1V/1T) are
    recomputed every HEAVY_METRICS_INTERVAL_HOURS and carried forward verbatim
    from the previous snapshot in between. Hourly backlogs stay fresh."""

    _MARKER_INTEGRITY = {"artist_divergence": 42, "missing_m2m_link": 7}
    _MARKER_COVERAGE = {"total": 999, "marker": True}

    def _seed_prev(self, engine, *, computed_hours_ago, **overrides):
        now = datetime.now(timezone.utc)
        payload = {
            "integrity": dict(self._MARKER_INTEGRITY),
            "coverage": dict(self._MARKER_COVERAGE),
            "heavy_computed_at": (
                now - timedelta(hours=computed_hours_ago)
            ).isoformat(),
        }
        payload.update(overrides)
        with Session(engine) as s:
            s.add(MetricSnapshot(captured_at=now - timedelta(hours=1), payload=payload))
            s.commit()
        return payload["heavy_computed_at"]

    def _add_track(self, engine):
        with Session(engine) as s:
            s.add(CatalogEntry(title="T", artist="A", normalized_key="a|t"))
            s.commit()

    def test_fresh_previous_is_carried_forward(self, monitoring_task, fake_self):
        stamp = self._seed_prev(monitoring_task.engine, computed_hours_ago=2)
        self._add_track(monitoring_task.engine)

        result = monitoring_task.mod.snapshot_backlogs(fake_self)

        # Heavy blocks reused verbatim, stamp of the source run repeated …
        assert result["integrity"] == self._MARKER_INTEGRITY
        assert result["coverage"] == self._MARKER_COVERAGE
        assert result["heavy_computed_at"] == stamp
        # … while the hourly counters stay live.
        assert result["catalog"]["total"] == 1

    def test_stale_previous_is_recomputed(self, monitoring_task, fake_self):
        stamp = self._seed_prev(monitoring_task.engine, computed_hours_ago=7)
        self._add_track(monitoring_task.engine)

        result = monitoring_task.mod.snapshot_backlogs(fake_self)

        assert result["coverage"]["total"] == 1
        assert "marker" not in result["coverage"]
        assert result["integrity"] == {"artist_divergence": 0, "missing_m2m_link": 1}
        assert result["heavy_computed_at"] != stamp

    def test_interval_boundary_uses_slack(self, monitoring_task, fake_self):
        # Beat at :30 sharp, stamp taken during the previous run: 5h55 elapsed
        # on a 6h interval must already recompute (no extra skipped run).
        self._seed_prev(monitoring_task.engine, computed_hours_ago=5 + 55 / 60)
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert "marker" not in result["coverage"]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"heavy_computed_at": None},  # pre-AV14 snapshot
            {"heavy_computed_at": "not-a-date"},
            {"coverage": None},  # pre-OBS snapshot
            {"integrity": "corrupt"},
        ],
    )
    def test_unusable_previous_is_recomputed(
        self, monitoring_task, fake_self, overrides
    ):
        self._seed_prev(monitoring_task.engine, computed_hours_ago=1, **overrides)
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert isinstance(result["coverage"], dict)
        assert "marker" not in result["coverage"]
        assert result["integrity"] == {"artist_divergence": 0, "missing_m2m_link": 0}

    def test_interval_disabled_always_recomputes(
        self, monitoring_task, fake_self, monkeypatch
    ):
        monkeypatch.setattr(monitoring_task.mod, "HEAVY_METRICS_INTERVAL_HOURS", 1)
        self._seed_prev(monitoring_task.engine, computed_hours_ago=0)
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert "marker" not in result["coverage"]

    def test_successive_runs_reuse_then_recompute(self, monitoring_task, fake_self):
        # First run on an empty table computes; the immediate next one reuses it.
        first = monitoring_task.mod.snapshot_backlogs(fake_self)
        self._add_track(monitoring_task.engine)
        second = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert second["heavy_computed_at"] == first["heavy_computed_at"]
        assert second["coverage"] == first["coverage"]
        assert second["catalog"]["total"] == 1


class TestGenreMetrics:
    """C16 L7: additive heavy key ``genres`` (canonical genre coverage of the
    visible catalog), computed on a heavy run, carried forward otherwise."""

    def _seed(self, engine):
        stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
        rows = [
            dict(genre_source="beatport", genre_family="house"),
            dict(genre_source="beatport", genre_family="techno"),
            dict(genre_source="admin", genre_family="house", genre_forced=True),
            dict(genre_source="model", genre_family="house", genre_model_at=stamp),
            dict(genre_source="model", genre_family="other", genre_model_at=stamp),
            dict(genre_model_at=stamp),  # evaluated, unclassified
            dict(),  # never evaluated
            dict(),  # never evaluated
            # masked rows never count
            dict(genre_source="beatport", hidden_reason="farm_fort"),
            dict(hidden_reason="farm_fort"),
        ]
        with Session(engine) as s:
            for i, kw in enumerate(rows):
                s.add(CatalogEntry(title=f"G{i}", artist="A", normalized_key=f"g|{i}", **kw))
            s.commit()

    def test_computed_on_heavy_run(self, monitoring_task, fake_self):
        self._seed(monitoring_task.engine)
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert result["genres"] == {
            "beatport": 2,
            "admin": 1,
            "model_electronic": 1,
            "model_other": 1,
            "unclassified_evaluated": 1,
            "never_evaluated": 2,
            # C16 L8 counters (no set / artist seeded here).
            "set_families": {"none": 0},
            "artist_families": {"none": 0},
        }

    def test_empty_db_zeros(self, monitoring_task, fake_self):
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        genres = dict(result["genres"])
        assert genres.pop("set_families") == {"none": 0}
        assert genres.pop("artist_families") == {"none": 0}
        assert set(genres.values()) == {0}

    def test_family_dominance_counters(self, monitoring_task, fake_self):
        # C16 L8: reliable ROOT sets and visible artists per dominant family.
        from models import Artist, DJSet

        with Session(monitoring_task.engine) as s:
            root = DJSet(source="trackid", title="root", genre_family="house")
            s.add(root)
            s.flush()
            s.add_all([
                DJSet(source="trackid", title="root2", genre_family="house"),
                DJSet(source="trackid", title="root3"),
                DJSet(source="trackid", title="other", genre_family="other"),
                # child and unreliable sets are not counted
                DJSet(source="trackid", title="child", genre_family="techno",
                      parent_set_id=root.id),
                DJSet(source="trackid", title="bad", genre_family="techno",
                      unreliable=True),
                Artist(name="A1", normalized_name="a1", genre_family="techno"),
                Artist(name="A2", normalized_name="a2"),
                Artist(name="A3", normalized_name="a3", genre_family="techno",
                       hidden_reason="farm_fort"),  # masked → not counted
            ])
            s.commit()
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert result["genres"]["set_families"] == {"house": 2, "other": 1, "none": 1}
        assert result["genres"]["artist_families"] == {"techno": 1, "none": 1}

    def test_l7_genres_block_without_families_is_recomputed(
        self, monitoring_task, fake_self
    ):
        # Fresh pre-L8 snapshot carrying an L7 genres block: the block is
        # recomputed alone (gains the counters), integrity/coverage stay carried.
        now = datetime.now(timezone.utc)
        stamp = (now - timedelta(hours=1)).isoformat()
        marker = {"total": 999, "marker": True}
        with Session(monitoring_task.engine) as s:
            s.add(
                MetricSnapshot(
                    captured_at=now - timedelta(hours=1),
                    payload={
                        "integrity": {"artist_divergence": 1, "missing_m2m_link": 2},
                        "coverage": marker,
                        "genres": {"beatport": 42},
                        "heavy_computed_at": stamp,
                    },
                )
            )
            s.commit()
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert result["coverage"] == marker
        assert result["genres"]["beatport"] == 0
        assert result["genres"]["set_families"] == {"none": 0}

    def test_carried_forward_with_heavy_blocks(self, monitoring_task, fake_self):
        first = monitoring_task.mod.snapshot_backlogs(fake_self)
        self._seed(monitoring_task.engine)
        second = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert second["heavy_computed_at"] == first["heavy_computed_at"]
        assert second["genres"] == first["genres"]  # recopied, not recomputed

    def test_missing_in_fresh_previous_is_computed_alone(
        self, monitoring_task, fake_self
    ):
        # Pre-L7 snapshot (fresh integrity/coverage, no genres): the integrity/
        # coverage blocks stay carried, only genres is computed.
        now = datetime.now(timezone.utc)
        stamp = (now - timedelta(hours=1)).isoformat()
        marker = {"total": 999, "marker": True}
        with Session(monitoring_task.engine) as s:
            s.add(
                MetricSnapshot(
                    captured_at=now - timedelta(hours=1),
                    payload={
                        "integrity": {"artist_divergence": 1, "missing_m2m_link": 2},
                        "coverage": marker,
                        "heavy_computed_at": stamp,
                    },
                )
            )
            s.commit()
        self._seed(monitoring_task.engine)
        result = monitoring_task.mod.snapshot_backlogs(fake_self)
        assert result["coverage"] == marker
        assert result["heavy_computed_at"] == stamp
        assert result["genres"]["beatport"] == 2
        assert result["genres"]["never_evaluated"] == 2


class TestRetentionPurge:
    """AV3: metric_snapshots + crawl_logs are purged past RETENTION_DAYS."""

    def test_purges_old_rows_keeps_recent(self, monitoring_task, fake_self):
        engine = monitoring_task.engine
        retention_days = monitoring_task.mod.RETENTION_DAYS
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=retention_days + 30)  # well past the cutoff
        recent_ts = now - timedelta(days=10)  # comfortably inside the window

        with Session(engine) as s:
            s.add(MetricSnapshot(captured_at=old_ts, payload={"old": True}))
            s.add(MetricSnapshot(captured_at=recent_ts, payload={"recent": True}))
            s.add(
                CrawlLog(task_type="enrich_catalog", started_at=old_ts, status="success")
            )
            s.add(
                CrawlLog(
                    task_type="enrich_catalog", started_at=recent_ts, status="success"
                )
            )
            s.commit()

        monitoring_task.mod.snapshot_backlogs(fake_self)

        with Session(engine) as s:
            snap_dates = s.execute(
                select(MetricSnapshot.captured_at)
            ).scalars().all()
            log_dates = s.execute(select(CrawlLog.started_at)).scalars().all()

        # No row older than the cutoff survives on either table. SQLite reads
        # tz-aware columns back as naive, so compare on a naive UTC basis.
        def _naive(d):
            return d.replace(tzinfo=None) if d.tzinfo else d

        cutoff = (now - timedelta(days=retention_days)).replace(tzinfo=None)
        assert all(_naive(d) >= cutoff for d in snap_dates), snap_dates
        assert all(_naive(d) >= cutoff for d in log_dates), log_dates
        # The recent seed + the snapshot the run just wrote remain; the old is gone.
        assert len(snap_dates) == 2
        assert len(log_dates) == 1

    def test_purge_is_idempotent_on_second_run(self, monitoring_task, fake_self):
        engine = monitoring_task.engine
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=monitoring_task.mod.RETENTION_DAYS + 30)
        with Session(engine) as s:
            s.add(MetricSnapshot(captured_at=old_ts, payload={"old": True}))
            s.commit()

        monitoring_task.mod.snapshot_backlogs(fake_self)  # purges the old row
        monitoring_task.mod.snapshot_backlogs(fake_self)  # nothing old left to purge

        with Session(engine) as s:
            rows = s.execute(select(MetricSnapshot)).scalars().all()
        # Two runs → two fresh snapshots, the pre-existing old one is gone.
        assert len(rows) == 2
        assert all(r.payload != {"old": True} for r in rows)


class TestRunningReaper:
    """AV12 follow-up: orphaned 'running' crawl_logs rows (a worker SIGKILLed
    before CrawlLogger.__exit__) are flipped to a terminal 'error' once older
    than CRAWL_LOG_REAP_AGE_HOURS (> the 9000s max task time_limit)."""

    def test_reaps_old_running_keeps_recent_and_terminal(
        self, monitoring_task, fake_self
    ):
        engine = monitoring_task.engine
        now = datetime.now(timezone.utc)
        reap_h = monitoring_task.mod.CRAWL_LOG_REAP_AGE_HOURS
        stale_ts = now - timedelta(hours=reap_h + 1)  # definitively dead
        live_ts = now - timedelta(minutes=5)  # a genuinely running task

        with Session(engine) as s:
            s.add(
                CrawlLog(
                    task_type="crawl_trackid_latest",
                    started_at=stale_ts,
                    status="running",
                )
            )
            s.add(
                CrawlLog(
                    task_type="enrich_catalog_beatport",
                    started_at=live_ts,
                    status="running",
                )
            )
            # A terminal row older than the cutoff must stay untouched.
            s.add(
                CrawlLog(
                    task_type="crawl_radar",
                    started_at=stale_ts,
                    status="success",
                )
            )
            s.commit()

        monitoring_task.mod.snapshot_backlogs(fake_self)

        with Session(engine) as s:
            rows = {
                r.task_type: r
                for r in s.execute(select(CrawlLog)).scalars().all()
            }
        # Stale running → reaped to error with a non-empty message + finished_at.
        reaped = rows["crawl_trackid_latest"]
        assert reaped.status == "error"
        assert "reaped" in (reaped.error_message or "")
        assert reaped.finished_at is not None
        # Young running row untouched (could be a live task).
        assert rows["enrich_catalog_beatport"].status == "running"
        # Already-terminal row untouched despite its age.
        assert rows["crawl_radar"].status == "success"

    def test_reaper_is_idempotent_on_second_run(self, monitoring_task, fake_self):
        engine = monitoring_task.engine
        now = datetime.now(timezone.utc)
        reap_h = monitoring_task.mod.CRAWL_LOG_REAP_AGE_HOURS
        with Session(engine) as s:
            s.add(
                CrawlLog(
                    task_type="crawl_trackid_latest",
                    started_at=now - timedelta(hours=reap_h + 1),
                    status="running",
                )
            )
            s.commit()

        monitoring_task.mod.snapshot_backlogs(fake_self)  # reaps it
        monitoring_task.mod.snapshot_backlogs(fake_self)  # nothing left to reap

        with Session(engine) as s:
            statuses = [
                r.status
                for r in s.execute(select(CrawlLog)).scalars().all()
            ]
        assert statuses == ["error"]
