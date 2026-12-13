"""C16 L8 — dominant genre family of sets and artists (workers/genre_dominance.py)
and the nightly task ``recompute_genre_families`` (workers/tasks/genres.py).

Pure decision (majority, threshold, minimum, ties, empty counts), then the two
recomputes on a file SQLite engine (masked / unclassified tracks ignored, a track
counted once, moves to NULL, no UPDATE when nothing changes, DJ fallback rules),
then the task (lock held → skip, stats + crawl_logs row, soft time limit). Beat /
Sentry Cron coherence is checked by test_e3_observability.
"""

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

for _mod in ("celery", "celery.schedules", "celery.signals", "celery._state"):
    sys.modules.setdefault(_mod, MagicMock())

from database import Base  # noqa: E402
from models import (  # noqa: E402
    Artist,
    CatalogArtist,
    CatalogEntry,
    CrawlLog,
    DJSet,
    SetArtist,
    SetTrack,
)
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from workers.genre_dominance import (  # noqa: E402
    dominant_family,
    read_thresholds,
    recompute_artist_families,
    recompute_set_families,
)

from tests.worker.test_classify_new_genres_task import (  # noqa: E402
    _celery_app_mod,
    _FakeRedis,
    _SoftLimit,
)

KW = dict(min_share=0.5, min_tracks=3)


# ── pure decision ─────────────────────────────────────────────────────────────


class TestDominantFamily:
    def test_majority(self):
        assert dominant_family({"house": 3, "techno": 1}, **KW) == "house"

    def test_exact_threshold_is_kept(self):
        assert dominant_family({"house": 2, "techno": 1, "bass": 1}, **KW) == "house"

    def test_below_share(self):
        assert dominant_family({"house": 2, "techno": 2, "bass": 1}, **KW) is None

    def test_too_few_tracks(self):
        assert dominant_family({"house": 2}, **KW) is None
        assert dominant_family({"house": 1}, min_share=0.5, min_tracks=1) == "house"

    def test_tie_follows_family_order(self):
        assert dominant_family({"techno": 2, "house": 2}, **KW) == "house"

    def test_tie_with_other_never_hides(self):
        assert dominant_family({"other": 3, "trance": 3}, **KW) == "trance"

    def test_majority_other(self):
        assert dominant_family({"other": 4, "house": 1}, **KW) == "other"

    def test_unknown_family_ranks_after_known(self):
        assert dominant_family({"zzz_new": 2, "other": 2}, **KW) == "other"

    def test_empty_and_degenerate_counts(self):
        assert dominant_family({}, **KW) is None
        assert dominant_family(None, **KW) is None
        assert dominant_family({"house": 0, None: 5}, **KW) is None


class TestThresholds:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("GENRE_FAMILY_MIN_SHARE", raising=False)
        monkeypatch.delenv("GENRE_FAMILY_MIN_TRACKS", raising=False)
        assert read_thresholds() == (0.5, 3)

    def test_env_read_each_call(self, monkeypatch):
        monkeypatch.setenv("GENRE_FAMILY_MIN_SHARE", "0.6")
        monkeypatch.setenv("GENRE_FAMILY_MIN_TRACKS", "5")
        assert read_thresholds() == (0.6, 5)

    @pytest.mark.parametrize("share,tracks", [("abc", "x"), ("0", "0"), ("1.5", "-2")])
    def test_unreadable_falls_back(self, monkeypatch, share, tracks):
        monkeypatch.setenv("GENRE_FAMILY_MIN_SHARE", share)
        monkeypatch.setenv("GENRE_FAMILY_MIN_TRACKS", tracks)
        assert read_thresholds() == (0.5, 3)


