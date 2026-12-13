"""C16 L6 — local tool worker/genre_backfill/knn_backfill.py (exact audio KNN).

Imported from the repo root (same pattern as test_genre_backfill_tool.py). The
ssh-psql channel is replaced by a fake streamer: pull query construction, lot
parsing, checkpoint resume; the exact KNN is compared to a naive computation (order,
ties, self-exclusion, blocks smaller than the input), plus run_knn sharding / limit /
resume. Each test uses its own tmp_path → parallel-safe.
"""

import json
import os
import sys

import pytest

np = pytest.importorskip("numpy")

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "../../")
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from worker.genre_backfill import knn_backfill as kb  # noqa: E402

DIM = kb.EMBEDDING_DIM


# ── pull ──────────────────────────────────────────────────────────────────────


def test_pull_queries():
    pool = kb.build_pull_query("pool", after_id=42, limit=100)
    assert "c.id, c.genre_id, te.embedding::text" in pool
    assert "c.genre_source = 'beatport'" in pool and "c.genre_id IS NOT NULL" in pool
    assert "c.hidden_reason IS NULL" in pool
    assert f"te.model_name = '{kb.MODEL_NAME}'" in pool
    assert f"te.model_version = '{kb.MODEL_VERSION}'" in pool
    assert "c.id > 42" in pool and "ORDER BY c.id" in pool and "LIMIT 100" in pool
    assert pool.strip().endswith("TO STDOUT;")

    tgt = kb.build_pull_query("targets", after_id=0, limit=5)
    assert "c.id, te.embedding::text" in tgt and "genre_id" not in tgt.split("FROM")[0]
    assert "NOT IN ('beatport', 'admin')" in tgt and "c.hidden_reason IS NULL" in tgt
    with pytest.raises(ValueError):
        kb.build_pull_query("nope")


def test_remote_command_is_read_only_and_gzipped():
    assert kb.REMOTE_PSQL_PULL_GZ.endswith("| gzip -1")
    assert "-q" in kb.REMOTE_PSQL_PULL_GZ


def _vec_text(seed):
    rng = np.random.default_rng(seed)
    return "[" + ",".join(f"{x:.6f}" for x in rng.standard_normal(DIM)) + "]"


def test_parse_vector_and_lot():
    v = kb.parse_vector("[" + ",".join(["0.5"] * DIM) + "]")
    assert v.dtype == np.float32 and v.shape == (DIM,) and v[0] == 0.5
    with pytest.raises(ValueError):
        kb.parse_vector("[1,2]")
    lines = [f"7\t3\t{_vec_text(1)}\n", f"9\t4\t{_vec_text(2)}\n", "\n"]
    ids, genres, vecs = kb.parse_lot(lines, "pool")
    assert ids.tolist() == [7, 9] and genres.tolist() == [3, 4]
    assert vecs.dtype == np.float16 and vecs.shape == (2, DIM)
    ids, genres, vecs = kb.parse_lot([f"5\t{_vec_text(3)}\n"], "targets")
    assert ids.tolist() == [5] and genres is None


class FakeDB:
    """Serves keyset lots of ``rows`` (id, genre) by parsing the query bounds."""

    def __init__(self, n, fail_at_call=None):
        self.rows = [(i, 100 + i % 3) for i in range(1, n + 1)]
        self.calls = []
        self.fail_at_call = fail_at_call

    def __call__(self, sql):
        self.calls.append(sql)
        if self.fail_at_call is not None and len(self.calls) == self.fail_at_call:
            raise RuntimeError("ssh dropped")
        after = int(sql.split("c.id > ")[1].split()[0])
        limit = int(sql.split("LIMIT ")[1].split()[0])
        pool = "genre_id, te" in sql
        sel = [r for r in self.rows if r[0] > after][:limit]
        for cid, g in sel:
            yield (f"{cid}\t{g}\t" if pool else f"{cid}\t") + _vec_text(cid) + "\n"


