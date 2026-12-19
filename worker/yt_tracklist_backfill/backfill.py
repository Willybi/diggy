#!/usr/bin/env python
"""C14.c L2 — local YouTube-tracklist linking tool. Runs on the HOST (PC), stdlib only.

Links the lines of the YouTube tracklists (parsed by ``workers.yt_tracklist``, L1)
to Deezer tracks — Beatport as an optional second resort — and produces a HUMAN
REVIEW file: the C14.c control checks ~200 links by hand (threshold: 95 % right)
before anything is written to prod. This tool writes NOTHING to the DB.

Shape copied from ``worker/set_artist_backfill/``: the host builds the PROD server
image (``server/Dockerfile``) + a thin package image ``FROM`` it, bind-mounts the
driver at ``/work`` and runs it in the container, so the parser AND the matchers
(``_search_deezer_async`` / ``_deezer_hit_matches``, ``_search_beatport_async``)
are byte-identical to the server code — zero re-implementation.

Sub-commands:

  * ``gate`` — over the gate corpus (``data/corpus_gate.ndjson``, 200 videos):
    runs the container driver (corpus on its stdin, NDJSON on its stdout), then
    writes into the work dir:
      - ``matches.ndjson`` — one record per tracklist line;
      - ``review.csv`` — a seeded random sample of N Deezer links + N' Beatport
        links to check by hand (UTF-8 BOM, ``;`` separator: opens as columns in a
        French Excel), ``verdict`` column to fill with OK/KO;
      - ``summary.txt`` (also printed) — videos with a tracklist, lines per kind,
        clean lines linked to Deezer (forward/reverse), Deezer misses rescued by
        Beatport, ``none``, errors.
  * ``regate`` — OFFLINE re-application of the version guard
    (``workers.yt_tracklist.version_compatible``, correctif 1) on an EXISTING
    ``matches.ndjson``: no container, no API call. A link the guard refuses
    becomes ``none`` (the refused link is kept under ``version_rejected_link``).
    Writes next to the input ``matches_regated.ndjson``, ``summary_regated.txt``
    and a NEW review sample ``review_regated.csv`` (fixed seed, among the KEPT
    links) — never ``review.csv``, which may already hold hand verdicts. NB: a
    live run would, after a refused Deezer hit, still try the other orientation
    and Beatport; offline, the line just becomes ``none`` (a lower bound).
    The guard is imported from ``server/workers/yt_tracklist.py`` (stdlib only,
    no server dependency), put on ``sys.path`` lazily.
  * ``lines`` — the STOCK catch-up (C14.c L5b), in two steps:
      - ``lines --pull`` extracts from prod, READ-ONLY (``ssh diggy-vps … psql``
        COPY, like ``set_artist_backfill``), the community lines eligible to the
        nightly ``match_community_tracklists`` — EXACTLY its criteria
        (:func:`build_lines_pull_query`) — into ``lines_pull.ndjson``
        (``set_track_id, set_id, position, raw_artist, raw_title``). ``--limit``
        (lines, rounded UP to whole sets: a set is never split), ``--after-set-id``
        and ``--shard M/N`` (``set_id % N``) window a salvo.
      - ``lines --input <ndjson>`` runs the container driver in ``lines`` mode and
        APPENDS its results to ``lines_matches.ndjson`` (Deezer hits carry their
        full ``/track`` payload, Beatport hits their normalized payload). Resumable:
        a set whose every line got a non-error result is checkpointed
        (``lines_done_set_ids.txt``) and skipped next time, and a line already
        resolved in ``lines_matches.ndjson`` is never searched again.
    The WRITE is the OPS script ``server/api/scripts/import_community_matches.py``
    fed ``lines_matches.ndjson`` over ssh (see the README) — this tool never writes
    to the DB.

Beatport (``--beatport``) uses the account credentials ``BEATPORT_USERNAME`` /
``BEATPORT_PASSWORD`` taken from YOUR environment and forwarded to the container by
NAME (never on a command line or in a file). The quota is the ACCOUNT's, SHARED
with the VPS hourly drain, and the daily cap is NOT enforced locally.

Usage (from the repo root):
    python worker/yt_tracklist_backfill/backfill.py gate --corpus worker/yt_tracklist_backfill/data/corpus_gate.ndjson
    python worker/yt_tracklist_backfill/backfill.py gate --corpus … --beatport --review 200 --review-beatport 50
    python worker/yt_tracklist_backfill/backfill.py gate --corpus … --reuse-matches   # re-sample only
    python worker/yt_tracklist_backfill/backfill.py regate --matches worker/yt_tracklist_backfill/data/matches.ndjson
    python worker/yt_tracklist_backfill/backfill.py lines --pull --limit 3000 --shard 0/4
    python worker/yt_tracklist_backfill/backfill.py lines --input worker/yt_tracklist_backfill/data/lines_pull.ndjson [--beatport]
"""

import argparse
import csv
import functools
import io
import json
import os
import random
import shutil
import subprocess
import sys
from collections import Counter

print = functools.partial(print, flush=True)  # noqa: A001

SERVER_IMAGE = "diggy-yt-tracklist-server"
IMAGE = "diggy-yt-tracklist-backfill"

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(PKG_DIR))
SERVER_DIR = os.path.join(REPO_ROOT, "server")
SERVER_DOCKERFILE = os.path.join(SERVER_DIR, "Dockerfile")
DEFAULT_WORKDIR = os.path.join(PKG_DIR, "data")