# ── recomputes on SQLite ──────────────────────────────────────────────────────


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.delenv("GENRE_FAMILY_MIN_SHARE", raising=False)
    monkeypatch.delenv("GENRE_FAMILY_MIN_TRACKS", raising=False)
    eng = create_engine(f"sqlite:///{tmp_path / 'dominance.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


class _Seeder:
    def __init__(self, session):
        self.s = session
        self.n = 0

    def track(self, family=None, hidden=None):
        self.n += 1
        c = CatalogEntry(
            title=f"t{self.n}", artist="a", normalized_key=f"t|{self.n}",
            genre_family=family, hidden_reason=hidden,
        )
        self.s.add(c)
        self.s.flush()
        return c.id

    def set(self, catalog_ids, **kw):
        kw.setdefault("source", "trackid")
        self.n += 1
        dj_set = DJSet(title=f"s{self.n}", **kw)
        self.s.add(dj_set)
        self.s.flush()
        for pos, cid in enumerate(catalog_ids):
            self.s.add(SetTrack(set_id=dj_set.id, catalog_id=cid, position=pos))
        self.s.flush()
        return dj_set.id

    def artist(self, catalog_ids=(), **kw):
        self.n += 1
        a = Artist(name=f"A{self.n}", normalized_name=f"a{self.n}", **kw)
        self.s.add(a)
        self.s.flush()
        for cid in catalog_ids:
            self.s.add(CatalogArtist(catalog_id=cid, artist_id=a.id))
        self.s.flush()
        return a.id

    def dj(self, artist_id, set_id, role="dj"):
        self.s.add(SetArtist(set_id=set_id, artist_id=artist_id, role=role))
        self.s.flush()


def _families(engine, model, ids):
    with Session(engine) as s:
        rows = s.execute(
            select(model.id, model.genre_family).where(model.id.in_(ids))
        ).all()
    return {r.id: r.genre_family for r in rows}


def _count_updates(engine, table):
    seen = []

    def _listen(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith(f"UPDATE {table.upper()}"):
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", _listen)
    return seen, lambda: event.remove(engine, "before_cursor_execute", _listen)


class TestRecomputeSets:
    def test_rule_masked_unclassified_and_duplicates(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            h1, h2, t1 = sd.track("house"), sd.track("house"), sd.track("techno")
            masked = [sd.track("techno", hidden="farm_fort") for _ in range(3)]
            unclassified = [sd.track() for _ in range(5)]
            # house 2 / techno 1 classified visible → house (masked + NULL ignored)
            s_house = sd.set([h1, h2, t1, *masked, *unclassified])
            # h1 counted ONCE although present twice → only 2 classified → NULL
            s_dup = sd.set([h1, h1, t1])
            s_empty = sd.set([])
            s_other = sd.set([sd.track("other") for _ in range(3)])
            s.commit()

        with Session(engine) as s:
            stats = recompute_set_families(s)
            s.commit()

        fam = _families(engine, DJSet, [s_house, s_dup, s_empty, s_other])
        assert fam == {s_house: "house", s_dup: None, s_empty: None, s_other: "other"}
        assert stats["evaluated"] == 3  # sets with ≥1 visible classified track
        assert stats["by_family"] == {"house": 1, "other": 1}
        assert stats["null"] == 1
        assert stats["changed"] == 2

    def test_all_sets_including_children_and_virtual_parents(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            ids = [sd.track("bass") for _ in range(3)]
            parent = sd.set(ids, source="virtual", is_virtual=True)
            child = sd.set(ids, parent_set_id=parent)
            bad = sd.set(ids, unreliable=True)
            s.commit()
        with Session(engine) as s:
            recompute_set_families(s)
            s.commit()
        assert set(_families(engine, DJSet, [parent, child, bad]).values()) == {"bass"}

    def test_move_to_null_and_no_update_when_unchanged(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            ids = [sd.track("techno") for _ in range(3)]
            kept = sd.set(ids)
            stale = sd.set([], genre_family="house")  # lost its tracks
            s.commit()
        with Session(engine) as s:
            stats = recompute_set_families(s)
            s.commit()
        assert _families(engine, DJSet, [kept, stale]) == {kept: "techno", stale: None}
        assert stats["changed"] == 2

        seen, stop = _count_updates(engine, "sets")
        try:
            with Session(engine) as s:
                stats = recompute_set_families(s)
                s.commit()
        finally:
            stop()
        assert stats["changed"] == 0
        assert seen == []

    def test_threshold_env(self, engine, monkeypatch):
        with Session(engine) as s:
            sd = _Seeder(s)
            sid = sd.set([sd.track("house"), sd.track("house"), sd.track("techno")])
            s.commit()
        monkeypatch.setenv("GENRE_FAMILY_MIN_SHARE", "0.7")
        with Session(engine) as s:
            recompute_set_families(s)
            s.commit()
        assert _families(engine, DJSet, [sid]) == {sid: None}


class TestRecomputeArtists:
    def test_own_tracks_win_when_enough(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            own = [sd.track("house") for _ in range(3)]
            aid = sd.artist(own)
            # a DJ set full of techno is ignored: the artist has ≥ 3 own tracks
            sd.dj(aid, sd.set([sd.track("techno") for _ in range(5)]))
            s.commit()
        with Session(engine) as s:
            stats = recompute_artist_families(s)
            s.commit()
        assert _families(engine, Artist, [aid]) == {aid: "house"}
        assert stats["fallback_dj"] == 0

    def test_dj_fallback_under_threshold(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            t = [sd.track("trance") for _ in range(3)]
            masked = sd.track("house", hidden="farm_fort")
            aid = sd.artist([sd.track("house"), masked])  # 1 visible own track
            sd.dj(aid, sd.set(t[:2]))
            sd.dj(aid, sd.set([t[1], t[2]]))  # t[1] counted once per artist
            s.commit()
        with Session(engine) as s:
            stats = recompute_artist_families(s)
            s.commit()
        assert _families(engine, Artist, [aid]) == {aid: "trance"}
        assert stats["fallback_dj"] == 1

    def test_fallback_ignores_children_unreliable_and_non_dj(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            root = sd.set([])
            a_child = sd.artist()
            sd.dj(a_child, sd.set([sd.track("bass") for _ in range(3)],
                                  parent_set_id=root))
            a_bad = sd.artist()
            sd.dj(a_bad, sd.set([sd.track("bass") for _ in range(3)], unreliable=True))
            a_role = sd.artist()
            sd.dj(a_role, sd.set([sd.track("bass") for _ in range(3)]), role="host")
            # a virtual parent IS a root: its own (rebuilt) tracklist counts
            a_virtual = sd.artist()
            sd.dj(a_virtual, sd.set([sd.track("hard") for _ in range(3)],
                                    source="virtual", is_virtual=True))
            s.commit()
        with Session(engine) as s:
            recompute_artist_families(s)
            s.commit()
        fam = _families(engine, Artist, [a_child, a_bad, a_role, a_virtual])
        assert fam == {a_child: None, a_bad: None, a_role: None, a_virtual: "hard"}

    def test_hidden_artist_computed_and_move_to_null(self, engine):
        with Session(engine) as s:
            sd = _Seeder(s)
            hidden = sd.artist([sd.track("other") for _ in range(3)],
                               hidden_reason="farm_fort")
            stale = sd.artist(genre_family="techno")
            s.commit()
        with Session(engine) as s:
            stats = recompute_artist_families(s)
            s.commit()
        assert _families(engine, Artist, [hidden, stale]) == {
            hidden: "other", stale: None
        }
        assert stats["changed"] == 2

        seen, stop = _count_updates(engine, "artists")
        try:
            with Session(engine) as s:
                assert recompute_artist_families(s)["changed"] == 0
                s.commit()
        finally:
            stop()
        assert seen == []


# ── task ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def env(engine, monkeypatch):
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

    monkeypatch.setattr(workers_db, "get_engine", lambda: engine)
    import workers.tasks.genres as mod

    return SimpleNamespace(mod=mod, engine=engine, redis=fake_redis)


@pytest.fixture
def fake_self():
    t = MagicMock()
    t.request.id = "task-families"
    t.request.hostname = "celery@worker"
    return t


def _logs(engine):
    with Session(engine) as s:
        return s.execute(select(CrawlLog)).scalars().all()


def test_task_declaration(env):
    t = env.mod.recompute_genre_families
    assert t.name == "workers.tasks.recompute_genre_families"
    assert t.autoretry_for == ()
    assert t.soft_time_limit == env.mod.GENRE_FAMILIES_SOFT_TIME_LIMIT
    assert env.mod.GENRE_FAMILIES_LOCK_TTL > t.time_limit > t.soft_time_limit


def test_lock_held_skips(env, fake_self):
    env.redis.store[env.mod.GENRE_FAMILIES_LOCK_KEY] = "other-task"
    result = env.mod.recompute_genre_families(fake_self)
    assert result == {"skipped": "already_running", "holder": "other-task"}
    assert _logs(env.engine) == []
    assert env.redis.store[env.mod.GENRE_FAMILIES_LOCK_KEY] == "other-task"


def test_nominal_run(env, fake_self):
    with Session(env.engine) as s:
        sd = _Seeder(s)
        ids = [sd.track("techno") for _ in range(3)]
        sid = sd.set(ids)
        aid = sd.artist(ids)
        s.commit()

    result = env.mod.recompute_genre_families(fake_self)

    assert result["sets"]["changed"] == 1 and result["artists"]["changed"] == 1
    assert result["soft_limit_hit"] is False
    assert _families(env.engine, DJSet, [sid]) == {sid: "techno"}
    assert _families(env.engine, Artist, [aid]) == {aid: "techno"}
    (log,) = _logs(env.engine)
    assert log.status == "success" and log.task_type == "genre_families"
    assert log.stats["sets"]["by_family"] == {"techno": 1}
    assert env.mod.GENRE_FAMILIES_LOCK_KEY not in env.redis.store  # released


def test_soft_limit_keeps_committed_sets_pass(env, fake_self, monkeypatch):
    with Session(env.engine) as s:
        sd = _Seeder(s)
        ids = [sd.track("house") for _ in range(3)]
        sid = sd.set(ids)
        aid = sd.artist(ids)
        s.commit()

    import workers.genre_dominance as gd

    def _boom(session):
        raise _SoftLimit()

    monkeypatch.setattr(gd, "recompute_artist_families", _boom)
    result = env.mod.recompute_genre_families(fake_self)

    assert result["soft_limit_hit"] is True
    assert result["sets"]["changed"] == 1 and result["artists"] is None
    assert _families(env.engine, DJSet, [sid]) == {sid: "house"}
    assert _families(env.engine, Artist, [aid]) == {aid: None}
    (log,) = _logs(env.engine)
    assert log.status == "success"
    assert env.mod.GENRE_FAMILIES_LOCK_KEY not in env.redis.store
