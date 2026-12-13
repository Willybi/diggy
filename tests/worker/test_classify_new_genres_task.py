"""C16 L7 — nightly task ``classify_new_genres`` (workers/tasks/genres.py).

Drives the REAL task (celery mocked, same harness as test_snapshot_backlogs) on a
file SQLite engine (the KNN is None there) with a hand-written model: missing model
→ no-op success; lock already held → skip; nominal run (work list, budget, batches,
crawl_logs row); a run mostly in error → ``degraded``; deadline / shutdown → clean
exit; soft time limit → partial stats kept. Beat / Sentry Cron coherence is checked
by test_e3_observability.
"""

import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

for _mod in ("celery", "celery.schedules", "celery.signals", "celery._state"):
    sys.modules.setdefault(_mod, MagicMock())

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
_celery_app_mod = MagicMock(celery_app=_celery_mock, REDIS_URL="redis://test")

from database import Base  # noqa: E402
from models import CatalogEntry, CrawlLog  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from tests.worker.test_genre_classify import make_model  # noqa: E402


class _SoftLimit(Exception):
    pass


class _FakeRedis:
    def __init__(self):
        self.store = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def get(self, key):
        return self.store.get(key)

    def delete(self, key):
        self.store.pop(key, None)

    def exists(self, key):
        return key in self.store


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'genres.db'}")
    Base.metadata.create_all(engine)

    monkeypatch.setitem(sys.modules, "workers.celery_app", _celery_app_mod)
    exc_mod = MagicMock()
    exc_mod.SoftTimeLimitExceeded = _SoftLimit
    monkeypatch.setitem(sys.modules, "celery.exceptions", exc_mod)
    fake_redis = _FakeRedis()
    monkeypatch.setitem(
        sys.modules, "redis", SimpleNamespace(from_url=lambda *a, **k: fake_redis)
    )
    for m in [k for k in sys.modules if k.startswith("workers.tasks")]:
        monkeypatch.delitem(sys.modules, m)

    import workers.db as workers_db
    import workers.genre_classifier as gclf
    import workers.shutdown as shutdown

    monkeypatch.setattr(workers_db, "get_engine", lambda: engine)
    model = make_model()
    monkeypatch.setattr(gclf, "load_model", lambda path=None: model)
    stop = {"shutdown": False}
    monkeypatch.setattr(
        shutdown, "make_shutdown_check", lambda *a, **k: (lambda: stop["shutdown"])
    )
    for var in ("GENRE_CLASSIFY_NIGHTLY_BUDGET", "GENRE_CLASSIFY_BATCH",
                "GENRE_MODEL_RETRY_DAYS", "GENRE_MODEL_BINARY_MIN",
                "GENRE_MODEL_FINE_MIN", "GENRE_MODEL_FAMILY_MIN",
                "DRAIN_DEGRADED_ERROR_RATIO", "DRAIN_DEGRADED_MIN_TOTAL"):
        monkeypatch.delenv(var, raising=False)

    import workers.tasks.genres as mod

    yield SimpleNamespace(
        mod=mod, engine=engine, redis=fake_redis, stop=stop, gclf=gclf
    )
    engine.dispose()


@pytest.fixture
def fake_self():
    t = MagicMock()
    t.request.id = "task-genres"
    t.request.hostname = "celery@worker"
    return t


def _seed(engine, n_fresh=0, n_retry=0, **extra):
    now = datetime.now(timezone.utc)
    ids = {"fresh": [], "retry": [], "other": []}
    with Session(engine) as s:
        for i in range(n_fresh):
            c = CatalogEntry(title=f"f{i}", artist="a", normalized_key=f"f|{i}")
            s.add(c)
            s.flush()
            ids["fresh"].append(c.id)
        for i in range(n_retry):
            c = CatalogEntry(title=f"r{i}", artist="a", normalized_key=f"r|{i}",
                             genre_model_at=now - timedelta(days=60 + i))
            s.add(c)
            s.flush()
            ids["retry"].append(c.id)
        for i, kw in enumerate(extra.get("others", [])):
            c = CatalogEntry(title=f"o{i}", artist="a", normalized_key=f"o|{i}", **kw)
            s.add(c)
            s.flush()
            ids["other"].append(c.id)
        s.commit()
    return ids


def _log(engine):
    with Session(engine) as s:
        return s.execute(select(CrawlLog)).scalars().all()


def _stamps(engine, ids):
    with Session(engine) as s:
        rows = s.execute(
            select(CatalogEntry.id, CatalogEntry.genre_model_at, CatalogEntry.genre_source)
            .where(CatalogEntry.id.in_(ids))
        ).all()
    return {r.id: (r.genre_model_at, r.genre_source) for r in rows}


def test_task_declaration(env):
    t = env.mod.classify_new_genres
    assert t.name == "workers.tasks.classify_new_genres"
    assert t.autoretry_for == ()
    assert t.soft_time_limit == env.mod.CLASSIFY_GENRES_SOFT_TIME_LIMIT
    assert env.mod.CLASSIFY_GENRES_LOCK_TTL > t.time_limit > t.soft_time_limit


