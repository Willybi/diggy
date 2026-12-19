"""Tests for the C14.c L5b OPS script ``scripts/import_community_matches``.

The script writes the results of the LOCAL ``lines`` tool (NDJSON with the
platform payloads) through the L5a write module ``workers.yt_tracklist_link``
AS IS, with zero search call. Driven end-to-end over an OWN SQLite file
(aiosqlite) with the REAL write module + ``_crawl_track`` + ``enrich_from_beatport``
+ ``materialize_parent``; celery is mocked like in
``test_tasks_match_community_tracklists`` (``workers.tasks.artists`` imports the
Celery app).

Parallel-safe: each test builds its own database file under ``tmp_path``.
"""
import asyncio
import datetime
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

for _mod in [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions", "requests", "curl_cffi",
]:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

_celery_mock = MagicMock()
_celery_mock.task.side_effect = lambda *a, **k: (lambda fn: fn)
_celery_app_mod = MagicMock(celery_app=_celery_mock, REDIS_URL="redis://test")

from scripts import import_community_matches as icm  # noqa: E402

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
D = datetime.date


@pytest.fixture(autouse=True)
def _harness(monkeypatch):
    """Celery app mocked + ``bulk_get_or_create_catalog`` on SQLite."""
    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from workers import db as workers_db

    monkeypatch.setattr(workers_db, "pg_insert", sqlite_insert)


# ── DB harness ────────────────────────────────────────────────────────────────


def _db(tmp_path, seed_fn):
    from database import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    db_file = tmp_path / "ops.db"
    sync_engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(sync_engine)
    ids = {}
    with Session(sync_engine) as s:
        seed_fn(s, ids)
        s.commit()
    return sync_engine, f"sqlite+aiosqlite:///{db_file}", ids


def _import(url, records, *, apply, now=NOW):
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]

    async def _go():
        engine = create_async_engine(url)
        # SQLite gotcha (SQLAlchemy docs, "Serializable isolation / Savepoints"):
        # without an explicit BEGIN, the driver lets the first SAVEPOINT open the
        # transaction and its RELEASE COMMITS it — a begin_nested() would then
        # persist through the outer rollback (dry-run). PostgreSQL always BEGINs;
        # mirror it here so the dry-run rollback is tested faithfully.
        @event.listens_for(engine.sync_engine, "connect")
        def _no_autobegin(dbapi_conn, _record):
            dbapi_conn.isolation_level = None

        @event.listens_for(engine.sync_engine, "begin")
        def _explicit_begin(conn):
            conn.exec_driver_sql("BEGIN")

        factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            return await icm.import_matches(factory, lines, apply=apply, now=now)
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def _add_set(s, *, tracklist_source="community", parent_set_id=None,
             is_virtual=False, title="Set"):
    from models import DJSet

    dj = DJSet(source="youtube", external_id=None, title=title,
               played_date=D(2026, 6, 1), tracklist_source=tracklist_source,
               parent_set_id=parent_set_id, is_virtual=is_virtual)
    s.add(dj)
    s.flush()
    return dj.id


def _add_line(s, set_id, position, artist, title, *, attempted=None, catalog_id=None):
    from models import SetTrack

    st = SetTrack(set_id=set_id, position=position, raw_artist=artist,
                  raw_title=title, is_id=False, match_attempted_at=attempted,
                  catalog_id=catalog_id)
    s.add(st)
    s.flush()
    return st.id


def _rec(st_id, set_id, artist, title, status, **extra):
    rec = {"set_track_id": st_id, "set_id": set_id, "raw_artist": artist,
           "raw_title": title, "status": status, "orientation": None,
           "deezer_track": None, "beatport_track": None, "version_rejected": 0}
    rec.update(extra)
    return rec


def _deezer_hit(track_id, title, artist, isrc, **extra):
    hit = {"id": track_id, "title": title,
           "artist": {"id": track_id + 5000, "name": artist},
           "isrc": isrc, "duration": 300}
    hit.update(extra)
    return hit


def _bp_payload(track_id, name, mix, artists):
    from beatport.client import _normalize_api_track

    return _normalize_api_track({
        "id": track_id, "name": name, "mix_name": mix,
        "artists": [{"id": i, "name": a} for i, a in enumerate(artists, 1)],
        "bpm": 125, "isrc": None, "release": {}, "length_ms": 400000,
    })


