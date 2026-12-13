#!/usr/bin/env python
"""C16 L4 — local Deezer album-genre backfill. Runs on the HOST (PC), stdlib only.

WHY — the canonical-genre classifier (C16) uses the GENRE OF THE DEEZER ALBUM as its
best external hint for the ~441k visible tracks without a Beatport genre
(``genres.data[].name`` of ``GET /album/{id}``, present on ~75 % of tracks). The
column ``albums.deezer_genres`` exists (L1, NULL = never read); the fil-de-l'eau
paths fill it for free where ``/album/{id}`` is already read, but the STOCK needs
~714k Deezer calls — a mass-Deezer workload FORBIDDEN on the VPS (fair-use CPU +
rate limiting, the AV10 lesson). So it runs HERE, on the operator's residential IP,
and the write happens on the VPS through the OPS script
``server/api/scripts/import_album_genres.py`` (zero network there).

Subcommands:

  pull   — read-only, via the documented ``ssh diggy-vps … psql`` channel, writes
           three CSVs into the workdir:
             albums_todo.csv  (id, deezer_album_id) — albums with a Deezer id,
                 ``deezer_genres IS NULL`` and >= 1 linked VISIBLE track
                 (``hidden_reason IS NULL``) without a Beatport canonical genre;
             tracks_todo.csv  (id, deezer_id) — visible tracks without a Beatport
                 canonical genre, with a numeric ``deezer_id`` and NO
                 ``catalog_albums`` link;
             albums_known.csv (deezer_album_id) — albums whose genres are already
                 stored (never re-read; a track pointing at one only gets its link).
  fetch  — reads those CSVs and calls the PUBLIC Deezer API:
             (a) ``GET /album/{id}`` for each album to do;
             (b) ``GET /track/{deezer_id}`` → album id → ``GET /album/{id}`` (an album
                 already read in this run, present in any output NDJSON of the workdir
                 or in albums_known.csv is NEVER re-read).
           Pace ``DEEZER_RATE`` (env, default 1.0 req/s), back-off on Deezer error
           code 4 (quota), a network error never stops the run (counted, retried on
           the next run), ``--shard M/N`` (``id % N``), ``--limit``. Resumable: each
           shard appends to ``out/shard-M-of-N.ndjson`` + ``.done``; on start every
           ``out/*.ndjson``/``*.done`` is re-read, so a relaunch never redoes work.
  push   — pipes every ``out/*.ndjson`` to the OPS import over ssh stdin (dry-run by
           default, ``--apply`` propagates). DUMP PROD FIRST before ``--apply``.

Output NDJSON (one fact per line, an album fact always BEFORE the track_album
facts that point at it):

    {"kind": "album", "deezer_album_id": "302127", "album": {"id": "302127",
     "title": "...", "record_type": "album", "release_date": "2001-03-07",
     "label": "...", "genres": ["Dance", "Electro"]}}
    {"kind": "track_album", "catalog_id": 42, "deezer_track_id": "3135556",
     "deezer_album_id": "302127"}

``genres`` is ``[]`` when Deezer has no genre for the album, ``null`` when the
payload carried no ``genres`` key at all (the import then leaves the column alone).

NEVER run this on the VPS.

Usage:
    python worker/genre_backfill/backfill_album_genres.py pull
    python worker/genre_backfill/backfill_album_genres.py fetch --shard 0/3
    python worker/genre_backfill/backfill_album_genres.py fetch --shard 1/3 --limit 5000
    python worker/genre_backfill/backfill_album_genres.py push            # dry-run
    python worker/genre_backfill/backfill_album_genres.py push --apply    # write
"""

import argparse
import csv
import functools
import glob
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

print = functools.partial(print, flush=True)  # noqa: A001

SSH_HOST = "diggy-vps"
REMOTE_PSQL_PULL = (
    "cd /root/diggy && docker compose exec -T postgres "
    "sh -c 'psql -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" -q -f -'"
)
REMOTE_IMPORT = (
    "cd /root/diggy && docker compose exec -T api python scripts/import_album_genres.py"
)

