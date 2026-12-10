"""C14.c L3 — resolve_set_tracks never touches community tracklist lines.

Drives the REAL ``workers.tasks.sets._resolve_once`` against a SQLite engine:
community (YouTube) lines are text-only until Deezer/Beatport confirm them, so
the validation-free resolution pass must neither link them nor create catalog
rows. celery/redis/requests are mocked so the module imports outside Docker
(same preamble as test_resolve_set_tracks_priority.py).
"""

import os
import sys
from unittest.mock import MagicMock

from sqlalchemy import func, select
from sqlalchemy.orm import Session

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

_MOCK_MODULES = [
    "celery", "celery.schedules", "celery.signals", "celery._state",
    "redis", "redis.exceptions",
    "requests",
    "workers.celery_app",
]
for _mod in _MOCK_MODULES:
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()


def _task_decorator(*args, **kwargs):
    def decorator(fn):
        fn.name = kwargs.get("name", fn.__name__)
        fn.delay = MagicMock()
        fn.s = MagicMock()
        return fn
    if args and callable(args[0]):
        return _task_decorator()(args[0])
    return decorator


_celery_mock = MagicMock()
_celery_mock.task.side_effect = _task_decorator
sys.modules["workers.celery_app"] = MagicMock(celery_app=_celery_mock)

from models import CatalogEntry, DJSet, SetTrack  # noqa: E402
from utils import make_normalized_key  # noqa: E402
from workers.tasks import sets as sets_mod  # noqa: E402


def _seed(engine, tracklist_source):
    with Session(engine) as s:
        dj = DJSet(source="youtube", title="Set", tracklist_source=tracklist_source)
        s.add(dj)
        s.flush()
        s.add(SetTrack(set_id=dj.id, position=1, raw_title="Cola", raw_artist="CamelPhat"))
        s.commit()
        return dj.id


def test_community_line_is_not_linked_nor_created(sync_engine):
    _seed(sync_engine, "community")

    assert sets_mod._resolve_once(sync_engine) == 0

    with Session(sync_engine) as s:
        assert s.execute(select(SetTrack.catalog_id)).scalar_one() is None
        assert s.execute(select(func.count(CatalogEntry.id))).scalar_one() == 0


def test_community_line_not_linked_even_when_catalog_row_exists(sync_engine):
    with Session(sync_engine) as s:
        s.add(CatalogEntry(
            title="Cola", artist="CamelPhat",
            normalized_key=make_normalized_key("Cola", "CamelPhat"),
        ))
        s.commit()
    _seed(sync_engine, "community")

    assert sets_mod._resolve_once(sync_engine) == 0
    with Session(sync_engine) as s:
        assert s.execute(select(SetTrack.catalog_id)).scalar_one() is None


def test_null_tracklist_source_still_resolved(sync_engine):
    with Session(sync_engine) as s:
        cat = CatalogEntry(
            title="Cola", artist="CamelPhat",
            normalized_key=make_normalized_key("Cola", "CamelPhat"),
        )
        s.add(cat)
        s.commit()
        cat_id = cat.id
    _seed(sync_engine, None)

    assert sets_mod._resolve_once(sync_engine) == 1
    with Session(sync_engine) as s:
        assert s.execute(select(SetTrack.catalog_id)).scalar_one() == cat_id


def test_null_tracklist_source_creates_missing_catalog_row(sync_engine):
    _seed(sync_engine, None)

    assert sets_mod._resolve_once(sync_engine) == 1
    with Session(sync_engine) as s:
        assert s.execute(select(func.count(CatalogEntry.id))).scalar_one() == 1
        assert s.execute(select(SetTrack.catalog_id)).scalar_one() is not None


def test_new_columns_exist_and_nullable():
    sets_cols = DJSet.__table__.c
    assert sets_cols.tracklist_source.nullable is True
    assert sets_cols.tracklist_source.type.length == 20
    assert sets_cols.tracklist_checked_at.nullable is True
    assert SetTrack.__table__.c.match_attempted_at.nullable is True


def test_new_columns_round_trip(sync_session):
    s = sync_session
    dj = DJSet(source="youtube", title="Set")
    s.add(dj)
    s.flush()
    st = SetTrack(set_id=dj.id, position=1, raw_title="X")
    s.add(st)
    s.commit()
    assert dj.tracklist_source is None
    assert dj.tracklist_checked_at is None
    assert st.match_attempted_at is None