def _line(engine, st_id):
    from models import SetTrack
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        st = s.get(SetTrack, st_id)
        return st.catalog_id, st.match_attempted_at


def _naive(dt):
    return dt.replace(tzinfo=None)


def _seed_one(s, ids):
    ids["set"] = _add_set(s)
    ids["bicep"] = _add_line(s, ids["set"], 1, "Bicep", "Glue")
    ids["nobody"] = _add_line(s, ids["set"], 2, "Nobody", "Nothing")


# ── pure contract ─────────────────────────────────────────────────────────────


def test_validate_and_parse_records():
    ok = _rec(1, 1, "A", "B", "none")
    assert icm.validate_record(ok) is ok
    assert icm.validate_record(_rec(True, 1, "A", "B", "none")) is None
    assert icm.validate_record(_rec(1, 1, "A", "B", "maybe")) is None
    assert icm.validate_record(_rec(1, 1, "A", "B", "deezer")) is None  # no payload
    assert icm.validate_record(_rec(1, 1, "A", "B", "beatport")) is None
    by_set, malformed, total = icm.parse_records(
        [json.dumps(_rec(1, 2, "A", "B", "none")), "{bad", "",
         json.dumps(_rec(3, 1, "C", "D", "error")), json.dumps(_rec(2, 2, "E", None, "skipped"))]
    )
    assert (malformed, total) == (1, 4)
    assert list(by_set) == [2, 1]
    assert [r["set_track_id"] for r in by_set[2]] == [1, 2]


# ── freshness guards ──────────────────────────────────────────────────────────


def test_freshness_guards(tmp_path):
    def seed(s, ids):
        from models import CatalogEntry

        entry = CatalogEntry(title="X", artist="Y", normalized_key="y|x")
        s.add(entry)
        s.flush()
        ids["comm"] = _add_set(s)
        ids["linked"] = _add_line(s, ids["comm"], 1, "Linked", "T", catalog_id=entry.id)
        ids["changed"] = _add_line(s, ids["comm"], 2, "Changed", "New title")
        ids["other"] = _add_set(s, tracklist_source="trackid")
        ids["source"] = _add_line(s, ids["other"], 1, "Src", "T")

    engine, url, ids = _db(tmp_path, seed)
    records = [
        _rec(99999, ids["comm"], "Gone", "T", "none"),
        _rec(ids["linked"], ids["comm"], "Linked", "T", "none"),
        _rec(ids["changed"], ids["comm"], "Changed", "Old title", "none"),
        _rec(ids["source"], ids["other"], "Src", "T", "none"),
        # a line that moved to another set is "missing" for the extracted set
        _rec(ids["source"], ids["comm"], "Src", "T", "none"),
    ]
    stats, _ = _import(url, records, apply=True)
    assert stats["stale_missing"] == 2
    assert stats["stale_linked"] == 1
    assert stats["stale_changed"] == 1
    assert stats["stale_source"] == 1
    assert stats["attempted_none"] == 0
    assert _line(engine, ids["changed"]) == (None, None)
    assert _line(engine, ids["source"]) == (None, None)


# ── outcomes ──────────────────────────────────────────────────────────────────


def test_deezer_link_and_completion(tmp_path):
    from models import CatalogEntry, DJSet
    from sqlalchemy.orm import Session
    from workers.tasks.sets import FLUX_PRIORITY

    engine, url, ids = _db(tmp_path, _seed_one)
    hit = _deezer_hit(111, "Glue", "Bicep", "GB0000000001")
    stats, sample = _import(url, [
        _rec(ids["bicep"], ids["set"], "Bicep", "Glue", "deezer", deezer_track=hit),
        _rec(ids["nobody"], ids["set"], "Nobody", "Nothing", "none"),
    ], apply=True)

    assert stats["linked_deezer"] == 1 and stats["created_entries"] == 1
    assert stats["attempted_none"] == 1
    assert stats["sets_completion_refreshed"] == 1
    with Session(engine) as s:
        entry = s.query(CatalogEntry).one()
        assert entry.deezer_id == "111"
        assert entry.enrich_priority == FLUX_PRIORITY
        assert s.get(DJSet, ids["set"]).completion_pct == pytest.approx(0.5)
    assert _line(engine, ids["bicep"]) == (entry.id, _naive(NOW))
    assert _line(engine, ids["nobody"]) == (None, _naive(NOW))
    assert len(sample) == 1 and "Bicep - Glue" in sample[0]


