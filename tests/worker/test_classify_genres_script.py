"""C16 L6 — OPS catch-up scripts/classify_genres.py.

The testable core ``classify_stock`` against a real sync SQLite session: dry-run
writes nothing, ``--apply`` commits per batch, ``--max-writes`` + resume id, keyset
(``after_id`` / ``limit``), second pass = 0 write, stable sample; ``main`` refuses
(exit 2, no DB touched) without a valid model; NDJSON reader. Same hand-written model
as test_genre_classify.
"""

import io
import itertools
import json
import os
import sys
from datetime import datetime, timezone

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

import scripts.classify_genres as cg  # noqa: E402
from models import CatalogEntry  # noqa: E402
from sqlalchemy import select  # noqa: E402
from workers import genre_classifier as gc  # noqa: E402

from tests.worker.test_genre_classify import FINE, MIXED, OPEN, make_model  # noqa: E402

NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
_seq = itertools.count(1)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for env in ("GENRE_MODEL_BINARY_MIN", "GENRE_MODEL_FINE_MIN", "GENRE_MODEL_FAMILY_MIN",
                "GENRE_MODEL_PATH"):
        monkeypatch.delenv(env, raising=False)
    gc.clear_model_cache()
    yield
    gc.clear_model_cache()


def _seed(s, n, **kw):
    ids = []
    for _ in range(n):
        k = next(_seq)
        c = CatalogEntry(title=f"cs{k}", artist=f"ca{k}", normalized_key=f"cs-{k}", **kw)
        s.add(c)
        s.flush()
        ids.append(c.id)
    s.commit()
    return ids


def _sources(s, ids):
    s.expire_all()
    rows = s.execute(
        select(CatalogEntry.id, CatalogEntry.genre_source).where(CatalogEntry.id.in_(ids))
    ).all()
    return {r.id: r.genre_source for r in rows}


def test_dry_run_writes_nothing(sync_session):
    ids = _seed(sync_session, 6)
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id={i: FINE for i in ids},
                            batch_size=4, now=NOW)
    assert rep["stats"]["written"] == 6 and rep["batches"] == 2
    assert set(_sources(sync_session, ids).values()) == {None}


def test_apply_commits_per_batch(sync_session, monkeypatch):
    ids = _seed(sync_session, 5)
    commits = []
    real_commit = sync_session.commit
    monkeypatch.setattr(sync_session, "commit", lambda: (commits.append(1), real_commit()))
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id={i: FINE for i in ids},
                            apply=True, batch_size=2, now=NOW)
    assert len(commits) == 3 and rep["batches"] == 3
    assert set(_sources(sync_session, ids).values()) == {"model"}


def test_second_pass_writes_nothing(sync_session):
    ids = _seed(sync_session, 4)
    knn = {ids[0]: FINE, ids[1]: OPEN, ids[2]: MIXED}
    cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True, now=NOW)
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True, now=NOW)
    s = rep["stats"]
    assert s["written"] == 0 and s["cleared"] == 0 and s["unchanged"] == 4
    assert s["rows_updated"] == 0 and s["stamped"] == 0


def test_population_skips_higher_sources_and_masked(sync_session):
    s = sync_session
    bp = _seed(s, 1, genre_id=12, genre_family="techno", genre_source="beatport")
    adm = _seed(s, 1, genre_id=11, genre_family="house", genre_source="admin")
    hid = _seed(s, 1, hidden_reason="farm_fort")
    model_row = _seed(s, 1, genre_id=12, genre_family="techno", genre_source="model")
    free = _seed(s, 1)
    rep = cg.classify_stock(s, make_model(), knn_by_id={}, apply=True, now=NOW)
    assert rep["stats"]["seen"] == 2  # only the model row and the free one
    src = _sources(s, bp + adm + hid + model_row + free)
    assert src[bp[0]] == "beatport" and src[adm[0]] == "admin" and src[hid[0]] is None
    assert src[model_row[0]] == "model" and src[free[0]] == "model"


def test_max_writes_and_resume(sync_session):
    ids = _seed(sync_session, 7)
    knn = {i: FINE for i in ids}
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True,
                            batch_size=3, max_writes=4, now=NOW)
    s = rep["stats"]
    # a written row also gets its marker: one modified row, counted once
    assert s["written"] == 4 and s["stamped"] == 4 and s["rows_updated"] == 4
    assert rep["stopped_on_max_writes"]
    assert s["last_id"] == ids[3]
    rep2 = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True,
                             after_id=s["last_id"], now=NOW)
    assert rep2["stats"]["written"] == 3 and rep2["stats"]["seen"] == 3
    assert set(_sources(sync_session, ids).values()) == {"model"}


def _markers(s, ids):
    s.expire_all()
    rows = s.execute(
        select(CatalogEntry.id, CatalogEntry.genre_model_at).where(CatalogEntry.id.in_(ids))
    ).all()
    return {r.id: r.genre_model_at for r in rows}