MATCHES_FILE = "matches.ndjson"
REVIEW_FILE = "review.csv"
SUMMARY_FILE = "summary.txt"
STATS_FILE = "driver_stats.json"
CORPUS_FILE = "corpus_gate.ndjson"
REGATED_MATCHES_FILE = "matches_regated.ndjson"
REGATED_REVIEW_FILE = "review_regated.csv"
REGATED_SUMMARY_FILE = "summary_regated.txt"

DEFAULT_REVIEW = 200
DEFAULT_REVIEW_BEATPORT = 50
DEFAULT_SEED = 14  # fixed: the same matches always give the same review sample
DEFAULT_DEEZER_RATE = 1.0  # residential-IP pace (C9 lesson), passed as DEEZER_RATE
DEFAULT_DEEZER_CONCURRENCY = 5

# Forwarded by NAME only (``docker run -e NAME``): the value never hits argv/logs.
BEATPORT_PASSTHROUGH_ENV = ("BEATPORT_USERNAME", "BEATPORT_PASSWORD", "BEATPORT_RATE")

REVIEW_FIELDS = [
    "set_title",
    "raw",
    "plateforme",
    "matched_artist",
    "matched_title",
    "lien",
    "verdict",
    "commentaire",
]
REVIEW_DELIMITER = ";"

# matches.ndjson keys, in the documented order (extra keys follow).
MATCH_FIELDS = [
    "set_id",
    "video_id",
    "group",
    "position",
    "raw",
    "left",
    "right",
    "kind",
    "status",
    "orientation",
    "deezer_track_id",
    "beatport_id",
    "matched_artist",
    "matched_title",
    "version_rejected",
]


def _configure_stdout():
    """UTF-8 stdout/stderr with a lossy fallback (Windows cp1252 consoles)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def load_corpus_info(corpus_text):
    """Corpus NDJSON → ``{"titles": {set_id: title}, "videos_by_group": Counter}``."""
    titles, by_group = {}, Counter()
    for raw in corpus_text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        by_group[rec.get("group") or "?"] += 1
        if rec.get("set_id") is not None:
            titles[rec["set_id"]] = rec.get("set_title") or ""
    return {"titles": titles, "videos_by_group": by_group}


def parse_matches(ndjson_text):
    """Driver NDJSON → ``(records, malformed)`` (bad lines counted, skipped)."""
    records, malformed = [], 0
    for raw in ndjson_text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(rec, dict) or "status" not in rec:
            malformed += 1
            continue
        records.append(rec)
    return records, malformed


def _sort_key(rec):
    return (str(rec.get("set_id")), str(rec.get("video_id")), rec.get("position") or 0)


def order_matches(records):
    """Stable reading order (set, video, position) — the driver emits out of order."""
    return sorted(records, key=_sort_key)


def sample_review(records, n_deezer, n_beatport, seed=DEFAULT_SEED):
    """Seeded random sample: ``n_deezer`` Deezer links then ``n_beatport`` Beatport.

    Deterministic for a given (record set, seed): each population is put in a
    stable order first, so the driver's completion order never changes the sample.
    """
    rng = random.Random(seed)
    out = []
    for status, n in (("deezer", n_deezer), ("beatport", n_beatport)):
        pop = order_matches([r for r in records if r.get("status") == status])
        if n > 0 and pop:
            picked = rng.sample(range(len(pop)), min(n, len(pop)))
            out.extend(pop[i] for i in sorted(picked))
    return out


def review_link(rec):
    """Public track URL of a linked record, else ``""``."""
    if rec.get("status") == "deezer" and rec.get("deezer_track_id"):
        return f"https://www.deezer.com/track/{rec['deezer_track_id']}"
    if rec.get("status") == "beatport" and rec.get("beatport_id"):
        return f"https://www.beatport.com/track/-/{rec['beatport_id']}"
    return ""


def review_rows(sample, titles):
    """Review CSV rows (dicts on :data:`REVIEW_FIELDS`)."""
    return [
        {
            "set_title": titles.get(rec.get("set_id"), ""),
            "raw": rec.get("raw") or "",
            "plateforme": rec.get("status"),
            "matched_artist": rec.get("matched_artist") or "",
            "matched_title": rec.get("matched_title") or "",
            "lien": review_link(rec),
            "verdict": "",
            "commentaire": "",
        }
        for rec in sample
    ]


def write_review_csv(path, rows):
    """UTF-8 WITH BOM (Excel detects the encoding), ``;``-separated."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=REVIEW_FIELDS, delimiter=REVIEW_DELIMITER)
        writer.writeheader()
        writer.writerows(rows)


def write_matches(path, records):
    """Ordered NDJSON, documented keys first."""
    with open(path, "w", encoding="utf-8") as f:
        for rec in order_matches(records):
            ordered = {k: rec.get(k) for k in MATCH_FIELDS}
            ordered.update({k: v for k, v in rec.items() if k not in ordered})
            f.write(json.dumps(ordered, ensure_ascii=False) + "\n")


def version_rejected_totals(records):
    """``(deezer, beatport)`` hits discarded by the version guard over ``records``.

    Reads ``version_rejected_by``; a record predating the guard counts 0.
    """
    rej_dz = rej_bp = 0
    for rec in records:
        by = rec.get("version_rejected_by") or {}
        rej_dz += int(by.get("deezer") or 0)
        rej_bp += int(by.get("beatport") or 0)
    return rej_dz, rej_bp


