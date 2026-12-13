#!/usr/bin/env python
"""C16 L6 — local EXACT audio-neighbour KNN for the genre catch-up. Runs on the HOST.

WHY — the genre classifier (C16) votes on the Beatport genres of a track's 20 nearest
audio neighbours (EffNet 1280-d embeddings, ``track_embeddings``). On the VPS that is
one pgvector query per track (~0.6 s) → ~73 h for the ~441k stock, unacceptable under
the fair-use CPU policy (AV10). So the embeddings are pulled ONCE to the operator's PC
and the neighbours are computed here, exactly, by blocked matrix products; the VPS
only reads the result (``server/api/scripts/classify_genres.py --input -``).

Python 3.11+ + numpy on the host (``pip install -r worker/genre_backfill/requirements.txt``),
no Docker, ``ssh`` alias ``diggy-vps``.

Subcommands:

  pull  — READ-ONLY, documented ``ssh diggy-vps … psql`` channel, keyset-resumable lots:
            pool    = catalog_id, genre_id, embedding of the Beatport-LABELED visible
                      tracks (``genre_source='beatport'``, ``genre_id`` set,
                      ``hidden_reason IS NULL``) of the current embedding model;
            targets = catalog_id, embedding of the visible embedded tracks WITHOUT a
                      ``beatport``/``admin`` genre (the classifier's population).
          Transfer format: ``COPY … TO STDOUT`` TEXT format (tab-separated; the vector
          as pgvector text ``[f1,…,f1280]``), compressed by ``gzip -1`` on the VPS
          inside the ssh pipe and decompressed here as a stream. Stored as one ``.npz``
          per lot (ids int64, genre ids int32, vectors FLOAT16) under
          ``data/pool/`` / ``data/targets/`` + ``checkpoint.json`` (last id, lots).
          A lot is written to a temp file then renamed BEFORE the checkpoint moves: an
          interruption only loses the lot in flight. ``--lot-size`` (default 20000),
          ``--only pool|targets``, ``--restart`` (forget the checkpoint).
  knn   — exact cosine neighbours, targets × pool, k=20 by default (the same k as
          ``collect_signals``). The pool holds labeled tracks ONLY, so "the first k
          pool neighbours" == "the first k labeled neighbours" of the prod KNN. Ordered
          nearest first; ties broken by the SMALLER catalog_id (deterministic); a
          target never neighbours itself. float32 blocked products: memory ≈ pool
          float16 + pool_block × 1280 × 4 B + target_block × pool_block × 4 B
          (``--target-block`` 2048, ``--pool-block`` 32768 → ~0.4 GB on top of the
          pool). Output ``data/knn/shard-M-of-N.ndjson``::

              {"catalog_id": 123, "knn": [genre_id, …]}

          Resumable: after each target block, ``shard-M-of-N.ckpt.json`` records the
          last target id and the output byte offset (the file is truncated back to it
          on restart). ``--shard M/N`` (target ``catalog_id % N == M``), ``--limit``.

VOLUMES (orders of magnitude, ~1M vectors in all — pool ≈ the embedded Beatport
tracks, targets ≈ the embedded part of the ~441k):
  * transfer: ~13 KB of vector text per row → ~13 GB raw, ~5-6 GB after gzip -1,
    i.e. ~15-30 min on a residential link; ~50 lots of 20k rows;
  * local disk: float16 → 2.5 KB per row → ~2.5 GB;
  * knn: ~441k × ~600k × 1280 × 2 ≈ 7e14 flop → ~1-3 h on a recent 8-core PC (BLAS
    multi-threaded), one shard per machine/terminal if wanted.

DIFFERENCE WITH PROD (assumed): this KNN is EXACT; the nightly task uses pgvector's
HNSW index (approximate) — a few neighbours at the boundary may differ, the vote over
20 is barely affected.

Usage:
    python worker/genre_backfill/knn_backfill.py pull
    python worker/genre_backfill/knn_backfill.py knn                # all targets
    python worker/genre_backfill/knn_backfill.py knn --shard 0/2    # one terminal per shard
    cat worker/genre_backfill/data/knn/*.ndjson | ssh diggy-vps \\
      "cd /root/diggy && docker compose exec -T api python scripts/classify_genres.py --input -"

NEVER run this on the VPS.
"""

import argparse
import functools
import gzip
import json
import os
import subprocess
import sys

import numpy as np

print = functools.partial(print, flush=True)  # noqa: A001