def test_max_writes_counts_marker_only_rows_and_resume(sync_session):
    # Tracks that stay unclassified: no genre written nor cleared, only the
    # genre_model_at marker changes — still an UPDATE, so it counts against the cap.
    ids = _seed(sync_session, 5)
    knn = {i: MIXED for i in ids}
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True,
                            batch_size=3, max_writes=2, now=NOW)
    s = rep["stats"]
    assert s["written"] == 0 and s["cleared"] == 0 and s["unclassified"] == 2
    assert s["stamped"] == 2 and s["rows_updated"] == 2
    assert rep["stopped_on_max_writes"] and s["deferred"] == 1
    assert s["last_id"] == ids[1]
    marks = _markers(sync_session, ids)
    assert [marks[i] is not None for i in ids] == [True, True, False, False, False]

    rep2 = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True,
                             after_id=s["last_id"], now=NOW)
    s2 = rep2["stats"]
    assert s2["seen"] == 3 and s2["rows_updated"] == 3 and not rep2["stopped_on_max_writes"]
    assert all(v is not None for v in _markers(sync_session, ids).values())

    # convergence: a third pass modifies nothing
    rep3 = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, apply=True, now=NOW)
    assert rep3["stats"]["rows_updated"] == 0


def test_max_writes_exactly_at_batch_boundary(sync_session):
    ids = _seed(sync_session, 6)
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id={i: FINE for i in ids},
                            batch_size=3, max_writes=3, now=NOW)
    assert rep["stats"]["written"] == 3 and rep["stopped_on_max_writes"]
    assert rep["stats"]["last_id"] == ids[2] and rep["batches"] == 1


def test_keyset_after_id_and_limit(sync_session):
    ids = _seed(sync_session, 6)
    rep = cg.classify_stock(sync_session, make_model(), knn_by_id={}, after_id=ids[1],
                            limit=3, batch_size=2, now=NOW)
    assert rep["stats"]["seen"] == 3 and rep["stats"]["last_id"] == ids[4]


def test_histogram_and_stable_sample(sync_session, monkeypatch):
    monkeypatch.setattr(cg, "SAMPLE_PER_KIND", 3)
    ids = _seed(sync_session, 10)
    knn = {i: (FINE if n % 2 else MIXED) for n, i in enumerate(ids)}
    a = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, batch_size=3, now=NOW)
    b = cg.classify_stock(sync_session, make_model(), knn_by_id=knn, batch_size=7, now=NOW)
    assert sum(a["hist"][gc.KIND_ELECTRONIC].values()) == 5
    assert sum(a["hist"][gc.KIND_UNCLASSIFIED].values()) == 5
    assert a["hist"][gc.KIND_ELECTRONIC][9] == 5  # confidence ~0.99
    sa, sb = cg.sample_rows(sync_session, a), cg.sample_rows(sync_session, b)
    assert sa == sb
    assert len(sa[gc.KIND_ELECTRONIC]) == 3 and len(sa[gc.KIND_UNCLASSIFIED]) == 3
    row = sa[gc.KIND_ELECTRONIC][0]
    assert row["title"].startswith("cs") and row["family"] == "house"


def test_model_none_refused(sync_session):
    with pytest.raises(cg.ModelUnavailable):
        cg.classify_stock(sync_session, None)


def test_main_refuses_without_model(tmp_path, monkeypatch, capsys):
    def boom():
        raise AssertionError("the database must not be touched")

    monkeypatch.setattr(cg, "_get_engine", boom)
    assert cg.main(model_path=str(tmp_path / "absent.json")) == 2
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"format": "x"}))
    assert cg.main(model_path=str(bad), apply=True) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_main_end_to_end_dry_run(sync_engine, sync_session, tmp_path, monkeypatch, capsys):
    ids = _seed(sync_session, 3)
    path = tmp_path / "model.json"
    path.write_text(json.dumps(make_model()))
    monkeypatch.setattr(cg, "_get_engine", lambda: sync_engine)
    monkeypatch.setattr(sync_engine, "dispose", lambda: None)
    knn_file = tmp_path / "knn.ndjson"
    knn_file.write_text("".join(json.dumps({"catalog_id": i, "knn": FINE}) + "\n"
                                for i in ids))
    assert cg.main(model_path=str(path), input_path=str(knn_file)) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "Audio neighbours: 3" in out and "would write" in out
    assert set(_sources(sync_session, ids).values()) == {None}
    assert cg.main(model_path=str(path)) == 0
    assert "WARNING: no neighbours file" in capsys.readouterr().out


def test_read_knn():
    stream = io.StringIO(
        '{"catalog_id": 1, "knn": [3, 4]}\n'
        "\n"
        "not json\n"
        '{"catalog_id": "2", "knn": [1]}\n'
        '{"catalog_id": 3, "knn": "x"}\n'
        '{"catalog_id": 1, "knn": [5]}\n'
    )
    knn, malformed = cg.read_knn(stream)
    assert knn == {1: [5]} and malformed == 3