def _version_guard():
    """``(TracklistLine, candidate_pairs, version_compatible)`` from the L1 module.

    ``server/workers/yt_tracklist.py`` is stdlib-only (and ``workers/__init__`` is
    empty), so the host imports it straight from the repo — no container needed.
    """
    if SERVER_DIR not in sys.path:
        sys.path.insert(0, SERVER_DIR)
    from workers.yt_tracklist import TracklistLine, candidate_pairs, version_compatible

    return TracklistLine, candidate_pairs, version_compatible


def retained_title(rec, line_cls, pairs_fn):
    """TITLE side of the search pair that produced a linked record, else ``None``.

    Rebuilt exactly like ``match_line``: ``candidate_pairs`` of the line, forward
    = pair 0, reverse = pair 1 (sides cleaned the same way as the live search).
    """
    line = line_cls(
        position=rec.get("position") or 0,
        timecode_ms=None,
        left=rec.get("left"),
        right=rec.get("right"),
        raw=rec.get("raw") or "",
        kind=rec.get("kind") or "",
    )
    pairs = pairs_fn(line)
    if not pairs:
        return None
    idx = 1 if rec.get("orientation") == "reverse" else 0
    return pairs[idx][1]


def regate_records(records, guard=None):
    """Re-apply the version guard offline; returns ``(new_records, rejected_count)``.

    A ``deezer``/``beatport`` record whose hit is not ``version_compatible`` with
    its retained title becomes ``status="none"`` (ids/orientation/matched_* reset,
    ``version_rejected`` +1, the refused link kept under ``version_rejected_link``).
    Every other record is copied unchanged. Input records are never mutated.
    """
    line_cls, pairs_fn, compatible = guard or _version_guard()
    out, rejected = [], Counter()
    for rec in records:
        new = dict(rec)
        status = rec.get("status")
        if status in ("deezer", "beatport"):
            title = retained_title(rec, line_cls, pairs_fn)
            if title is None or not compatible(title, rec.get("matched_title") or ""):
                by = dict(rec.get("version_rejected_by") or {"deezer": 0, "beatport": 0})
                by[status] = int(by.get(status) or 0) + 1
                new.update(
                    {
                        "status": "none",
                        "orientation": None,
                        "deezer_track_id": None,
                        "beatport_id": None,
                        "matched_artist": None,
                        "matched_title": None,
                        "version_rejected": int(rec.get("version_rejected") or 0) + 1,
                        "version_rejected_by": by,
                        "version_rejected_link": {
                            "status": status,
                            "orientation": rec.get("orientation"),
                            "deezer_track_id": rec.get("deezer_track_id"),
                            "beatport_id": rec.get("beatport_id"),
                            "matched_artist": rec.get("matched_artist"),
                            "matched_title": rec.get("matched_title"),
                        },
                    }
                )
                rejected[status] += 1
        out.append(new)
    return out, rejected


def _pct(part, whole):
    return f"{100.0 * part / whole:.1f} %" if whole else "n/a"


def build_summary(records, corpus_info=None, driver_stats=None, malformed=0):
    """Human summary of a gate run (French, operator-facing)."""
    corpus_info = corpus_info or {"titles": {}, "videos_by_group": Counter()}
    by_group = corpus_info["videos_by_group"]
    videos = {}
    for rec in records:
        videos.setdefault(rec.get("video_id"), (rec.get("group") or "?", rec.get("origin")))
    vid_group = Counter(g for g, _ in videos.values())
    vid_origin = Counter(o or "?" for _, o in videos.values())

    kinds = Counter(r.get("kind") for r in records)
    clean = [r for r in records if r.get("kind") == "clean"]
    status = Counter(r.get("status") for r in clean)
    orient = Counter(r.get("orientation") for r in clean if r.get("status") == "deezer")
    searched = [r for r in clean if r.get("status") != "skipped"]
    bp_tried = [r for r in clean if r.get("beatport_tried")]
    bp_rescued = sum(1 for r in bp_tried if r.get("status") == "beatport")
    errors = Counter(r.get("error") or "?" for r in records if r.get("status") == "error")

    out = ["=== C14.c L2 — rattachement des tracklists YouTube (gate) ==="]
    total_videos = sum(by_group.values())
    if total_videos:
        groups = ", ".join(f"{g}={n}" for g, n in sorted(by_group.items()))
        out.append(f"Vidéos du corpus : {total_videos} ({groups})")
    with_tl = ", ".join(f"{g}={n}" for g, n in sorted(vid_group.items()))
    origins = ", ".join(f"{o}={n}" for o, n in sorted(vid_origin.items()))
    out.append(
        f"Vidéos avec tracklist : {len(videos)} "
        f"({_pct(len(videos), total_videos)} ; {with_tl or '-'} ; source : {origins or '-'})"
    )
    out.append(
        f"Lignes : {len(records)} — "
        + ", ".join(f"{k}={kinds.get(k, 0)}" for k in ("clean", "id", "unsplit"))
    )
    out.append(f"Lignes clean : {len(clean)} (dont {status.get('skipped', 0)} sans paire cherchable)")
    out.append(
        f"  rattachées Deezer : {status.get('deezer', 0)} ({_pct(status.get('deezer', 0), len(searched))} "
        f"des clean cherchées) — forward {orient.get('forward', 0)}, reverse {orient.get('reverse', 0)}"
    )
    if (driver_stats or {}).get("beatport_enabled") or bp_tried:
        out.append(
            f"  échecs Deezer rattrapés par Beatport : {bp_rescued} / {len(bp_tried)} "
            f"tentés ({_pct(bp_rescued, len(bp_tried))})"
        )
    else:
        out.append("  Beatport : non activé (--beatport)")
    out.append(f"  aucun rattachement (none) : {status.get('none', 0)}")
    rej_dz, rej_bp = version_rejected_totals(records)
    out.append(
        f"  hits écartés par le garde-fou de version : {rej_dz + rej_bp} "
        f"(Deezer {rej_dz} / Beatport {rej_bp})"
    )
    n_err = sum(errors.values())
    if n_err:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(errors.items()))
        out.append(f"Erreurs (panne, ni none ni rattachées — à relancer) : {n_err} ({detail})")
    else:
        out.append("Erreurs : 0")
    stop = (driver_stats or {}).get("beatport_stop_reason")
    if stop:
        out.append(f"⚠ Beatport ARRÊTÉ en cours de run : {stop} (le reste n'a vu que Deezer)")
    if malformed:
        out.append(f"Lignes NDJSON illisibles ignorées : {malformed}")
    return "\n".join(out) + "\n"