DEEZER_API = "https://api.deezer.com"
USER_AGENT = "DiggyGenreBackfill/1.0"

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_WORKDIR = os.path.join(PKG_DIR, "data")
ALBUMS_TODO = "albums_todo.csv"
TRACKS_TODO = "tracks_todo.csv"
ALBUMS_KNOWN = "albums_known.csv"
OUT_DIR = "out"

# Residential-IP pace (req/s) — the C9 lesson: ~1 rps sustained is safe.
DEFAULT_DEEZER_RATE = 1.0
# Deezer error code 4 = "Quota limit exceeded": back off base * attempt seconds.
QUOTA_BACKOFF_SECONDS = 5.0
MAX_ATTEMPTS = 4
NETWORK_BACKOFF_SECONDS = 2.0
# Deezer error code 800 = "no data" (deleted/unknown id) — a definitive answer.
DEEZER_NOT_FOUND = 800


# ── shard / pull ──────────────────────────────────────────────────────────────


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


def build_albums_todo_query():
    """COPY query: albums to read (Deezer id, genres never read, >= 1 visible
    linked track without a Beatport canonical genre)."""
    return (
        "COPY (\n"
        "  SELECT a.id, a.deezer_album_id\n"
        "  FROM albums a\n"
        "  WHERE a.deezer_album_id IS NOT NULL\n"
        "    AND a.deezer_genres IS NULL\n"
        "    AND EXISTS (\n"
        "      SELECT 1 FROM catalog_albums ca\n"
        "      JOIN catalog c ON c.id = ca.catalog_id\n"
        "      WHERE ca.album_id = a.id\n"
        "        AND c.hidden_reason IS NULL\n"
        "        AND c.genre_source IS DISTINCT FROM 'beatport'\n"
        "    )\n"
        "  ORDER BY a.id\n"
        ") TO STDOUT WITH (FORMAT csv, HEADER true);\n"
    )


def build_tracks_todo_query():
    """COPY query: visible tracks without a Beatport canonical genre, with a numeric
    deezer_id and NO catalog_albums link (their album is unknown to us)."""
    return (
        "COPY (\n"
        "  SELECT c.id, c.deezer_id\n"
        "  FROM catalog c\n"
        "  WHERE c.hidden_reason IS NULL\n"
        "    AND c.genre_source IS DISTINCT FROM 'beatport'\n"
        "    AND c.deezer_id ~ '^[0-9]+$'\n"
        "    AND NOT EXISTS (\n"
        "      SELECT 1 FROM catalog_albums ca WHERE ca.catalog_id = c.id\n"
        "    )\n"
        "  ORDER BY c.id\n"
        ") TO STDOUT WITH (FORMAT csv, HEADER true);\n"
    )


def build_albums_known_query():
    """COPY query: albums whose Deezer genres are already stored (never re-read)."""
    return (
        "COPY (\n"
        "  SELECT a.deezer_album_id\n"
        "  FROM albums a\n"
        "  WHERE a.deezer_album_id IS NOT NULL\n"
        "    AND a.deezer_genres IS NOT NULL\n"
        ") TO STDOUT WITH (FORMAT csv, HEADER true);\n"
    )


def run_remote_sql(sql, remote_cmd=REMOTE_PSQL_PULL):
    """Feed ``sql`` to psql on the VPS via ssh stdin; return psql's stdout."""
    proc = subprocess.run(
        ["ssh", SSH_HOST, remote_cmd],
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"remote psql failed (exit {proc.returncode}):\n{proc.stderr.strip()}"
        )
    return proc.stdout