SSH_HOST = "diggy-vps"
# Read path: -q keeps the COPY stream clean; the stream is gzip'ed ON THE VPS so
# only compressed bytes cross the ssh link.
REMOTE_PSQL_PULL_GZ = (
    "cd /root/diggy && docker compose exec -T postgres "
    "sh -c 'psql -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" -q -v ON_ERROR_STOP=1 -f -' "
    "| gzip -1"
)

# Frozen C9.a identity of the embedding model. MUST stay in sync with
# server/api/models/embedding.py (MODEL_NAME/MODEL_VERSION/EMBEDDING_DIM).
MODEL_NAME = "discogs-effnet"
MODEL_VERSION = "bs64-1"
EMBEDDING_DIM = 1280

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_WORKDIR = os.path.join(PKG_DIR, "data")
KINDS = ("pool", "targets")
CHECKPOINT = "checkpoint.json"

DEFAULT_LOT_SIZE = 20000
DEFAULT_K = 20
DEFAULT_TARGET_BLOCK = 2048
DEFAULT_POOL_BLOCK = 32768

_NO_ID = np.iinfo(np.int64).max  # sentinel id of an empty top-k slot


# ── shard ─────────────────────────────────────────────────────────────────────


def parse_shard(spec):
    """Parse ``"M/N"`` -> ``(m, n)``, ``None`` for a falsy spec; ValueError if bad."""
    if not spec:
        return None
    parts = str(spec).split("/")
    if len(parts) != 2:
        raise ValueError(f"--shard must be 'M/N', got {spec!r}")
    m, n = int(parts[0]), int(parts[1])
    if n < 1 or not (0 <= m < n):
        raise ValueError(f"--shard M/N needs 0 <= M < N and N >= 1, got {spec!r}")
    return m, n


# ── pull ──────────────────────────────────────────────────────────────────────


def build_pull_query(kind, after_id=0, limit=DEFAULT_LOT_SIZE):
    """``COPY … TO STDOUT`` (text format) for one keyset lot of ``kind``.

    pool    → ``catalog_id, genre_id, embedding``;
    targets → ``catalog_id, embedding``.
    """
    if kind == "pool":
        cols = "c.id, c.genre_id, te.embedding::text"
        where = (
            "c.genre_source = 'beatport'\n"
            "    AND c.genre_id IS NOT NULL\n"
            "    AND c.hidden_reason IS NULL"
        )
    elif kind == "targets":
        cols = "c.id, te.embedding::text"
        where = (
            "c.hidden_reason IS NULL\n"
            "    AND (c.genre_source IS NULL OR c.genre_source NOT IN ('beatport', 'admin'))"
        )
    else:
        raise ValueError(f"unknown kind {kind!r}")
    return (
        "COPY (\n"
        f"  SELECT {cols}\n"
        "  FROM catalog c\n"
        "  JOIN track_embeddings te\n"
        "    ON te.catalog_id = c.id\n"
        f"   AND te.model_name = '{MODEL_NAME}'\n"
        f"   AND te.model_version = '{MODEL_VERSION}'\n"
        f"  WHERE {where}\n"
        f"    AND c.id > {int(after_id)}\n"
        "  ORDER BY c.id\n"
        f"  LIMIT {int(limit)}\n"
        ") TO STDOUT;\n"
    )