def build_docker_run_cmd(
    workdir, mode, *, beatport, deezer_rate, deezer_concurrency, stats_file=STATS_FILE
):
    """``docker run`` argv of the driver (stdin = input NDJSON, stdout = matches).

    No Redis in the local container: a fast-refusing address makes the shared
    rate windows fail open at once (same trick as the sibling tools).
    """
    cmd = [
        "docker", "run", "--rm", "-i",
        "-v", f"{workdir}:/work",
        "-e", "REDIS_URL=redis://127.0.0.1:1/0",
        "-e", f"DEEZER_RATE={deezer_rate}",
        "-e", f"DEEZER_CONCURRENCY={deezer_concurrency}",
    ]
    if beatport:
        for name in BEATPORT_PASSTHROUGH_ENV:
            cmd += ["-e", name]
    cmd += [IMAGE, "python", "/work/match_driver.py", mode, "--stats", f"/work/{stats_file}"]
    if beatport:
        cmd.append("--beatport")
    return cmd


# ── lines (stock catch-up, L5b) — pure helpers ───────────────────────────────

SSH_HOST = "diggy-vps"
# Read path: -q keeps the COPY stream clean (CSV only on stdout). Same channel as
# worker/set_artist_backfill.
REMOTE_PSQL_PULL = (
    "cd /root/diggy && docker compose exec -T postgres "
    "sh -c 'psql -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" -q -f -'"
)

LINES_PULL_FILE = "lines_pull.ndjson"
LINES_INPUT_FILE = "lines_input.ndjson"
LINES_RAW_FILE = "lines_matches.raw.ndjson"
LINES_MATCHES_FILE = "lines_matches.ndjson"
LINES_CHECKPOINT_FILE = "lines_done_set_ids.txt"
LINES_STATS_FILE = "lines_driver_stats.json"
LINES_IMPORT_FILE = "lines_import.ndjson"
# Statuses sent to the OPS write by --export. ``none`` is left out by default: the
# write would stamp ``match_attempted_at`` and park the line for 365 days, so a
# Deezer-only pass would rob it of its Beatport second chance. ``error`` is never
# exported (the OPS script ignores it anyway).
EXPORT_STATUSES = ("deezer", "beatport", "skipped")


def export_import_records(records, include_none=False):
    """Records of ``lines_matches.ndjson`` to hand to ``import_community_matches``."""
    keep = set(EXPORT_STATUSES) | ({"none"} if include_none else set())
    return [r for r in records if r.get("status") in keep]

# The nightly task's re-search window (tasks/yt_tracklists.DEFAULT_RELINK_DAYS).
RELINK_DAYS = 365
# COPY NULL marker: distinguishes a NULL raw_title from an empty one (the OPS
# freshness guard compares raw_artist/raw_title EXACTLY).
COPY_NULL = "\\N"
PULL_FIELDS = ("set_track_id", "set_id", "position", "raw_artist", "raw_title")


def parse_shard(spec):
    """``"M/N"`` → ``(m, n)``, ``None`` for a falsy spec; ``ValueError`` if malformed."""
    if not spec:
        return None
    parts = str(spec).split("/")
    if len(parts) != 2:
        raise ValueError(f"--shard doit être 'M/N', reçu {spec!r}")
    m, n = int(parts[0]), int(parts[1])
    if n < 1 or not (0 <= m < n):
        raise ValueError(f"--shard M/N exige 0 <= M < N et N >= 1, reçu {spec!r}")
    return m, n