def test_model_missing_is_noop_success(env, fake_self, monkeypatch):
    ids = _seed(env.engine, n_fresh=3)
    monkeypatch.setattr(env.gclf, "load_model", lambda path=None: None)

    result = env.mod.classify_new_genres(fake_self)

    assert result["model_missing"] == 1 and result["total"] == 0
    (log,) = _log(env.engine)
    assert log.status == "success" and log.task_type == "classify_genres"
    assert all(v[0] is None for v in _stamps(env.engine, ids["fresh"]).values())
    assert env.mod.CLASSIFY_GENRES_LOCK_KEY not in env.redis.store  # released


def test_lock_held_skips(env, fake_self):
    env.redis.store[env.mod.CLASSIFY_GENRES_LOCK_KEY] = "other-task"
    result = env.mod.classify_new_genres(fake_self)
    assert result == {"skipped": "already_running", "holder": "other-task"}
    assert _log(env.engine) == []
    assert env.redis.store[env.mod.CLASSIFY_GENRES_LOCK_KEY] == "other-task"


def test_nominal_run(env, fake_self, monkeypatch):
    monkeypatch.setenv("GENRE_CLASSIFY_NIGHTLY_BUDGET", "4")
    monkeypatch.setenv("GENRE_CLASSIFY_BATCH", "2")
    ids = _seed(
        env.engine, n_fresh=3, n_retry=2,
        others=[
            dict(genre_source="beatport", genre_family="house"),
            dict(genre_source="admin", genre_family="house"),
            dict(hidden_reason="farm_fort"),
        ],
    )

    result = env.mod.classify_new_genres(fake_self)

    # budget 4 = 3 fresh + the OLDEST retry only, in 2 batches
    assert result["total"] == 4 and result["fresh"] == 3 and result["retry"] == 1
    assert result["batches"] == 2 and result["batches_failed"] == 0
    assert result["evaluated"] == 4 and result["evaluated_retry"] == 1
    assert result["deadline_hit"] is False and result["shutdown_hit"] is False
    stamps = _stamps(env.engine, ids["fresh"] + ids["retry"] + ids["other"])
    assert all(stamps[i][1] == "model" for i in ids["fresh"])
    oldest_retry = ids["retry"][-1]  # seeded 61 days ago
    assert stamps[oldest_retry][1] == "model"
    assert stamps[ids["retry"][0]][1] is None  # beyond the budget
    assert all(stamps[i][0] is None for i in ids["other"])  # never touched
    (log,) = _log(env.engine)
    assert log.status == "success"
    assert log.stats["evaluated"] == 4
    assert isinstance(log.stats["electronic_by_family"], dict)
    assert env.mod.CLASSIFY_GENRES_LOCK_KEY not in env.redis.store


def test_budget_kwarg_bounds_the_run(env, fake_self):
    _seed(env.engine, n_fresh=5)
    result = env.mod.classify_new_genres(fake_self, budget=2)
    assert result["total"] == 2


def test_failing_batches_mark_degraded(env, fake_self, monkeypatch):
    monkeypatch.setenv("GENRE_CLASSIFY_BATCH", "10")
    monkeypatch.setenv("DRAIN_DEGRADED_MIN_TOTAL", "5")
    _seed(env.engine, n_fresh=10)
    import workers.genre_classify as gcl

    def boom(*a, **k):
        raise RuntimeError("signals broken")

    monkeypatch.setattr(gcl, "classify_tracks", boom)
    result = env.mod.classify_new_genres(fake_self)

    assert result["batches_failed"] == 1 and result["errors"] == 10
    (log,) = _log(env.engine)
    assert log.status == "degraded"


def test_shutdown_flag_exits_cleanly(env, fake_self):
    ids = _seed(env.engine, n_fresh=3)
    env.stop["shutdown"] = True
    result = env.mod.classify_new_genres(fake_self)
    assert result["shutdown_hit"] is True and result["batches"] == 0
    assert all(v[0] is None for v in _stamps(env.engine, ids["fresh"]).values())
    assert _log(env.engine)[0].status == "success"


def test_deadline_exits_cleanly(env, fake_self, monkeypatch):
    monkeypatch.setenv("GENRE_CLASSIFY_BATCH", "1")
    _seed(env.engine, n_fresh=3)

    class _Clock:
        def __init__(self):
            self.values = [0.0, 0.0]  # deadline computation, 1st batch check

        def monotonic(self):
            return self.values.pop(0) if self.values else 1e9

    monkeypatch.setattr(env.mod, "time", _Clock())
    result = env.mod.classify_new_genres(fake_self)
    assert result["deadline_hit"] is True and result["batches"] == 1


def test_soft_time_limit_keeps_partial(env, fake_self, monkeypatch):
    monkeypatch.setenv("GENRE_CLASSIFY_BATCH", "1")
    ids = _seed(env.engine, n_fresh=3)
    import workers.genre_classify as gcl

    real = gcl.classify_tracks
    calls = []

    def soft_on_second(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise _SoftLimit()
        return real(*a, **k)

    monkeypatch.setattr(gcl, "classify_tracks", soft_on_second)
    result = env.mod.classify_new_genres(fake_self)

    assert result["soft_limit_hit"] is True and result["evaluated"] == 1
    stamped = [i for i, v in _stamps(env.engine, ids["fresh"]).items() if v[0]]
    assert stamped == [max(ids["fresh"])]  # newest first, committed before the limit
    assert _log(env.engine)[0].status == "success"
    assert env.mod.CLASSIFY_GENRES_LOCK_KEY not in env.redis.store
