"""C16 L7 — nightly genre classification core (workers/genre_classify + authority).

* ``clear_genre``: the single erase gate (own source only, never forced, idempotent);
* ``classify_tracks(restamp=…)``: the ``genre_model_at`` pass marker;
* ``select_classify_worklist``: never-evaluated newest first, then unclassified
  retries past the delay only, never a beatport / admin / masked row;
* ``run_classify_batches``: budget split in batches, one commit per batch, a failing
  batch rolled back without stopping the run, clean stop on deadline / shutdown;
* ``genre_signals._raise_ef_search``: ``SET LOCAL hnsw.ef_search`` on PG only.

The model is the hand-written one of ``test_genre_classify`` (on SQLite the KNN is
None → every track decides « electronic, family only »).
"""

import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from models import CatalogEntry  # noqa: E402
from sqlalchemy import select  # noqa: E402
from workers import genre_classify as gcl  # noqa: E402
from workers import genre_signals  # noqa: E402
from workers.genre_authority import GENRE_FIELDS, clear_genre  # noqa: E402

from tests.worker.test_genre_classify import (  # noqa: E402
    FINE,
    MIXED,
    make_model,
    track,
)

NOW = datetime(2026, 12, 12, 6, 15, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_threshold_env(monkeypatch):
    for env in ("GENRE_MODEL_BINARY_MIN", "GENRE_MODEL_FINE_MIN", "GENRE_MODEL_FAMILY_MIN"):
        monkeypatch.delenv(env, raising=False)


def _block(**kw):
    base = {f: None for f in GENRE_FIELDS}
    base["genre_forced"] = False
    base.update(kw)
    return SimpleNamespace(**base)


def _naive(dt):
    """SQLite drops tzinfo on read-back."""
    return None if dt is None else dt.replace(tzinfo=None)


# ── clear_genre ──────────────────────────────────────────────────────────────


class TestClearGenre:
    def test_clears_own_source(self):
        e = _block(genre_id=10, genre_family="house", genre_source="model",
                   genre_confidence=0.9, genre_set_at=NOW)
        assert clear_genre(e, source="model", now=NOW) is True
        assert all(getattr(e, f) is None for f in GENRE_FIELDS if f != "genre_forced")
        assert e.genre_forced is False

    def test_other_source_untouched(self):
        for src in ("beatport", "admin"):
            e = _block(genre_id=10, genre_family="house", genre_source=src)
            assert clear_genre(e, source="model") is False
            assert e.genre_source == src and e.genre_id == 10

    def test_forced_never_cleared(self):
        e = _block(genre_id=10, genre_family="house", genre_source="admin",
                   genre_forced=True)
        assert clear_genre(e, source="admin") is False
        assert e.genre_forced is True and e.genre_id == 10

    def test_idempotent(self):
        e = _block(genre_family="house", genre_source="model")
        assert clear_genre(e, source="model") is True
        assert clear_genre(e, source="model") is False

    def test_empty_block_unchanged(self):
        assert clear_genre(_block(), source="model") is False

    def test_unknown_source_rejected(self):
        with pytest.raises(ValueError):
            clear_genre(_block(), source="llm")


# ── genre_model_at / restamp ─────────────────────────────────────────────────


class TestRestamp:
    def test_stamped_when_null(self, sync_session):
        c = track(sync_session)
        stats, _ = gcl.classify_tracks(sync_session, [c.id], make_model(), now=NOW)
        assert c.genre_model_at == NOW and stats["stamped"] == 1

    def test_kept_when_set_and_restamp_false(self, sync_session):
        old = NOW - timedelta(days=40)
        c = track(sync_session, genre_model_at=old)
        stats, _ = gcl.classify_tracks(sync_session, [c.id], make_model(), now=NOW)
        assert _naive(c.genre_model_at) == _naive(old) and stats["stamped"] == 0

    def test_always_with_restamp(self, sync_session):
        c = track(sync_session, genre_model_at=NOW - timedelta(days=40))
        stats, _ = gcl.classify_tracks(
            sync_session, [c.id], make_model(), now=NOW, restamp=True
        )
        assert c.genre_model_at == NOW and stats["stamped"] == 1

    def test_stamped_whatever_the_outcome(self, sync_session):
        # unclassified (mixed votes) is an evaluation too
        c = track(sync_session)
        gcl.classify_tracks(sync_session, [c.id], make_model(), knn_by_id={c.id: MIXED},
                            now=NOW)
        assert c.genre_source is None and c.genre_model_at == NOW

    def test_skipped_and_deferred_not_stamped(self, sync_session):
        s = sync_session
        bp = track(s, genre_source="beatport", genre_family="house")
        hid = track(s, hidden_reason="farm_fort")
        a, b = track(s), track(s)
        stats, _ = gcl.classify_tracks(
            s, [bp.id, hid.id, a.id, b.id], make_model(),
            knn_by_id={a.id: FINE, b.id: FINE}, now=NOW, max_writes=1,
        )
        assert bp.genre_model_at is None and hid.genre_model_at is None
        assert a.genre_model_at == NOW and b.genre_model_at is None
        assert stats["deferred"] == 1 and stats["stamped"] == 1
        assert stats["rows_updated"] == 1  # written + stamped = one row

    def test_max_writes_counts_marker_only_rows(self, sync_session):
        s = sync_session
        a, b, c = track(s), track(s), track(s)
        stats, _ = gcl.classify_tracks(
            s, [a.id, b.id, c.id], make_model(),
            knn_by_id={a.id: MIXED, b.id: MIXED, c.id: MIXED}, now=NOW, max_writes=2,
        )
        assert stats["written"] == 0 and stats["cleared"] == 0
        assert stats["stamped"] == 2 and stats["rows_updated"] == 2
        assert stats["deferred"] == 1 and stats["last_id"] == b.id
        assert c.genre_model_at is None

    def test_second_pass_without_restamp_writes_nothing(self, sync_session):
        s = sync_session
        c = track(s)
        gcl.classify_tracks(s, [c.id], make_model(), knn_by_id={c.id: FINE}, now=NOW)
        s.flush()
        stats, _ = gcl.classify_tracks(
            s, [c.id], make_model(), knn_by_id={c.id: FINE}, now=NOW + timedelta(days=1)
        )
        assert stats["written"] == 0 and stats["stamped"] == 0
        assert stats["rows_updated"] == 0
        assert not s.is_modified(c)


# ── work list ────────────────────────────────────────────────────────────────


class TestWorklist:
    def test_order_and_population(self, sync_session):
        s = sync_session
        old_fresh = track(s)
        new_fresh = track(s)
        model_fresh = track(s, genre_source="model", genre_family="house")
        retry_old = track(s, genre_model_at=NOW - timedelta(days=90))
        retry_recent = track(s, genre_model_at=NOW - timedelta(days=45))
        too_soon = track(s, genre_model_at=NOW - timedelta(days=5))
        model_stamped = track(s, genre_source="model", genre_family="house",
                              genre_model_at=NOW - timedelta(days=90))
        track(s, genre_source="beatport", genre_family="house")
        track(s, genre_source="admin", genre_family="house")
        track(s, genre_source="admin", genre_family="house", genre_forced=True)
        track(s, hidden_reason="farm_fort")
        track(s, hidden_reason="farm_fort", genre_model_at=NOW - timedelta(days=90))
        s.commit()

        fresh, retry = gcl.select_classify_worklist(s, budget=100, retry_days=30, now=NOW)

        assert fresh == [model_fresh.id, new_fresh.id, old_fresh.id]  # newest first
        assert retry == [retry_old.id, retry_recent.id]  # oldest evaluation first
        assert too_soon.id not in retry and model_stamped.id not in retry

    def test_budget_fills_fresh_first(self, sync_session):
        s = sync_session
        fresh_rows = [track(s) for _ in range(3)]
        track(s, genre_model_at=NOW - timedelta(days=90))
        s.commit()
        fresh, retry = gcl.select_classify_worklist(s, budget=2, retry_days=30, now=NOW)
        assert fresh == [fresh_rows[2].id, fresh_rows[1].id] and retry == []

    def test_budget_left_goes_to_retries(self, sync_session):
        s = sync_session
        f = track(s)
        r1 = track(s, genre_model_at=NOW - timedelta(days=60))
        track(s, genre_model_at=NOW - timedelta(days=50))
        s.commit()
        fresh, retry = gcl.select_classify_worklist(s, budget=2, retry_days=30, now=NOW)
        assert fresh == [f.id] and retry == [r1.id]

    def test_zero_budget(self, sync_session):
        track(sync_session)
        sync_session.commit()
        assert gcl.select_classify_worklist(sync_session, budget=0, now=NOW) == ([], [])


# ── batch runner ─────────────────────────────────────────────────────────────


def _reload(session, ids):
    session.expire_all()
    rows = session.execute(select(CatalogEntry).where(CatalogEntry.id.in_(ids))).scalars()
    return {r.id: r for r in rows}


class TestRunBatches:
    def test_batches_commit_and_stamp(self, sync_session):
        s = sync_session
        rows = [track(s) for _ in range(5)]
        retry = track(s, genre_model_at=NOW - timedelta(days=60))
        s.commit()
        fresh_ids = [r.id for r in rows]
        retry_id = retry.id

        stats = gcl.run_classify_batches(
            s, make_model(), fresh_ids, [retry_id], batch_size=2, now=NOW, with_knn=False
        )

        assert stats["batches"] == 3 and stats["batches_failed"] == 0
        assert stats["total"] == 6 and stats["fresh"] == 5 and stats["retry"] == 1
        assert stats["evaluated"] == 6
        assert stats["evaluated_fresh"] == 5 and stats["evaluated_retry"] == 1
        assert stats["stamped"] == 6 and stats["written"] == 6  # family-only house
        got = _reload(s, fresh_ids + [retry_id])
        assert all(_naive(r.genre_model_at) == _naive(NOW) for r in got.values())
        assert all(r.genre_source == "model" for r in got.values())

    def test_failing_batch_rolled_back_run_continues(self, sync_session, monkeypatch):
        s = sync_session
        rows = [track(s) for _ in range(4)]
        s.commit()
        ids = [r.id for r in rows]
        real = gcl.classify_tracks
        bad = ids[0]

        def flaky(session, batch, model, **kw):
            out = real(session, batch, model, **kw)  # writes, then blows up
            if bad in batch:
                raise RuntimeError("boom")
            return out

        monkeypatch.setattr(gcl, "classify_tracks", flaky)
        stats = gcl.run_classify_batches(
            s, make_model(), ids, [], batch_size=2, now=NOW, with_knn=False
        )

        assert stats["batches"] == 2 and stats["batches_failed"] == 1
        assert stats["errors"] == 2 and stats["evaluated"] == 2
        got = _reload(s, ids)
        assert got[ids[0]].genre_model_at is None and got[ids[0]].genre_source is None
        assert got[ids[1]].genre_model_at is None
        assert got[ids[2]].genre_model_at is not None
        assert got[ids[3]].genre_model_at is not None

    def test_reraise_rolls_back_and_propagates(self, sync_session, monkeypatch):
        class Soft(Exception):
            pass

        s = sync_session
        rows = [track(s) for _ in range(4)]
        s.commit()
        ids = [r.id for r in rows]
        real = gcl.classify_tracks
        calls = []

        def soft_on_second(session, batch, model, **kw):
            calls.append(batch)
            out = real(session, batch, model, **kw)
            if len(calls) == 2:
                raise Soft()
            return out

        monkeypatch.setattr(gcl, "classify_tracks", soft_on_second)
        stats = gcl.new_run_stats()
        with pytest.raises(Soft):
            gcl.run_classify_batches(
                s, make_model(), ids, [], batch_size=2, now=NOW, with_knn=False,
                reraise=(Soft,), stats=stats,
            )
        assert stats["evaluated"] == 2  # partial counters kept by the caller
        got = _reload(s, ids)
        assert got[ids[0]].genre_model_at is not None  # first batch committed
        assert got[ids[2]].genre_model_at is None  # second rolled back

    @pytest.mark.parametrize("reason", ["deadline", "shutdown"])
    def test_stop_before_batch(self, sync_session, reason):
        s = sync_session
        rows = [track(s) for _ in range(4)]
        s.commit()
        ids = [r.id for r in rows]
        answers = iter([None, reason])

        stats = gcl.run_classify_batches(
            s, make_model(), ids, [], batch_size=2, now=NOW, with_knn=False,
            should_stop=lambda: next(answers),
        )

        assert stats[f"{reason}_hit"] is True and stats["batches"] == 1
        got = _reload(s, ids)
        assert got[ids[0]].genre_model_at is not None
        assert got[ids[2]].genre_model_at is None and got[ids[3]].genre_model_at is None

    def test_stats_for_log_json_safe(self, sync_session):
        import json

        c = track(sync_session)
        sync_session.commit()
        stats = gcl.run_classify_batches(
            sync_session, make_model(), [c.id], [], batch_size=10, now=NOW, with_knn=False
        )
        json.dumps(gcl.run_stats_for_log(stats))


# ── hnsw.ef_search ───────────────────────────────────────────────────────────


class _FakeSession:
    def __init__(self, dialect):
        self.sql = []
        self._dialect = dialect

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name=self._dialect))

    def execute(self, stmt, *a, **kw):
        self.sql.append(str(stmt))
        return SimpleNamespace(scalar_one_or_none=lambda: None, all=lambda: [])