def test_pull_lots_and_checkpoint(tmp_path):
    db = FakeDB(7)
    ckpt = kb.pull_kind(str(tmp_path), "pool", lot_size=3, streamer=db)
    assert ckpt["done"] and ckpt["rows"] == 7 and ckpt["last_id"] == 7
    assert len(ckpt["lots"]) == 3 and len(db.calls) == 3
    ids, genres, vecs = kb.load_pool(str(tmp_path))
    assert ids.tolist() == list(range(1, 8))
    assert genres.tolist() == [100 + i % 3 for i in range(1, 8)]
    # a finished pull does nothing more
    kb.pull_kind(str(tmp_path), "pool", lot_size=3, streamer=db)
    assert len(db.calls) == 3


def test_pull_resumes_after_interruption(tmp_path):
    db = FakeDB(8, fail_at_call=2)
    with pytest.raises(RuntimeError):
        kb.pull_kind(str(tmp_path), "targets", lot_size=3, streamer=db)
    ckpt = kb.load_checkpoint(os.path.join(tmp_path, "targets", kb.CHECKPOINT))
    assert ckpt["last_id"] == 3 and len(ckpt["lots"]) == 1 and not ckpt["done"]
    assert not [f for f in os.listdir(tmp_path / "targets") if f.endswith(".tmp")]
    db2 = FakeDB(8)
    ckpt = kb.pull_kind(str(tmp_path), "targets", lot_size=3, streamer=db2)
    assert "c.id > 3" in db2.calls[0]
    assert ckpt["done"] and ckpt["rows"] == 8
    all_ids = np.concatenate([i for i, _g, _v in kb.iter_lots(str(tmp_path), "targets")])
    assert all_ids.tolist() == list(range(1, 9))


def test_pull_restart_forgets(tmp_path):
    kb.pull_kind(str(tmp_path), "pool", lot_size=10, streamer=FakeDB(4))
    db = FakeDB(2)
    ckpt = kb.pull_kind(str(tmp_path), "pool", lot_size=10, streamer=db, restart=True)
    assert "c.id > 0" in db.calls[0] and ckpt["rows"] == 2


# ── exact KNN ─────────────────────────────────────────────────────────────────


def naive_knn(t_ids, t, p_ids, p, k):
    tn = t / np.linalg.norm(t, axis=1, keepdims=True)
    pf = p.astype(np.float32)
    pn = pf / np.linalg.norm(pf, axis=1, keepdims=True)
    out = []
    for i, cid in enumerate(t_ids):
        sims = pn @ tn[i]
        cand = sorted(
            ((-float(sims[j]), int(p_ids[j])) for j in range(len(p_ids)) if p_ids[j] != cid)
        )
        out.append([c for _s, c in cand[:k]])
    return out


def _world(n_pool=50, n_t=9, dim=16, seed=0):
    rng = np.random.default_rng(seed)
    p_ids = np.sort(rng.choice(10_000, n_pool, replace=False)).astype(np.int64)
    p = rng.standard_normal((n_pool, dim)).astype(np.float16)
    t_ids = rng.choice(10_000, n_t, replace=False).astype(np.int64)
    t = rng.standard_normal((n_t, dim)).astype(np.float32)
    return t_ids, t, p_ids, p


@pytest.mark.parametrize("block", [7, 16, 1000])
def test_exact_knn_matches_naive(block):
    t_ids, t, p_ids, p = _world()
    got = kb.exact_knn(t_ids, t, p_ids, p, k=5, pool_block=block)
    assert got.tolist() == naive_knn(t_ids, t, p_ids, p, 5)


def test_ties_broken_by_smaller_id_and_self_excluded():
    p_ids = np.array([3, 5, 8, 11, 20], dtype=np.int64)
    base = np.zeros((5, 4), np.float16)
    base[:, 0] = 1  # all identical → every similarity ties
    base[4] = [0, 1, 0, 0]  # orthogonal one, last
    t_ids = np.array([5, 99], dtype=np.int64)
    t = np.array([[1, 0, 0, 0], [2, 0, 0, 0]], dtype=np.float32)
    for block in (2, 3, 10):
        got = kb.exact_knn(t_ids, t, p_ids, base, k=3, pool_block=block)
        assert got[0].tolist() == [3, 8, 11]  # 5 = itself, excluded
        assert got[1].tolist() == [3, 5, 8]