def build_lines_pull_query(limit=0, after_set_id=0, shard=None, relink_days=RELINK_DAYS):
    """COPY query of the community lines eligible to ``match_community_tracklists``.

    EXACTLY the task's criteria (``_eligible_lines_stmt``): set
    ``tracklist_source='community'``, ``catalog_id IS NULL``, ``is_id IS NOT
    TRUE``, ``raw_artist IS NOT NULL``, ``match_attempted_at`` NULL or older than
    ``relink_days``. Ordered by ``set_id, position, id`` (a forward keyset on the
    set: ``after_set_id`` resumes, ``shard`` = ``set_id % N``). ``limit`` counts
    LINES but is rounded up to whole sets (a set is never split across salvos).
    """
    where = (
        "    WHERE s.tracklist_source = 'community'\n"
        "      AND st.catalog_id IS NULL\n"
        "      AND st.is_id IS NOT TRUE\n"
        "      AND st.raw_artist IS NOT NULL\n"
        "      AND (st.match_attempted_at IS NULL\n"
        f"           OR st.match_attempted_at < now() - interval '{int(relink_days)} days')\n"
    )
    if after_set_id:
        where += f"      AND st.set_id > {int(after_set_id)}\n"
    if shard is not None:
        m, n = shard
        where += f"      AND st.set_id % {int(n)} = {int(m)}\n"
    eligible = (
        "  SELECT st.id AS set_track_id, st.set_id, st.position, st.raw_artist, st.raw_title\n"
        "    FROM set_tracks st\n"
        "    JOIN sets s ON s.id = st.set_id\n"
        f"{where}"
    )
    if limit:
        body = (
            "  WITH eligible AS (\n"
            f"{eligible}"
            "  ), per_set AS (\n"
            "    SELECT set_id, count(*) AS n,\n"
            "           sum(count(*)) OVER (ORDER BY set_id) - count(*) AS before\n"
            "      FROM eligible GROUP BY set_id\n"
            "  )\n"
            "  SELECT e.* FROM eligible e\n"
            "    JOIN per_set p ON p.set_id = e.set_id\n"
            f"   WHERE p.before < {int(limit)}\n"
            "   ORDER BY e.set_id, e.position, e.set_track_id\n"
        )
    else:
        body = f"{eligible}    ORDER BY st.set_id, st.position, st.id\n"
    return (
        "COPY (\n"
        f"{body}"
        f") TO STDOUT WITH (FORMAT csv, HEADER true, NULL '{COPY_NULL}');\n"
    )


def _csv_value(value):
    return None if value == COPY_NULL else value


def _csv_int(value):
    value = _csv_value(value)
    return int(value) if value not in (None, "") else None


def parse_pull_csv(csv_text):
    """COPY CSV of :func:`build_lines_pull_query` → pull records (dicts).

    ``\\N`` → None (NULL), ``""`` stays an empty string; ids/position → int.
    """
    out = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        out.append(
            {
                "set_track_id": _csv_int(row["set_track_id"]),
                "set_id": _csv_int(row["set_id"]),
                "position": _csv_int(row["position"]),
                "raw_artist": _csv_value(row["raw_artist"]),
                "raw_title": _csv_value(row["raw_title"]),
            }
        )
    return out