class TestEfSearch:
    def test_set_local_on_postgres(self):
        s = _FakeSession("postgresql")
        genre_signals._raise_ef_search(s, 20 * genre_signals.KNN_OVERFETCH)
        assert s.sql == ["SET LOCAL hnsw.ef_search = 60"]

    def test_never_below_default(self):
        s = _FakeSession("postgresql")
        genre_signals._raise_ef_search(s, 5)
        assert s.sql == ["SET LOCAL hnsw.ef_search = 40"]

    def test_noop_on_sqlite(self):
        s = _FakeSession("sqlite")
        genre_signals._raise_ef_search(s, 60)
        assert s.sql == []

    def test_knn_issues_set_local_before_queries(self):
        s = _FakeSession("postgresql")
        genre_signals._knn(s, {1, 2}, 20)
        assert s.sql[0] == "SET LOCAL hnsw.ef_search = 60"
        assert len(s.sql) == 3  # then one seed lookup per embedded track

    def test_knn_without_embedded_issues_nothing(self):
        s = _FakeSession("postgresql")
        assert genre_signals._knn(s, set(), 20) == {}
        assert s.sql == []

    def test_collect_signals_with_knn_on_sqlite(self, sync_session):
        c = track(sync_session)
        rec = genre_signals.collect_signals(sync_session, [c.id], with_knn=True)
        assert rec[c.id]["knn"] is None