def test_beatport_link(tmp_path):
    from models import CatalogEntry
    from sqlalchemy.orm import Session

    def seed(s, ids):
        ids["set"] = _add_set(s)
        ids["line"] = _add_line(s, ids["set"], 1, "Artbat", "Aria (Omiki Remix)")

    engine, url, ids = _db(tmp_path, seed)
    payload = _bp_payload(999, "Aria", "Omiki Remix", ["Artbat", "Omiki"])
    stats, _ = _import(url, [
        _rec(ids["line"], ids["set"], "Artbat", "Aria (Omiki Remix)", "beatport",
             beatport_track=payload),
    ], apply=True)
    assert stats["linked_beatport"] == 1
    with Session(engine) as s:
        entry = s.query(CatalogEntry).one()
        assert entry.beatport_id == "999"
        assert entry.title == "Aria (Omiki Remix)"
    assert _line(engine, ids["line"])[0] == entry.id


def test_none_skipped_stamped_error_untouched(tmp_path):
    def seed(s, ids):
        ids["set"] = _add_set(s)
        ids["none"] = _add_line(s, ids["set"], 1, "Nope", "T")
        ids["skip"] = _add_line(s, ids["set"], 2, "Skip", "T")
        ids["err"] = _add_line(s, ids["set"], 3, "Down", "T")
        ids["old"] = _add_line(s, ids["set"], 4, "Old", "T",
                               attempted=NOW - datetime.timedelta(days=400))

    engine, url, ids = _db(tmp_path, seed)
    stats, _ = _import(url, [
        _rec(ids["none"], ids["set"], "Nope", "T", "none"),
        _rec(ids["skip"], ids["set"], "Skip", "T", "skipped"),
        _rec(ids["err"], ids["set"], "Down", "T", "error", error="deezer"),
        _rec(ids["old"], ids["set"], "Old", "T", "none"),
    ], apply=True)
    assert stats["attempted_none"] == 2 and stats["attempted_skipped"] == 1
    assert stats["errors_ignored"] == 1
    assert _line(engine, ids["none"]) == (None, _naive(NOW))
    assert _line(engine, ids["skip"]) == (None, _naive(NOW))
    assert _line(engine, ids["old"]) == (None, _naive(NOW))
    assert _line(engine, ids["err"]) == (None, None)


def test_isrc_blocked_is_stamped_not_linked(tmp_path, monkeypatch):
    from models import CatalogEntry
    from sqlalchemy.orm import Session

    monkeypatch.setenv("CATALOG_ISRC_BLOCKED_PREFIXES", "GXLE")

    def seed(s, ids):
        ids["set"] = _add_set(s)
        ids["line"] = _add_line(s, ids["set"], 1, "Farm", "Relax")

    engine, url, ids = _db(tmp_path, seed)
    stats, _ = _import(url, [
        _rec(ids["line"], ids["set"], "Farm", "Relax", "deezer",
             deezer_track=_deezer_hit(444, "Relax", "Farm", "GXLE00000001")),
    ], apply=True)
    assert stats["isrc_blocked"] == 1 and stats["linked_deezer"] == 0
    assert _line(engine, ids["line"]) == (None, _naive(NOW))
    with Session(engine) as s:
        assert s.query(CatalogEntry).count() == 0


def test_key_conflict_is_stamped_not_linked(tmp_path):
    """The hit's key belongs to ANOTHER recording (other ISRC, other artist):
    the line is stamped, not linked, and the foreign row is left untouched."""
    from models import CatalogEntry
    from sqlalchemy.orm import Session
    from utils import make_normalized_key

    def seed(s, ids):
        ids["set"] = _add_set(s)
        ids["line"] = _add_line(s, ids["set"], 1, "Farm", "Relax")
        s.add(CatalogEntry(title="Relax", artist="Someone Else",
                           normalized_key=make_normalized_key("Relax", "Farm"),
                           isrc="USOTHER00001"))

    engine, url, ids = _db(tmp_path, seed)
    stats, _ = _import(url, [
        _rec(ids["line"], ids["set"], "Farm", "Relax", "deezer",
             deezer_track=_deezer_hit(444, "Relax", "Farm", "GBNEW0000001")),
    ], apply=True)
    assert stats["key_conflicts"] == 1 and stats["linked_deezer"] == 0
    assert _line(engine, ids["line"]) == (None, _naive(NOW))
    with Session(engine) as s:
        assert s.query(CatalogEntry).count() == 1