def pull(workdir, runner=run_remote_sql):
    """Write the three worklist CSVs into ``workdir``. Returns ``{file: rows}``."""
    os.makedirs(workdir, exist_ok=True)
    counts = {}
    for name, query in (
        (ALBUMS_TODO, build_albums_todo_query()),
        (TRACKS_TODO, build_tracks_todo_query()),
        (ALBUMS_KNOWN, build_albums_known_query()),
    ):
        text = runner(query)
        with open(os.path.join(workdir, name), "w", encoding="utf-8", newline="") as f:
            f.write(text)
        counts[name] = max(0, len(parse_rows(text)))
        print(f"[pull] {name}: {counts[name]} row(s)")
    return counts


def parse_rows(csv_text):
    return list(csv.DictReader(io.StringIO(csv_text)))


def _read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# ── Deezer client ─────────────────────────────────────────────────────────────


def http_get_json(url, timeout=15):
    """GET ``url`` and decode JSON (stdlib). Raises on a network/HTTP error."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


class DeezerClient:
    """Paced Deezer GET with quota back-off. Injectable transport/clock for tests.

    ``get(path)`` returns ``("ok", payload)``, ``("not_found", None)`` (Deezer error
    800 — definitive), ``("quota", None)`` (code 4 still returned after every
    retry), ``("error", None)`` (network / other Deezer error after retries).
    Only ``ok``/``not_found`` are definitive answers worth checkpointing.
    """

    def __init__(self, rate=DEFAULT_DEEZER_RATE, transport=http_get_json,
                 sleep=time.sleep, clock=time.monotonic):
        self.min_interval = 1.0 / rate if rate and rate > 0 else 0.0
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self._last = None
        self.calls = 0

    def _pace(self):
        if self._last is not None and self.min_interval:
            wait = self.min_interval - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.clock()

    def get(self, path):
        outcome = "error"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._pace()
            self.calls += 1
            try:
                data = self.transport(f"{DEEZER_API}{path}")
            except (urllib.error.URLError, OSError, ValueError):
                outcome = "error"
                self.sleep(NETWORK_BACKOFF_SECONDS * attempt)
                continue
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                code = err.get("code")
                if code == 4:
                    outcome = "quota"
                    self.sleep(QUOTA_BACKOFF_SECONDS * attempt)
                    continue
                if code == DEEZER_NOT_FOUND:
                    return "not_found", None
                return "error", None
            if not isinstance(data, dict):
                return "error", None
            return "ok", data
        return outcome, None


def album_genres(data):
    """Genre names of an /album/{id} payload — same semantics as the server's
    ``deezer_enrich.album_genres_from_payload`` (kept stdlib-local on purpose):
    None if no usable ``genres`` key, ``[]`` if empty, else ordered, deduped."""
    genres = data.get("genres") if isinstance(data, dict) else None
    if not isinstance(genres, dict) or not isinstance(genres.get("data"), list):
        return None
    names = []
    for item in genres["data"]:
        name = item.get("name") if isinstance(item, dict) else None
        name = name.strip() if isinstance(name, str) else ""
        if name and name not in names:
            names.append(name)
    return names


def album_fact(dz_album_id, data):
    return {
        "kind": "album",
        "deezer_album_id": str(dz_album_id),
        "album": {
            "id": str(dz_album_id),
            "title": data.get("title"),
            "record_type": data.get("record_type"),
            "release_date": data.get("release_date"),
            "label": data.get("label"),
            "genres": album_genres(data),
        },
    }


def track_album_fact(catalog_id, dz_track_id, dz_album_id):
    return {
        "kind": "track_album",
        "catalog_id": int(catalog_id),
        "deezer_track_id": str(dz_track_id),
        "deezer_album_id": str(dz_album_id),
    }


# ── checkpoint / state ────────────────────────────────────────────────────────


def shard_tag(shard):
    return "all" if shard is None else f"shard-{shard[0]}-of-{shard[1]}"


def load_state(out_dir):
    """Rebuild what is already done from EVERY output file of ``out_dir``.

    Returns ``(album_facts, albums_not_found, tracks_done)``: Deezer album ids with
    an album fact, Deezer album ids answered "not found" (definitive), and catalog
    ids fully handled. A malformed line is ignored (the run that wrote it may have
    been killed)."""
    album_facts, albums_not_found, tracks_done = set(), set(), set()
    for path in glob.glob(os.path.join(out_dir, "*.ndjson")):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("kind") == "album" and rec.get("deezer_album_id"):
                    album_facts.add(str(rec["deezer_album_id"]))
                elif rec.get("kind") == "track_album" and rec.get("catalog_id"):
                    tracks_done.add(str(rec["catalog_id"]))
    for path in glob.glob(os.path.join(out_dir, "*.done")):
        with open(path, encoding="utf-8") as f:
            for line in f:
                kind, _, value = line.strip().partition(":")
                if kind == "album" and value:
                    albums_not_found.add(value)
                elif kind == "track" and value:
                    tracks_done.add(value)
    return album_facts, albums_not_found, tracks_done


def in_shard(row_id, shard):
    if shard is None:
        return True
    m, n = shard
    return int(row_id) % n == m


# ── fetch ─────────────────────────────────────────────────────────────────────


def fetch(workdir, *, shard=None, limit=0, client=None):
    """Read the worklists, call Deezer, append facts to this shard's NDJSON.

    ``limit`` bounds the number of WORK ITEMS (albums + tracks) handled this run,
    0 = no bound. Returns the counters dict."""
    client = client or DeezerClient(
        rate=float(os.environ.get("DEEZER_RATE", DEFAULT_DEEZER_RATE))
    )
    out_dir = os.path.join(workdir, OUT_DIR)
    os.makedirs(out_dir, exist_ok=True)
    tag = shard_tag(shard)
    out_path = os.path.join(out_dir, f"{tag}.ndjson")
    done_path = os.path.join(out_dir, f"{tag}.done")

    album_facts, albums_not_found, tracks_done = load_state(out_dir)
    known = {
        str(r["deezer_album_id"]).strip()
        for r in _read_csv(os.path.join(workdir, ALBUMS_KNOWN))
        if r.get("deezer_album_id")
    }
    albums_todo = [
        r for r in _read_csv(os.path.join(workdir, ALBUMS_TODO))
        if in_shard(r["id"], shard)
    ]
    tracks_todo = [
        r for r in _read_csv(os.path.join(workdir, TRACKS_TODO))
        if in_shard(r["id"], shard)
    ]

    stats = {
        "albums_fetched": 0,
        "albums_skipped": 0,
        "albums_not_found": 0,
        "tracks_linked": 0,
        "tracks_skipped": 0,
        "tracks_not_found": 0,
        "tracks_no_album": 0,
        "quota_errors": 0,
        "network_errors": 0,
        "calls": 0,
    }
    handled = 0
    t0 = time.monotonic()

    with open(out_path, "a", encoding="utf-8") as out, open(
        done_path, "a", encoding="utf-8"
    ) as done:

        def emit(fact):
            out.write(json.dumps(fact, ensure_ascii=False) + "\n")
            out.flush()

        def mark(kind, value):
            done.write(f"{kind}:{value}\n")
            done.flush()

        def count_failure(outcome):
            stats["quota_errors" if outcome == "quota" else "network_errors"] += 1

        def read_album(dz_album_id):
            """Fetch + emit an album fact. True if the album is usable."""
            status, data = client.get(f"/album/{dz_album_id}")
            if status == "ok":
                emit(album_fact(dz_album_id, data))
                album_facts.add(dz_album_id)
                stats["albums_fetched"] += 1
                return True
            if status == "not_found":
                mark("album", dz_album_id)
                albums_not_found.add(dz_album_id)
                stats["albums_not_found"] += 1
                return False
            count_failure(status)
            return None  # transient: retried next run

        # (a) albums known to us, genres never read.
        for row in albums_todo:
            if limit and handled >= limit:
                break
            dz_album_id = str(row["deezer_album_id"]).strip()
            if (
                dz_album_id in album_facts
                or dz_album_id in albums_not_found
                or dz_album_id in known
            ):
                stats["albums_skipped"] += 1
                continue
            handled += 1
            read_album(dz_album_id)

        # (b) tracks with no album link: track → album → (album unless known).
        for row in tracks_todo:
            if limit and handled >= limit:
                break
            catalog_id = str(row["id"]).strip()
            dz_track_id = str(row["deezer_id"]).strip()
            if catalog_id in tracks_done:
                stats["tracks_skipped"] += 1
                continue
            handled += 1
            status, data = client.get(f"/track/{dz_track_id}")
            if status == "not_found":
                mark("track", catalog_id)
                tracks_done.add(catalog_id)
                stats["tracks_not_found"] += 1
                continue
            if status != "ok":
                count_failure(status)
                continue
            raw_album_id = (data.get("album") or {}).get("id")
            if not raw_album_id:
                mark("track", catalog_id)
                tracks_done.add(catalog_id)
                stats["tracks_no_album"] += 1
                continue
            dz_album_id = str(raw_album_id)
            if dz_album_id in album_facts or dz_album_id in known:
                # Read before (this run / an output file) or stored in prod: the
                # album is NEVER re-read — emit the link only.
                usable = True
            elif dz_album_id in albums_not_found:
                usable = False
            else:
                usable = read_album(dz_album_id)
                if usable is None:
                    continue  # transient album failure: track retried next run
            if usable:
                emit(track_album_fact(catalog_id, dz_track_id, dz_album_id))
                stats["tracks_linked"] += 1
            else:
                mark("track", catalog_id)
            tracks_done.add(catalog_id)

            if handled % 500 == 0:
                print(
                    f"[fetch {tag}] {handled} items, {client.calls} calls, "
                    f"{time.monotonic() - t0:.0f}s"
                )

    stats["calls"] = client.calls
    return stats


# ── push ──────────────────────────────────────────────────────────────────────


def build_import_command(apply):
    return REMOTE_IMPORT + (" --apply" if apply else "")


def collect_output(workdir):
    """Concatenate every out/*.ndjson (sorted) — album facts precede their links
    inside each file."""
    parts = []
    for path in sorted(glob.glob(os.path.join(workdir, OUT_DIR, "*.ndjson"))):
        with open(path, encoding="utf-8") as f:
            parts.append(f.read())
    return "".join(parts)


def push(workdir, apply, runner=None):
    """Pipe the collected NDJSON to the OPS import over ssh (dry-run by default)."""
    text = collect_output(workdir)
    if not text.strip():
        print("[push] nothing to import (no output NDJSON).")
        return ""
    cmd = build_import_command(apply)
    if runner is None:
        proc = subprocess.run(
            ["ssh", SSH_HOST, cmd],
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"remote import failed (exit {proc.returncode}):\n{proc.stderr.strip()}"
            )
        out = proc.stdout
    else:
        out = runner(text, cmd)
    print(out)
    if not apply:
        print(
            "=== DRY-RUN — nothing written. DUMP PROD (docs/restore.md), then "
            "re-run with --apply. ==="
        )
    return out


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--workdir", default=DEFAULT_WORKDIR)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("pull", help="read-only pull of the worklists (ssh psql)")
    p_fetch = sub.add_parser("fetch", help="call Deezer, append NDJSON facts")
    p_fetch.add_argument("--shard", default=None, help="M/N (id %% N == M)")
    p_fetch.add_argument("--limit", type=int, default=0, help="max work items")
    p_push = sub.add_parser("push", help="pipe the NDJSON to the OPS import")
    p_push.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "pull":
        pull(args.workdir)
    elif args.command == "fetch":
        stats = fetch(args.workdir, shard=parse_shard(args.shard), limit=args.limit)
        print("[fetch] " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    else:
        push(args.workdir, args.apply)


if __name__ == "__main__":
    main()