def stream_remote_copy(sql, remote_cmd=REMOTE_PSQL_PULL_GZ):
    """Yield the decoded text lines of a gzip'ed remote COPY (streamed, flat memory)."""
    proc = subprocess.Popen(
        ["ssh", SSH_HOST, remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    proc.stdin.write(sql.encode("utf-8"))
    proc.stdin.close()
    with gzip.GzipFile(fileobj=proc.stdout) as gz:
        for raw in gz:
            yield raw.decode("utf-8")
    err = proc.stderr.read().decode("utf-8", "replace")
    if proc.wait() != 0:
        raise RuntimeError(f"remote psql failed (exit {proc.returncode}):\n{err.strip()}")


def parse_vector(text, dim=EMBEDDING_DIM):
    """pgvector text ``[f1,…]`` → float32 array; ValueError on a wrong length."""
    text = text.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise ValueError("not a pgvector literal")
    vec = np.array(text[1:-1].split(","), dtype=np.float32)
    if vec.shape != (dim,):
        raise ValueError(f"vector of length {vec.shape[0]}, expected {dim}")
    return vec


def parse_lot(lines, kind, dim=EMBEDDING_DIM):
    """COPY text lines → ``(ids int64, genres int32 | None, vecs float16)``."""
    ids, genres, vecs = [], [], []
    for line in lines:
        line = line.rstrip("\n")
        if not line:
            continue
        parts = line.split("\t")
        if kind == "pool":
            cid, gid, emb = parts
            genres.append(int(gid))
        else:
            cid, emb = parts
        ids.append(int(cid))
        vecs.append(parse_vector(emb, dim))
    vec_arr = (
        np.stack(vecs).astype(np.float16) if vecs else np.zeros((0, dim), np.float16)
    )
    return (
        np.array(ids, dtype=np.int64),
        np.array(genres, dtype=np.int32) if kind == "pool" else None,
        vec_arr,
    )


def _kind_dir(workdir, kind):
    return os.path.join(workdir, kind)


def load_checkpoint(path):
    if not os.path.isfile(path):
        return {"last_id": 0, "lots": [], "done": False, "rows": 0}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _atomic_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def save_lot(directory, lot_no, ids, genres, vecs):
    """Write one lot as ``lot-NNNNNN.npz`` atomically; returns its file name."""
    name = f"lot-{lot_no:06d}.npz"
    tmp = os.path.join(directory, name + ".tmp")
    arrays = {"ids": ids, "vecs": vecs}
    if genres is not None:
        arrays["genres"] = genres
    with open(tmp, "wb") as fh:
        np.savez(fh, **arrays)
    os.replace(tmp, os.path.join(directory, name))
    return name


def pull_kind(workdir, kind, *, lot_size=DEFAULT_LOT_SIZE, restart=False,
              streamer=stream_remote_copy, max_lots=None):
    """Pull ``kind`` lot by lot from the checkpoint; returns the checkpoint dict."""
    directory = _kind_dir(workdir, kind)
    os.makedirs(directory, exist_ok=True)
    ckpt_path = os.path.join(directory, CHECKPOINT)
    if restart:
        for name in os.listdir(directory):
            if name.startswith("lot-") or name == CHECKPOINT:
                os.remove(os.path.join(directory, name))
    ckpt = load_checkpoint(ckpt_path)
    pulled = 0
    while not ckpt["done"]:
        if max_lots is not None and pulled >= max_lots:
            break
        sql = build_pull_query(kind, ckpt["last_id"], lot_size)
        ids, genres, vecs = parse_lot(streamer(sql), kind)
        if len(ids):
            name = save_lot(directory, len(ckpt["lots"]), ids, genres, vecs)
            ckpt["lots"].append(name)
            ckpt["last_id"] = int(ids[-1])
            ckpt["rows"] += int(len(ids))
        if len(ids) < lot_size:
            ckpt["done"] = True
        _atomic_json(ckpt_path, ckpt)
        pulled += 1
        print(f"  {kind}: lot {len(ckpt['lots'])} — {len(ids)} rows, total "
              f"{ckpt['rows']}, last id {ckpt['last_id']}"
              f"{' (done)' if ckpt['done'] else ''}")
    return ckpt


def iter_lots(workdir, kind):
    """Yield ``(ids, genres|None, vecs)`` for every lot listed in the checkpoint."""
    directory = _kind_dir(workdir, kind)
    ckpt = load_checkpoint(os.path.join(directory, CHECKPOINT))
    for name in ckpt["lots"]:
        with np.load(os.path.join(directory, name)) as z:
            yield z["ids"], (z["genres"] if "genres" in z.files else None), z["vecs"]


def load_pool(workdir):
    """Concatenate the pool lots → ``(ids, genres, vecs float16)``, sorted by id."""
    ids, genres, vecs = [], [], []
    for i, g, v in iter_lots(workdir, "pool"):
        ids.append(i)
        genres.append(g)
        vecs.append(v)
    if not ids:
        return (np.zeros(0, np.int64), np.zeros(0, np.int32),
                np.zeros((0, EMBEDDING_DIM), np.float16))
    ids, genres, vecs = np.concatenate(ids), np.concatenate(genres), np.concatenate(vecs)
    order = np.argsort(ids, kind="stable")
    return ids[order], genres[order], vecs[order]


# ── exact KNN ─────────────────────────────────────────────────────────────────


def _inv_norms(vecs, block=DEFAULT_POOL_BLOCK):
    """1/‖v‖ in float32, computed by blocks (0 for a null vector)."""
    out = np.empty(len(vecs), dtype=np.float32)
    for s in range(0, len(vecs), block):
        v = vecs[s : s + block].astype(np.float32)
        n = np.sqrt(np.einsum("ij,ij->i", v, v))
        with np.errstate(divide="ignore"):
            out[s : s + block] = np.where(n > 0, 1.0 / n, 0.0)
    return out


def _block_topk(sims, col_ids, k):
    """Exact top-``k`` of each row of ``sims`` (desc, ties → smaller id).

    Returns ``(scores (n, kk), ids (n, kk))`` with ``kk = min(k, ncols)``.
    """
    n, m = sims.shape
    kk = min(k, m)
    if kk == 0:
        return np.zeros((n, 0), np.float32), np.zeros((n, 0), np.int64)
    if kk == m:
        cand_rows = np.repeat(np.arange(n), m)
        cand_cols = np.tile(np.arange(m), n)
    else:
        # kk-th largest value per row, then every strictly greater + the needed equals
        kth = -np.partition(-sims, kk - 1, axis=1)[:, kk - 1]
        gt = sims > kth[:, None]
        n_gt = gt.sum(axis=1)
        eq_rows, eq_cols = np.nonzero(sims == kth[:, None])
        # rank of each equal within its row (nonzero is row-major, cols ascending —
        # and col order == id order since the pool is sorted by id)
        starts = np.searchsorted(eq_rows, np.arange(n))
        rank = np.arange(len(eq_rows)) - starts[eq_rows]
        keep = rank < (kk - n_gt)[eq_rows]
        gt_rows, gt_cols = np.nonzero(gt)
        cand_rows = np.concatenate([gt_rows, eq_rows[keep]])
        cand_cols = np.concatenate([gt_cols, eq_cols[keep]])
        order = np.lexsort((cand_cols, cand_rows))
        cand_rows, cand_cols = cand_rows[order], cand_cols[order]
    scores = sims[cand_rows, cand_cols].reshape(n, kk)
    ids = col_ids[cand_cols].reshape(n, kk)
    return scores, ids


def _merge_topk(best_s, best_i, new_s, new_i, k):
    s = np.concatenate([best_s, new_s], axis=1)
    i = np.concatenate([best_i, new_i], axis=1)
    order = np.lexsort((i, -s), axis=1)[:, :k]
    return np.take_along_axis(s, order, axis=1), np.take_along_axis(i, order, axis=1)


def exact_knn(target_ids, target_vecs, pool_ids, pool_vecs, pool_inv=None, *,
              k=DEFAULT_K, pool_block=DEFAULT_POOL_BLOCK):
    """Exact cosine top-``k`` pool neighbours of each target.

    ``pool_ids`` MUST be sorted ascending (tie-break by smaller id relies on it).
    Returns an ``(n_targets, k)`` int64 array of neighbour catalog ids, nearest
    first; a target is never its own neighbour. Slots left empty (pool smaller than
    ``k``) hold ``_NO_ID`` and are dropped by :func:`knn_genres`.
    """
    t = np.asarray(target_vecs, dtype=np.float32)
    tn = np.sqrt(np.einsum("ij,ij->i", t, t))
    with np.errstate(divide="ignore", invalid="ignore"):
        t = t * np.where(tn > 0, 1.0 / tn, 0.0)[:, None]
    if pool_inv is None:
        pool_inv = _inv_norms(pool_vecs, pool_block)
    n = len(t)
    best_s = np.full((n, k), -np.inf, dtype=np.float32)
    best_i = np.full((n, k), _NO_ID, dtype=np.int64)
    target_ids = np.asarray(target_ids, dtype=np.int64)
    for s in range(0, len(pool_ids), pool_block):
        p = pool_vecs[s : s + pool_block].astype(np.float32)
        p *= pool_inv[s : s + pool_block, None]
        sims = t @ p.T
        ids = pool_ids[s : s + pool_block]
        # never its own neighbour
        pos = np.searchsorted(ids, target_ids)
        hit = (pos < len(ids)) & (ids[np.minimum(pos, len(ids) - 1)] == target_ids)
        if hit.any():
            sims[np.nonzero(hit)[0], pos[hit]] = -np.inf
        bs, bi = _block_topk(sims, ids, k)
        bi = np.where(np.isneginf(bs), _NO_ID, bi)
        best_s, best_i = _merge_topk(best_s, best_i, bs, bi, k)
    return best_i


def knn_genres(neighbour_ids, id_to_genre):
    """Map neighbour catalog ids → genre ids (empty slots dropped)."""
    return [int(id_to_genre[i]) for i in neighbour_ids if i != _NO_ID]


def _shard_names(workdir, shard):
    m, n = shard or (0, 1)
    base = os.path.join(workdir, "knn", f"shard-{m}-of-{n}")
    return base + ".ndjson", base + ".ckpt.json"


def run_knn(workdir, *, k=DEFAULT_K, shard=None, limit=None,
            target_block=DEFAULT_TARGET_BLOCK, pool_block=DEFAULT_POOL_BLOCK):
    """Compute the neighbours of every (shard) target not done yet; returns stats."""
    pool_ids, pool_genres, pool_vecs = load_pool(workdir)
    if not len(pool_ids):
        raise RuntimeError("empty pool — run `pull` first")
    pool_inv = _inv_norms(pool_vecs, pool_block)
    id_to_genre = dict(zip(pool_ids.tolist(), pool_genres.tolist()))
    out_path, ckpt_path = _shard_names(workdir, shard)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    ckpt = {"last_id": 0, "offset": 0, "done": 0}
    if os.path.isfile(ckpt_path):
        with open(ckpt_path, encoding="utf-8") as fh:
            ckpt = json.load(fh)
    # drop any line written after the last checkpointed block
    with open(out_path, "ab") as fh:
        fh.truncate(ckpt["offset"])

    stats = {"targets": 0, "skipped_done": 0, "pool": int(len(pool_ids))}
    budget = limit

    def _flush(ids, vecs):
        nonlocal budget
        res = exact_knn(ids, vecs, pool_ids, pool_vecs, pool_inv, k=k,
                        pool_block=pool_block)
        with open(out_path, "ab") as fh:
            for cid, row in zip(ids.tolist(), res):
                line = {"catalog_id": cid, "knn": knn_genres(row.tolist(), id_to_genre)}
                fh.write((json.dumps(line) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
            offset = fh.tell()
        ckpt.update(last_id=int(ids[-1]), offset=offset, done=ckpt["done"] + len(ids))
        _atomic_json(ckpt_path, ckpt)
        stats["targets"] += len(ids)
        if budget is not None:
            budget -= len(ids)
        print(f"  knn: {ckpt['done']} targets done, last id {ckpt['last_id']}")

    buf_ids, buf_vecs = [], []
    for ids, _g, vecs in iter_lots(workdir, "targets"):
        mask = np.ones(len(ids), dtype=bool)
        if shard:
            mask &= (ids % shard[1]) == shard[0]
        stats["skipped_done"] += int((mask & (ids <= ckpt["last_id"])).sum())
        mask &= ids > ckpt["last_id"]
        ids, vecs = ids[mask], vecs[mask]
        for s in range(len(ids)):
            if budget is not None and budget - len(buf_ids) <= 0:
                break
            buf_ids.append(ids[s])
            buf_vecs.append(vecs[s])
            if len(buf_ids) >= target_block:
                _flush(np.array(buf_ids, np.int64), np.stack(buf_vecs))
                buf_ids, buf_vecs = [], []
        if budget is not None and budget - len(buf_ids) <= 0:
            break
    if buf_ids:
        _flush(np.array(buf_ids, np.int64), np.stack(buf_vecs))
    return stats


# ── CLI ───────────────────────────────────────────────────────────────────────


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--workdir", default=DEFAULT_WORKDIR)
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("pull", help="read-only pull of pool + targets embeddings")
    pp.add_argument("--only", choices=KINDS, default=None)
    pp.add_argument("--lot-size", type=int, default=DEFAULT_LOT_SIZE)
    pp.add_argument("--restart", action="store_true", help="forget the checkpoint")
    pk = sub.add_parser("knn", help="exact KNN targets × pool → NDJSON")
    pk.add_argument("--k", type=int, default=DEFAULT_K)
    pk.add_argument("--shard", default=None, help="M/N (target id %% N == M)")
    pk.add_argument("--limit", type=int, default=None, help="max targets this run")
    pk.add_argument("--target-block", type=int, default=DEFAULT_TARGET_BLOCK)
    pk.add_argument("--pool-block", type=int, default=DEFAULT_POOL_BLOCK)
    args = p.parse_args(argv)

    if args.cmd == "pull":
        for kind in (args.only,) if args.only else KINDS:
            ckpt = pull_kind(args.workdir, kind, lot_size=args.lot_size,
                             restart=args.restart)
            print(f"{kind}: {ckpt['rows']} rows in {len(ckpt['lots'])} lot(s)"
                  f"{'' if ckpt['done'] else ' — INCOMPLETE, re-run to resume'}")
        return 0
    stats = run_knn(args.workdir, k=args.k, shard=parse_shard(args.shard),
                    limit=args.limit, target_block=args.target_block,
                    pool_block=args.pool_block)
    print(f"done: {json.dumps(stats)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