def test_pool_smaller_than_k_leaves_empty_slots():
    p_ids = np.array([1, 2], dtype=np.int64)
    p = np.eye(2, 4, dtype=np.float16)
    got = kb.exact_knn(np.array([1]), np.array([[1, 0, 0, 0]], np.float32), p_ids, p, k=4)
    assert got[0].tolist()[:1] == [2]
    assert kb.knn_genres(got[0].tolist(), {1: 7, 2: 8}) == [8]


def test_parse_shard():
    assert kb.parse_shard("1/3") == (1, 3) and kb.parse_shard(None) is None
    for bad in ("3/3", "x", "1/0"):
        with pytest.raises(ValueError):
            kb.parse_shard(bad)


# ── run_knn ───────────────────────────────────────────────────────────────────


def _write_world(tmp_path, n_pool=30, n_t=25, lot=8):
    rng = np.random.default_rng(1)
    for kind, n, ids in (
        ("pool", n_pool, np.arange(1000, 1000 + n_pool)),
        ("targets", n_t, np.arange(1, n_t + 1)),
    ):
        d = tmp_path / kind
        d.mkdir()
        vecs = rng.standard_normal((n, DIM)).astype(np.float16)
        genres = (ids % 4).astype(np.int32) if kind == "pool" else None
        lots = []
        for s in range(0, n, lot):
            lots.append(kb.save_lot(str(d), len(lots), ids[s:s + lot],
                                    None if genres is None else genres[s:s + lot],
                                    vecs[s:s + lot]))
        (d / kb.CHECKPOINT).write_text(json.dumps(
            {"last_id": int(ids[-1]), "lots": lots, "done": True, "rows": n}))


def _read_out(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def test_run_knn_output_matches_naive(tmp_path):
    _write_world(tmp_path)
    stats = kb.run_knn(str(tmp_path), k=5, target_block=4, pool_block=7)
    assert stats["targets"] == 25
    out = _read_out(tmp_path / "knn" / "shard-0-of-1.ndjson")
    p_ids, p_g, p = kb.load_pool(str(tmp_path))
    t_ids = np.concatenate([i for i, _g, _v in kb.iter_lots(str(tmp_path), "targets")])
    t = np.concatenate([v for _i, _g, v in kb.iter_lots(str(tmp_path), "targets")])
    expect = naive_knn(t_ids, t.astype(np.float32), p_ids, p, 5)
    g = dict(zip(p_ids.tolist(), p_g.tolist()))
    assert [r["catalog_id"] for r in out] == t_ids.tolist()
    assert [r["knn"] for r in out] == [[g[c] for c in row] for row in expect]


def test_run_knn_shard_limit_and_resume(tmp_path):
    _write_world(tmp_path)
    kb.run_knn(str(tmp_path), k=3, shard=(1, 2), limit=5, target_block=2)
    path = tmp_path / "knn" / "shard-1-of-2.ndjson"
    first = _read_out(path)
    assert [r["catalog_id"] for r in first] == [1, 3, 5, 7, 9]
    # garbage after the last checkpointed block is truncated away on resume
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"catalog_id": 999, "kn')
    stats = kb.run_knn(str(tmp_path), k=3, shard=(1, 2), target_block=2)
    assert stats["skipped_done"] == 5
    ids = [r["catalog_id"] for r in _read_out(path)]
    assert ids == list(range(1, 26, 2))
    # fully done: nothing more
    assert kb.run_knn(str(tmp_path), k=3, shard=(1, 2))["targets"] == 0


def test_run_knn_empty_pool(tmp_path):
    with pytest.raises(RuntimeError):
        kb.run_knn(str(tmp_path))