# ── dry-run / idempotence ─────────────────────────────────────────────────────


@pytest.fixture
def upload_spy(monkeypatch):
    from services.image_service import ImageService

    calls = []

    def _spy(*args, **kwargs):
        calls.append(args)
        return False

    monkeypatch.setattr(ImageService, "upload_from_url", staticmethod(_spy))
    return calls


def _records_with_cover(ids):
    hit = _deezer_hit(111, "Glue", "Bicep", "GB0000000001",
                      album={"cover_medium": "https://cdn.example/cover.jpg"})
    return [
        _rec(ids["bicep"], ids["set"], "Bicep", "Glue", "deezer", deezer_track=hit),
        _rec(ids["nobody"], ids["set"], "Nobody", "Nothing", "none"),
    ]


def test_dry_run_writes_nothing_and_uploads_nothing(tmp_path, upload_spy):
    from models import CatalogEntry, DJSet
    from services.image_service import ImageService
    from sqlalchemy.orm import Session

    engine, url, ids = _db(tmp_path, _seed_one)
    stats, sample = _import(url, _records_with_cover(ids), apply=False)

    # counters are real (the write code ran) …
    assert stats["linked_deezer"] == 1 and stats["attempted_none"] == 1
    assert len(sample) == 1
    # … but nothing was committed and the cover upload was neutralised
    assert upload_spy == []
    assert _line(engine, ids["bicep"]) == (None, None)
    assert _line(engine, ids["nobody"]) == (None, None)
    with Session(engine) as s:
        assert s.query(CatalogEntry).count() == 0
        assert s.get(DJSet, ids["set"]).completion_pct is None
    # the original method is restored after the dry-run
    ImageService.upload_from_url("u", "b", "k")
    assert len(upload_spy) == 1


def test_apply_uploads_then_rerun_is_idempotent(tmp_path, upload_spy):
    from models import CatalogEntry
    from sqlalchemy.orm import Session

    engine, url, ids = _db(tmp_path, _seed_one)
    records = _records_with_cover(ids)
    first, _ = _import(url, records, apply=True)
    assert first["linked_deezer"] == 1
    assert upload_spy, "apply must reach the real cover upload"
    before = (_line(engine, ids["bicep"]), _line(engine, ids["nobody"]))

    later = NOW + datetime.timedelta(days=1)
    second, sample = _import(url, records, apply=True, now=later)
    writes = ("linked_deezer", "linked_beatport", "attempted_none",
              "attempted_skipped", "isrc_blocked", "created_entries",
              "sets_completion_refreshed")
    assert all(second[k] == 0 for k in writes)
    assert second["stale_linked"] == 1 and second["already_attempted"] == 1
    assert sample == []
    assert (_line(engine, ids["bicep"]), _line(engine, ids["nobody"])) == before
    with Session(engine) as s:
        assert s.query(CatalogEntry).count() == 1


# ── virtual parent ────────────────────────────────────────────────────────────


def test_virtual_parent_is_rematerialized(tmp_path):
    from models import SetTrack
    from sqlalchemy.orm import Session

    def seed(s, ids):
        ids["parent"] = _add_set(s, is_virtual=True, tracklist_source=None,
                                 title="Parent")
        ids["child"] = _add_set(s, parent_set_id=ids["parent"])
        ids["line"] = _add_line(s, ids["child"], 1, "Bicep", "Glue")

    engine, url, ids = _db(tmp_path, seed)
    stats, _ = _import(url, [
        _rec(ids["line"], ids["child"], "Bicep", "Glue", "deezer",
             deezer_track=_deezer_hit(111, "Glue", "Bicep", "GB0000000001")),
    ], apply=True)
    assert stats["linked_deezer"] == 1
    assert stats["parents_rematerialized"] == 1 and stats["parent_errors"] == 0
    with Session(engine) as s:
        child_line = s.get(SetTrack, ids["line"])
        parent_lines = s.query(SetTrack).filter_by(set_id=ids["parent"]).all()
        assert [t.catalog_id for t in parent_lines] == [child_line.catalog_id]