def read_ndjson(path):
    """Records (dicts) of an NDJSON file; missing file = []; bad lines skipped."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def write_ndjson(path, records, mode="w"):
    with open(path, mode, encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_checkpoint(path):
    """Checkpointed set ids (ints); missing file = empty set."""
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as f:
        return {int(x) for x in (line.strip() for line in f) if x.isdigit()}


def append_checkpoint(path, ids):
    if not ids:
        return
    with open(path, "a", encoding="utf-8") as f:
        for sid in sorted(ids):
            f.write(f"{sid}\n")


def resolved_line_ids(match_records):
    """``set_track_id`` of every line already resolved (status != error)."""
    return {
        r.get("set_track_id")
        for r in match_records
        if r.get("status") != "error" and r.get("set_track_id") is not None
    }


def filter_pending(pull_records, done_sets, resolved_lines):
    """Pull records still to search: set not checkpointed, line not resolved."""
    return [
        r
        for r in pull_records
        if r.get("set_id") not in done_sets and r.get("set_track_id") not in resolved_lines
    ]


def completed_sets(pull_records, match_records):
    """Set ids whose EVERY pulled line has a non-error result in ``match_records``."""
    ok = resolved_line_ids(match_records)
    by_set = {}
    for r in pull_records:
        by_set.setdefault(r.get("set_id"), []).append(r.get("set_track_id"))
    return {sid for sid, ids in by_set.items() if sid is not None and all(i in ok for i in ids)}


def build_lines_summary(records, stats=None, *, checkpointed=0, pending=0):
    """Human summary of a ``lines`` salvo (French, operator-facing)."""
    status = Counter(r.get("status") for r in records)
    errors = Counter(r.get("error") or "?" for r in records if r.get("status") == "error")
    out = ["=== C14.c L5b — rattachement du stock (lines) ==="]
    out.append(f"Lignes cherchées : {len(records)} (sur {pending} en attente)")
    for key in ("deezer", "beatport", "none", "skipped", "error"):
        out.append(f"  {key:<9}: {status.get(key, 0)}")
    if errors:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(errors.items()))
        out.append(f"  détail error (ligne laissée éligible, à relancer) : {detail}")
    rejected = sum(int(r.get("version_rejected") or 0) for r in records)
    out.append(f"  hits écartés par le garde-fou de version : {rejected}")
    stop = (stats or {}).get("beatport_stop_reason")
    if stop:
        out.append(f"⚠ Beatport ARRÊTÉ en cours de run : {stop} (lignes non reliées par Deezer → error)")
    out.append(f"Sets entièrement résolus, checkpointés : {checkpointed}")
    return "\n".join(out) + "\n"


def build_import_command(apply):
    """Remote command feeding ``lines_matches.ndjson`` to the OPS import script."""
    flag = " --apply" if apply else ""
    return (
        "cd /root/diggy && docker compose exec -T api "
        f"python scripts/import_community_matches.py{flag}"
    )


def beatport_credentials_missing(environ=None):
    environ = os.environ if environ is None else environ
    return [
        n for n in ("BEATPORT_USERNAME", "BEATPORT_PASSWORD") if not (environ.get(n) or "").strip()
    ]


# ── side effects ─────────────────────────────────────────────────────────────


def _docker_build():
    """Build the prod server image, then the thin package image FROM it."""
    print(f"[build] docker build -t {SERVER_IMAGE} (server/Dockerfile) ...")
    subprocess.run(
        ["docker", "build", "-t", SERVER_IMAGE, "-f", SERVER_DOCKERFILE, SERVER_DIR],
        check=True,
    )
    print(f"[build] docker build -t {IMAGE} (FROM {SERVER_IMAGE}) ...")
    subprocess.run(
        ["docker", "build", "-t", IMAGE, "--build-arg", f"SERVER_IMAGE={SERVER_IMAGE}", PKG_DIR],
        check=True,
    )


def _run_driver(workdir, corpus_path, args):
    shutil.copy2(os.path.join(PKG_DIR, "match_driver.py"), os.path.join(workdir, "match_driver.py"))
    raw_path = os.path.join(workdir, "matches.raw.ndjson")
    cmd = build_docker_run_cmd(
        workdir,
        "gate",
        beatport=args.beatport,
        deezer_rate=args.deezer_rate,
        deezer_concurrency=args.deezer_concurrency,
    )
    with open(corpus_path, "rb") as fin, open(raw_path, "wb") as fout:
        proc = subprocess.run(cmd, stdin=fin, stdout=fout)
    if proc.returncode != 0:
        # The NDJSON is streamed: a killed run still leaves its lines. Report and go on.
        print(f"[driver] exit {proc.returncode} — résultats PARTIELS, voir les logs ci-dessus")
    return raw_path


def cmd_gate(args):
    workdir = os.path.abspath(args.workdir)
    os.makedirs(workdir, exist_ok=True)
    corpus_path = os.path.abspath(args.corpus)
    if not os.path.exists(corpus_path):
        sys.exit(f"corpus introuvable : {corpus_path}")
    with open(corpus_path, encoding="utf-8") as f:
        corpus_info = load_corpus_info(f.read())

    raw_path = os.path.join(workdir, "matches.raw.ndjson")
    if args.reuse_matches:
        if not os.path.exists(raw_path):
            sys.exit(f"--reuse-matches : pas de {raw_path} d'un run précédent")
        print(f"[reuse] {raw_path} (pas de run conteneur)")
    else:
        if args.beatport:
            missing = beatport_credentials_missing()
            if missing:
                sys.exit(f"--beatport : variables absentes de l'environnement : {', '.join(missing)}")
        if not args.skip_build:
            _docker_build()
        raw_path = _run_driver(workdir, corpus_path, args)

    with open(raw_path, encoding="utf-8") as f:
        records, malformed = parse_matches(f.read())
    stats = None
    stats_path = os.path.join(workdir, STATS_FILE)
    if os.path.exists(stats_path):
        with open(stats_path, encoding="utf-8") as f:
            stats = json.load(f)

    write_matches(os.path.join(workdir, MATCHES_FILE), records)
    sample = sample_review(records, args.review, args.review_beatport, args.seed)
    write_review_csv(
        os.path.join(workdir, REVIEW_FILE), review_rows(sample, corpus_info["titles"])
    )
    summary = build_summary(records, corpus_info, stats, malformed)
    summary += (
        f"Revue : {sum(1 for r in sample if r['status'] == 'deezer')} lien(s) Deezer + "
        f"{sum(1 for r in sample if r['status'] == 'beatport')} Beatport tirés "
        f"(graine {args.seed}) → {os.path.join(workdir, REVIEW_FILE)}\n"
    )
    with open(os.path.join(workdir, SUMMARY_FILE), "w", encoding="utf-8") as f:
        f.write(summary)
    print("\n" + summary)


def cmd_regate(args):
    matches_path = os.path.abspath(args.matches)
    if not os.path.exists(matches_path):
        sys.exit(f"--matches introuvable : {matches_path}")
    outdir = os.path.dirname(matches_path)
    with open(matches_path, encoding="utf-8") as f:
        records, malformed = parse_matches(f.read())

    corpus_path = os.path.abspath(args.corpus) if args.corpus else os.path.join(outdir, CORPUS_FILE)
    corpus_info = None
    if os.path.exists(corpus_path):
        with open(corpus_path, encoding="utf-8") as f:
            corpus_info = load_corpus_info(f.read())
    else:
        print(f"[regate] corpus absent ({corpus_path}) : titres de sets vides dans la revue")
    stats = None
    stats_path = os.path.join(outdir, STATS_FILE)
    if os.path.exists(stats_path):
        with open(stats_path, encoding="utf-8") as f:
            stats = json.load(f)

    regated, rejected = regate_records(records)
    write_matches(os.path.join(outdir, REGATED_MATCHES_FILE), regated)
    sample = sample_review(regated, args.review, args.review_beatport, args.seed)
    titles = (corpus_info or {}).get("titles", {})
    review_path = os.path.join(outdir, REGATED_REVIEW_FILE)
    write_review_csv(review_path, review_rows(sample, titles))

    summary = build_summary(regated, corpus_info, stats, malformed)
    summary = summary.replace("(gate) ===", "(gate, regate hors ligne) ===", 1)
    summary += (
        f"Regate hors ligne de {matches_path} : {sum(rejected.values())} lien(s) écarté(s) "
        f"(Deezer {rejected.get('deezer', 0)} / Beatport {rejected.get('beatport', 0)}) → none. "
        "Borne basse : un run réel tenterait encore l'autre orientation puis Beatport.\n"
        f"Revue : {sum(1 for r in sample if r['status'] == 'deezer')} lien(s) Deezer + "
        f"{sum(1 for r in sample if r['status'] == 'beatport')} Beatport tirés parmi les liens "
        f"GARDÉS (graine {args.seed}) → {review_path}\n"
    )
    with open(os.path.join(outdir, REGATED_SUMMARY_FILE), "w", encoding="utf-8") as f:
        f.write(summary)
    print("\n" + summary)


def run_remote_sql(remote_cmd, sql):
    """Feed ``sql`` to psql on the VPS via ssh stdin; return psql's stdout."""
    proc = subprocess.run(
        ["ssh", SSH_HOST, remote_cmd],
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql distant en échec (exit {proc.returncode}) :\n{proc.stderr.strip()}")
    return proc.stdout


def lines_pull(workdir, *, limit=0, after_set_id=0, shard=None, runner=run_remote_sql):
    """Extract the eligible lines (read-only) into ``lines_pull.ndjson``. Returns them."""
    sql = build_lines_pull_query(limit, after_set_id, shard)
    records = parse_pull_csv(runner(REMOTE_PSQL_PULL, sql))
    write_ndjson(os.path.join(workdir, LINES_PULL_FILE), records)
    return records


def _run_lines_driver(workdir, input_path, args):
    shutil.copy2(os.path.join(PKG_DIR, "match_driver.py"), os.path.join(workdir, "match_driver.py"))
    raw_path = os.path.join(workdir, LINES_RAW_FILE)
    cmd = build_docker_run_cmd(
        workdir,
        "lines",
        beatport=args.beatport,
        deezer_rate=args.deezer_rate,
        deezer_concurrency=args.deezer_concurrency,
        stats_file=LINES_STATS_FILE,
    )
    with open(input_path, "rb") as fin, open(raw_path, "wb") as fout:
        proc = subprocess.run(cmd, stdin=fin, stdout=fout)
    if proc.returncode != 0:
        # Streamed NDJSON: a killed run still leaves its lines, merged below.
        print(f"[driver] exit {proc.returncode} — résultats PARTIELS, voir les logs ci-dessus")
    return raw_path


def lines_match(workdir, input_path, args, *, driver=_run_lines_driver):
    """One ``lines --input`` salvo: filter → driver → append + checkpoint. Returns the summary."""
    pull_records = read_ndjson(input_path)
    matches_path = os.path.join(workdir, LINES_MATCHES_FILE)
    checkpoint_path = os.path.join(workdir, LINES_CHECKPOINT_FILE)
    done = load_checkpoint(checkpoint_path)
    pending = filter_pending(pull_records, done, resolved_line_ids(read_ndjson(matches_path)))
    if args.limit:
        pending = pending[: args.limit]
    print(
        f"[lines] {len(pull_records)} ligne(s) en entrée, {len(pending)} à chercher "
        f"({len(done)} set(s) déjà checkpointé(s))"
    )
    if not pending:
        return "Rien à chercher : tout est déjà résolu (checkpoint).\n"

    staged = os.path.join(workdir, LINES_INPUT_FILE)
    write_ndjson(staged, pending)
    raw_path = driver(workdir, staged, args)
    new_records = [r for r in read_ndjson(raw_path) if r.get("set_track_id") is not None]
    write_ndjson(matches_path, new_records, mode="a")

    all_records = read_ndjson(matches_path)
    newly_done = completed_sets(pull_records, all_records) - done
    append_checkpoint(checkpoint_path, newly_done)

    stats = None
    stats_path = os.path.join(workdir, LINES_STATS_FILE)
    if os.path.exists(stats_path):
        with open(stats_path, encoding="utf-8") as f:
            stats = json.load(f)
    summary = build_lines_summary(
        new_records, stats, checkpointed=len(newly_done), pending=len(pending)
    )
    summary += (
        f"Résultats ajoutés à {matches_path}. Écriture : lines --export (sans les none), puis "
        f'ssh {SSH_HOST} "{build_import_command(False)}" < {os.path.join(workdir, LINES_IMPORT_FILE)}  '
        "(dry-run ; relire l'échantillon, DUMP PROD, puis le même avec --apply)\n"
    )
    return summary


def cmd_lines(args):
    workdir = os.path.abspath(args.workdir)
    os.makedirs(workdir, exist_ok=True)
    if args.export:
        matches_path = os.path.join(workdir, LINES_MATCHES_FILE)
        if not os.path.exists(matches_path):
            sys.exit(f"--export : {matches_path} introuvable (lancer une salve --input d'abord)")
        records = read_ndjson(matches_path)
        kept = export_import_records(records, include_none=args.include_none)
        out = os.path.join(workdir, LINES_IMPORT_FILE)
        write_ndjson(out, kept)
        counts = {}
        for r in kept:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(
            f"[export] {len(kept)} enregistrement(s) sur {len(records)} → {out} {counts}"
            + ("" if args.include_none else " (none exclus : ils restent éligibles pour Beatport)")
        )
        print(f'Dry-run : ssh {SSH_HOST} "{build_import_command(False)}" < {out}')
        return
    if args.pull:
        try:
            shard = parse_shard(args.shard)
        except ValueError as e:
            sys.exit(str(e))
        print(
            f"[pull] extraction LECTURE SEULE des lignes éligibles (limit={args.limit or 'aucune'}, "
            f"after_set_id={args.after_set_id or 'aucun'}, shard={args.shard or 'aucun'}) ..."
        )
        records = lines_pull(
            workdir, limit=args.limit, after_set_id=args.after_set_id, shard=shard
        )
        n_sets = len({r["set_id"] for r in records})
        last = max((r["set_id"] for r in records), default=None)
        print(
            f"[pull] {len(records)} ligne(s) sur {n_sets} set(s) → "
            f"{os.path.join(workdir, LINES_PULL_FILE)}"
            + (f" (dernier set_id : {last}, pour --after-set-id)" if last is not None else "")
        )
        return
    if not args.input:
        sys.exit("lines : préciser --pull (extraction prod), --input <ndjson> (recherche) ou --export")
    input_path = os.path.abspath(args.input)
    if not os.path.exists(input_path):
        sys.exit(f"--input introuvable : {input_path}")
    if args.beatport:
        missing = beatport_credentials_missing()
        if missing:
            sys.exit(f"--beatport : variables absentes de l'environnement : {', '.join(missing)}")
    if not args.skip_build:
        _docker_build()
    print("\n" + lines_match(workdir, input_path, args))


def build_parser():
    parser = argparse.ArgumentParser(
        description="Rattachement Deezer/Beatport des lignes de tracklists YouTube "
        "(C14.c L2, outil local — n'écrit rien en base)."
    )
    parser.add_argument("--workdir", default=DEFAULT_WORKDIR, help="dossier de sortie (défaut : <package>/data)")
    sub = parser.add_subparsers(dest="command", required=True)

    gate = sub.add_parser("gate", help="rattacher le corpus du gate et produire la revue")
    gate.add_argument("--corpus", required=True, help="NDJSON du corpus (corpus_gate.ndjson)")
    gate.add_argument("--beatport", action="store_true", help="Beatport en second recours")
    gate.add_argument("--review", type=int, default=DEFAULT_REVIEW, help="liens Deezer tirés pour la revue")
    gate.add_argument(
        "--review-beatport", dest="review_beatport", type=int, default=DEFAULT_REVIEW_BEATPORT,
        help="liens Beatport tirés pour la revue",
    )
    gate.add_argument("--seed", type=int, default=DEFAULT_SEED, help="graine du tirage (fixe par défaut)")
    gate.add_argument("--deezer-rate", dest="deezer_rate", type=float, default=DEFAULT_DEEZER_RATE)
    gate.add_argument(
        "--deezer-concurrency", dest="deezer_concurrency", type=int, default=DEFAULT_DEEZER_CONCURRENCY
    )
    gate.add_argument("--skip-build", action="store_true", help="réutiliser les images déjà construites")
    gate.add_argument(
        "--reuse-matches", action="store_true",
        help="ne pas relancer le conteneur : re-tirer la revue/le résumé depuis matches.raw.ndjson",
    )
    gate.set_defaults(func=cmd_gate)

    regate = sub.add_parser(
        "regate", help="ré-appliquer hors ligne le garde-fou de version sur un matches.ndjson existant"
    )
    regate.add_argument("--matches", required=True, help="matches.ndjson d'un run précédent")
    regate.add_argument(
        "--corpus", default=None, help=f"corpus (titres des sets ; défaut : {CORPUS_FILE} à côté de --matches)"
    )
    regate.add_argument("--review", type=int, default=DEFAULT_REVIEW, help="liens Deezer tirés pour la revue")
    regate.add_argument(
        "--review-beatport", dest="review_beatport", type=int, default=DEFAULT_REVIEW_BEATPORT,
        help="liens Beatport tirés pour la revue",
    )
    regate.add_argument("--seed", type=int, default=DEFAULT_SEED, help="graine du tirage (fixe par défaut)")
    regate.set_defaults(func=cmd_regate)

    lines = sub.add_parser(
        "lines", help="stock : extraire les lignes éligibles de prod (--pull) puis les rattacher (--input)"
    )
    step = lines.add_mutually_exclusive_group()
    step.add_argument("--pull", action="store_true", help=f"extraction prod lecture seule → {LINES_PULL_FILE}")
    step.add_argument("--input", help=f"NDJSON à chercher (un {LINES_PULL_FILE})")
    step.add_argument(
        "--export", action="store_true",
        help=f"{LINES_MATCHES_FILE} → {LINES_IMPORT_FILE} pour le script OPS (sans les none par défaut)",
    )
    lines.add_argument(
        "--include-none", dest="include_none", action="store_true",
        help="--export : inclure les none (à réserver à la passe finale, après Beatport)",
    )
    lines.add_argument(
        "--limit", type=int, default=0,
        help="--pull : lignes max, arrondi au set entier ; --input : lignes max de la salve (0 = tout)",
    )
    lines.add_argument("--after-set-id", dest="after_set_id", type=int, default=0, help="--pull : set_id > N")
    lines.add_argument("--shard", default=None, help="--pull : 'M/N' → set_id %% N = M")
    lines.add_argument("--beatport", action="store_true", help="Beatport en second recours (quota partagé !)")
    lines.add_argument("--deezer-rate", dest="deezer_rate", type=float, default=DEFAULT_DEEZER_RATE)
    lines.add_argument(
        "--deezer-concurrency", dest="deezer_concurrency", type=int, default=DEFAULT_DEEZER_CONCURRENCY
    )
    lines.add_argument("--skip-build", action="store_true", help="réutiliser les images déjà construites")
    lines.set_defaults(func=cmd_lines)
    return parser


def main(argv=None):
    _configure_stdout()
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
