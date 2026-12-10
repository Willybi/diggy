"""C14.c L2 — tracklist-line linking pass. Runs INSIDE the Docker container (prod server image).

Reads tracklist material on STDIN, links every line through the REAL server code
and writes ONE NDJSON record per tracklist line on STDOUT (progress goes to
STDERR, so stdout stays a clean NDJSON the host redirects to ``matches.ndjson``):

  * ``gate``  — the C14.c gate corpus (one JSON per video: ``set_id``, ``video_id``,
    ``group``, ``video.description``, ``comments[]``…). Each video goes through
    ``workers.yt_tracklist.find_best_tracklist`` (the L1 parser, VERBATIM), then
    each of its lines through ``workers.yt_tracklist_match.match_line``.
  * ``lines`` — the STOCK catch-up (C14.c L5b): the community lines extracted from
    prod by ``backfill.py lines --pull`` (one JSON per line: ``set_track_id``,
    ``set_id``, ``position``, ``raw_artist``, ``raw_title``). Each line is rebuilt by
    ``workers.yt_tracklist_link.line_from_set_track`` (the nightly task's own
    reader, VERBATIM), linked by ``match_line``, and a Deezer hit is completed with
    its FULL ``/track/{id}`` payload so the OPS import
    (``scripts/import_community_matches.py``) makes no network call — see
    :func:`match_pull_items` for the record shape and the error rules. A record
    without ``set_track_id`` is still read in the legacy L2 shape (``set_id``,
    ``position``, ``left``, ``right``, ``kind``) by :func:`read_lines_records`,
    with gate-style output.

``match_line`` reuses the catalog enrichment searchers AS IS
(``_search_deezer_async`` + ``_deezer_hit_matches``, ``_search_beatport_async`` +
the ``beatport.client`` guards): zero re-implemented matcher. This tool writes
NOTHING to the DB — its output is a review file for a human precision check.

Record (``gate``)::

    {"set_id", "video_id", "group", "origin", "mode", "position", "raw", "left",
     "right", "kind", "status", "orientation", "deezer_track_id", "beatport_id",
     "matched_artist", "matched_title", "beatport_tried", "version_rejected",
     "version_rejected_by"[, "error"]}

``status``: ``deezer`` / ``beatport`` / ``none`` / ``skipped`` (see
``LineMatch``) or ``error``. ``beatport_tried`` = Beatport was actually searched
for this line (so the host computes the Beatport rescue rate on real attempts only).
``version_rejected`` = validated hits DISCARDED by the version guard
(``version_compatible``) for this line, ``version_rejected_by`` = the same split
``{"deezer": d, "beatport": b}``. On an ``error`` line, or a line that hit a
run-wide Beatport stop, the guard's counts of that line are lost (0).

OUTAGE ≠ NOT FOUND (E1): a ``DeezerHTTPError`` on a line → ``status="error"``
(``error`` = ``"deezer"``), never ``none``, counted apart. A non-stop
``BeatportHTTPError`` → ``status="error"`` (``error`` = ``"beatport"``). A
run-wide Beatport stop (``BeatportStopError``: 429, no token, daily cap) DISABLES
Beatport for the rest of the run (logged, ``stats.beatport_stop_reason``) without
killing the Deezer run; the line that hit it keeps its Deezer verdict (``none``,
``beatport_tried=false``).

PACE: Deezer requests are floored by ``DEEZER_RATE`` (env, req/s, default 1.0 —
the residential-IP lesson of C9, twin of ``set_artist_backfill``) on top of the
reused ``RateLimiter``; lines run concurrently up to ``DEEZER_CONCURRENCY`` (env,
default 5). Beatport uses the account credentials ``BEATPORT_USERNAME`` /
``BEATPORT_PASSWORD`` (env, forwarded by name by the host) and the limiter's
``BEATPORT_RATE``. With no Redis in the container the shared windows (and the
Beatport daily-cap counter) fail open: only the local buckets govern.

Usage (container, via backfill.py or by hand):
    python /work/match_driver.py gate  [--beatport] [--stats /work/driver_stats.json] < corpus.ndjson
    python /work/match_driver.py lines [--beatport] [--stats …] < lines.ndjson
"""

import argparse
import asyncio
import functools
import json
import os
import sys
import time

# The prod server image lays the code out under /app (see server/Dockerfile); make
# ``workers`` importable. Harmless on the host — every server import is lazy (inside
# the functions), so this module imports cleanly for unit tests.
sys.path.insert(0, "/app")

# stdout is the NDJSON output: every log goes to stderr, flushed (ordered when piped).
log = functools.partial(print, file=sys.stderr, flush=True)

DEEZER_CONCURRENCY = int(os.environ.get("DEEZER_CONCURRENCY", "5"))
DEEZER_RATE = float(os.environ.get("DEEZER_RATE", "1.0") or "0")
MIN_INTERVAL = (1.0 / DEEZER_RATE) if DEEZER_RATE > 0 else 0.0

STATUS_ERROR = "error"
_LINE_KINDS = ("clean", "id", "unsplit")


class _AsyncFloor:
    """A global inter-request floor (seconds) shared across the gather.

    Serialises the START of Deezer requests to at most one per ``min_interval``.
    A no-op when ``min_interval <= 0``. (Twin of the set_artist_backfill floor.)
    """

    def __init__(self, min_interval):
        self._min = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        if self._min <= 0:
            return
        async with self._lock:
            wait = self._min - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()


class _FlooredPool:
    """``HttpPool`` wrapper: ``deezer_get`` through the floor, Beatport untouched."""

    def __init__(self, pool, floor):
        self._pool = pool
        self._floor = floor

    async def deezer_get(self, path, params=None):
        await self._floor.wait()
        return await self._pool.deezer_get(path, params=params)

    async def beatport_api_get(self, path, params=None):
        return await self._pool.beatport_api_get(path, params)


# ── readers ──────────────────────────────────────────────────────────────────


def iter_corpus_lines(text):
    """Gate corpus NDJSON → ``(items, counts)``.

    ``items`` = ``[(meta, TracklistLine)]`` in corpus order, ``meta`` carrying
    ``set_id``/``video_id``/``group``/``origin``/``mode``. ``counts``: ``videos``,
    ``videos_with_tracklist``, ``malformed``. A malformed record is counted and
    skipped, never fatal.
    """
    from workers.yt_tracklist import find_best_tracklist

    items = []
    counts = {"videos": 0, "videos_with_tracklist": 0, "malformed": 0}
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            counts["malformed"] += 1
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("video"), dict):
            counts["malformed"] += 1
            continue
        counts["videos"] += 1
        comments = [c for c in (rec.get("comments") or []) if isinstance(c, dict)]
        tracklist = find_best_tracklist(rec["video"].get("description"), comments)
        if tracklist is None:
            continue
        counts["videos_with_tracklist"] += 1
        meta = {
            "set_id": rec.get("set_id"),
            "video_id": rec.get("video_id"),
            "group": rec.get("group"),
            "origin": tracklist.origin,
            "mode": tracklist.mode,
        }
        items.extend((meta, line) for line in tracklist.lines)
    return items, counts


def read_lines_records(text):
    """Already-parsed lines NDJSON (future prod extract) → ``(items, malformed)``.

    One record per line: ``set_id`` (int), ``position`` (int), ``left``, ``right``
    (str or null), ``kind`` (``clean``/``id``/``unsplit``), optional ``raw`` and
    ``video_id``. A ``clean`` line needs both sides. ``raw`` defaults to
    ``"left - right"`` (or the single non-empty side). Malformed records are
    counted and skipped.
    """
    from workers.yt_tracklist import TracklistLine

    items, malformed = [], 0
    for raw_line in text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            rec = json.loads(raw_line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(rec, dict):
            malformed += 1
            continue
        set_id, position, kind = rec.get("set_id"), rec.get("position"), rec.get("kind")
        left, right = rec.get("left"), rec.get("right")
        if (
            not isinstance(set_id, int)
            or isinstance(set_id, bool)
            or not isinstance(position, int)
            or isinstance(position, bool)
            or kind not in _LINE_KINDS
            or not all(s is None or isinstance(s, str) for s in (left, right))
        ):
            malformed += 1
            continue
        if kind == "clean" and not (left and left.strip() and right and right.strip()):
            malformed += 1
            continue
        raw = rec.get("raw")
        if not isinstance(raw, str) or not raw.strip():
            raw = " - ".join(s for s in (left, right) if s)
        line = TracklistLine(
            position=position,
            timecode_ms=None,
            left=left,
            right=right,
            raw=raw,
            kind=kind,
        )
        meta = {
            "set_id": set_id,
            "video_id": rec.get("video_id"),
            "group": None,
            "origin": None,
            "mode": None,
        }
        items.append((meta, line))
    return items, malformed


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def read_pull_records(text):
    """Prod pull NDJSON (``backfill.py lines --pull``) → ``(items, malformed)``.

    One record per stored community line: ``set_track_id``, ``set_id`` (ints),
    ``position`` (int or null), ``raw_artist``, ``raw_title`` (str or null). The
    :class:`TracklistLine` is rebuilt by ``line_from_set_track`` exactly like the
    nightly task does (``raw_artist`` NULL → ``unsplit``, else ``clean``).
    ``meta`` carries the identity fields echoed AS IS in the output (the OPS
    import compares them to detect a line modified since the extraction).
    """
    from types import SimpleNamespace

    from workers.yt_tracklist_link import line_from_set_track

    items, malformed = [], 0
    for raw_line in text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            rec = json.loads(raw_line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(rec, dict):
            malformed += 1
            continue
        st_id, set_id, position = rec.get("set_track_id"), rec.get("set_id"), rec.get("position")
        artist, title = rec.get("raw_artist"), rec.get("raw_title")
        if (
            not _is_int(st_id)
            or not _is_int(set_id)
            or not (position is None or _is_int(position))
            or not all(v is None or isinstance(v, str) for v in (artist, title))
        ):
            malformed += 1
            continue
        line = line_from_set_track(
            SimpleNamespace(
                is_id=False,
                raw_artist=artist,
                raw_title=title,
                position=position,
                timecode_ms=None,
            )
        )
        meta = {
            "set_track_id": st_id,
            "set_id": set_id,
            "raw_artist": artist,
            "raw_title": title,
        }
        items.append((meta, line))
    return items, malformed


def is_pull_format(text):
    """True if the first non-blank record carries ``set_track_id`` (prod pull)."""
    for raw_line in text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            rec = json.loads(raw_line)
        except json.JSONDecodeError:
            return False
        return isinstance(rec, dict) and "set_track_id" in rec
    return False


# ── matching ─────────────────────────────────────────────────────────────────


def line_record(meta, line, match, *, beatport_tried, error=None):
    """The output NDJSON record of one line (``match`` None ⇒ ``status="error"``)."""
    rec = {
        **meta,
        "position": line.position,
        "raw": line.raw,
        "left": line.left,
        "right": line.right,
        "kind": line.kind,
        "status": match.status if match is not None else STATUS_ERROR,
        "orientation": match.orientation if match is not None else None,
        "deezer_track_id": match.deezer_track_id if match is not None else None,
        "beatport_id": match.beatport_id if match is not None else None,
        "matched_artist": match.matched_artist if match is not None else None,
        "matched_title": match.matched_title if match is not None else None,
        "beatport_tried": beatport_tried,
    }
    rej_dz = getattr(match, "rejected_deezer", 0) or 0
    rej_bp = getattr(match, "rejected_beatport", 0) or 0
    rec["version_rejected"] = rej_dz + rej_bp
    rec["version_rejected_by"] = {"deezer": rej_dz, "beatport": rej_bp}
    if error:
        rec["error"] = error
    return rec


async def match_items(items, pool, *, use_beatport, emit, concurrency=DEEZER_CONCURRENCY):
    """Link every ``(meta, line)`` concurrently; ``emit(record)`` per line.

    Returns the stats dict (per status + ``error_deezer``/``error_beatport`` +
    ``beatport_stop_reason``). A run-wide Beatport stop turns Beatport off for the
    remaining lines; the Deezer run goes on.
    """
    from workers.async_http import BeatportHTTPError, BeatportStopError, DeezerHTTPError
    from workers.yt_tracklist_match import (
        NOT_FOUND,
        STATUS_BEATPORT,
        STATUS_NONE,
        match_line,
    )

    stats = {
        "lines": 0,
        "deezer": 0,
        "beatport": 0,
        "none": 0,
        "skipped": 0,
        "error_deezer": 0,
        "error_beatport": 0,
        "version_rejected_deezer": 0,
        "version_rejected_beatport": 0,
        "beatport_enabled": bool(use_beatport),
        "beatport_stop_reason": None,
    }
    state = {"beatport": bool(use_beatport), "done": 0}
    sem = asyncio.Semaphore(max(int(concurrency), 1))
    total = len(items)
    t0 = time.monotonic()

    async def process(meta, line):
        async with sem:
            bp = state["beatport"]
            error = None
            try:
                match = await match_line(pool, line, use_beatport=bp)
                tried = bp and match.status in (STATUS_BEATPORT, STATUS_NONE)
            except BeatportStopError as e:
                # Deezer already failed both orders for this line; Beatport is off now.
                reason = getattr(e, "reason", None) or "stopped"
                if state["beatport"]:
                    state["beatport"] = False
                    stats["beatport_stop_reason"] = reason
                    log(
                        f"  STOP Beatport: {reason} ({type(e).__name__}) — Beatport "
                        "désactivé pour la suite, Deezer continue."
                    )
                match, tried = NOT_FOUND, False
            except DeezerHTTPError as e:
                match, tried, error = None, False, "deezer"
                log(f"  set {meta.get('set_id')} #{line.position}: {e}")
            except BeatportHTTPError as e:
                match, tried, error = None, False, "beatport"
                log(f"  set {meta.get('set_id')} #{line.position}: {e}")

            stats["lines"] += 1
            if error:
                stats[f"error_{error}"] += 1
            else:
                stats[match.status] += 1
                stats["version_rejected_deezer"] += match.rejected_deezer
                stats["version_rejected_beatport"] += match.rejected_beatport
            emit(line_record(meta, line, match, beatport_tried=tried, error=error))

            state["done"] += 1
            done = state["done"]
            if done % 50 == 0 or done == total:
                log(
                    f"[yt-tracklist-match] {done}/{total} deezer={stats['deezer']} "
                    f"beatport={stats['beatport']} none={stats['none']} "
                    f"skipped={stats['skipped']} "
                    f"error={stats['error_deezer'] + stats['error_beatport']} "
                    f"elapsed={time.monotonic() - t0:.0f}s"
                )

    await asyncio.gather(*(process(meta, line) for meta, line in items))
    return stats


_LINKED = ("deezer", "beatport")
_ERROR_STAT_KEYS = {
    "deezer": "error_deezer",
    "beatport": "error_beatport",
    "fetch": "error_fetch",
    "beatport_stopped": "error_beatport_stopped",
}


def pull_record(meta, line, *, status, match=None, deezer_track=None, error=None):
    """The output NDJSON record of one PULLED line (stock catch-up, L5b)."""
    linked = status in _LINKED
    rej_dz = getattr(match, "rejected_deezer", 0) or 0
    rej_bp = getattr(match, "rejected_beatport", 0) or 0
    rec = {
        **meta,
        "position": line.position,
        "status": status,
        "orientation": getattr(match, "orientation", None) if linked else None,
        "deezer_track": deezer_track if status == "deezer" else None,
        "beatport_track": getattr(match, "beatport_track", None) if status == "beatport" else None,
        "matched_artist": getattr(match, "matched_artist", None) if linked else None,
        "matched_title": getattr(match, "matched_title", None) if linked else None,
        "version_rejected": rej_dz + rej_bp,
        "version_rejected_by": {"deezer": rej_dz, "beatport": rej_bp},
    }
    if error:
        rec["error"] = error
    return rec


async def _fetch_deezer_track(pool, track_id):
    """Full ``/track/{id}`` payload (it carries the ISRC), or None if unusable.

    Twin of ``tasks.yt_tracklists._fetch_deezer_track``: the OPS import then needs
    no network call. Errors propagate to the caller.
    """
    hit = await pool.deezer_get(f"/track/{track_id}")
    if not isinstance(hit, dict) or hit.get("error") or not hit.get("id"):
        return None
    return hit


async def match_pull_items(items, pool, *, use_beatport, emit, concurrency=DEEZER_CONCURRENCY):
    """Link every pulled ``(meta, line)``; ``emit(record)`` per line (L5b).

    Record::

        {"set_track_id", "set_id", "raw_artist", "raw_title", "position", "status",
         "orientation", "deezer_track", "beatport_track", "matched_artist",
         "matched_title", "version_rejected", "version_rejected_by"[, "error"]}

    Same rules as the nightly ``match_community_tracklists`` (E1):

    * a validated Deezer hit is completed with its FULL ``/track/{id}`` payload
      (``deezer_track``); a failed/unusable fetch → ``status="error"``
      (``error="fetch"``);
    * a Beatport hit carries its normalized payload (``beatport_track``); a hit
      without payload (defensive) → ``error``;
    * an outage (``DeezerHTTPError`` / ``BeatportHTTPError`` / any other
      exception) → ``error``, never ``none``: the OPS import leaves the line
      eligible;
    * a run-wide Beatport stop turns Beatport off for the rest of the run; a line
      Deezer could not link is then ``error`` (``error="beatport_stopped"``), NOT
      ``none``: it never got its second resort (``deferred_beatport`` of L5a);
    * ``none`` / ``skipped`` otherwise.
    """
    from workers.async_http import BeatportHTTPError, BeatportStopError, DeezerHTTPError
    from workers.yt_tracklist_match import (
        STATUS_BEATPORT,
        STATUS_DEEZER,
        STATUS_NONE,
        match_line,
    )

    stats = {
        "lines": 0,
        "deezer": 0,
        "beatport": 0,
        "none": 0,
        "skipped": 0,
        "error": 0,
        "error_deezer": 0,
        "error_beatport": 0,
        "error_fetch": 0,
        "error_beatport_stopped": 0,
        "version_rejected": 0,
        "beatport_enabled": bool(use_beatport),
        "beatport_stop_reason": None,
    }
    state = {"beatport": bool(use_beatport), "done": 0}
    sem = asyncio.Semaphore(max(int(concurrency), 1))
    total = len(items)
    t0 = time.monotonic()

    def stop_beatport(reason):
        if state["beatport"]:
            state["beatport"] = False
            stats["beatport_stop_reason"] = reason
            log(
                f"  STOP Beatport: {reason} — Beatport désactivé pour la suite ; "
                "les lignes que Deezer ne relie pas sortent en error."
            )

    async def classify(line):
        """``(status, match, deezer_track, error)`` of one line."""
        try:
            match = await match_line(pool, line, use_beatport=state["beatport"])
        except BeatportStopError as e:
            stop_beatport(getattr(e, "reason", None) or type(e).__name__)
            return "error", None, None, "beatport_stopped"
        except DeezerHTTPError:
            return "error", None, None, "deezer"
        except BeatportHTTPError:
            return "error", None, None, "beatport"
        except Exception as e:  # network errors once retries are spent
            return "error", None, None, type(e).__name__

        stats["version_rejected"] += match.version_rejected
        if match.status == STATUS_DEEZER:
            try:
                track = await _fetch_deezer_track(pool, match.deezer_track_id)
            except Exception:
                track = None
            if not track:
                return "error", match, None, "fetch"
            return "deezer", match, track, None
        if match.status == STATUS_BEATPORT:
            if not match.beatport_track:
                return "error", match, None, "beatport_payload"
            return "beatport", match, None, None
        if match.status == STATUS_NONE:
            # A stop met INSIDE the searcher may only be recorded on the pool.
            pool_stop = getattr(pool, "beatport_stop", None)
            if state["beatport"] and pool_stop is not None:
                stop_beatport(getattr(pool_stop, "reason", None) or type(pool_stop).__name__)
            if use_beatport and not state["beatport"]:
                return "error", match, None, "beatport_stopped"
            return "none", match, None, None
        return match.status, match, None, None  # skipped

    async def process(meta, line):
        async with sem:
            status, match, deezer_track, error = await classify(line)
            stats["lines"] += 1
            stats[status] += 1
            if error in _ERROR_STAT_KEYS:
                stats[_ERROR_STAT_KEYS[error]] += 1
            emit(
                pull_record(
                    meta, line, status=status, match=match,
                    deezer_track=deezer_track, error=error,
                )
            )
            state["done"] += 1
            done = state["done"]
            if done % 50 == 0 or done == total:
                log(
                    f"[yt-tracklist-lines] {done}/{total} deezer={stats['deezer']} "
                    f"beatport={stats['beatport']} none={stats['none']} "
                    f"skipped={stats['skipped']} error={stats['error']} "
                    f"elapsed={time.monotonic() - t0:.0f}s"
                )

    await asyncio.gather(*(process(meta, line) for meta, line in items))
    return stats


async def _run(items, use_beatport, pull=False):
    from workers.async_http import HttpPool
    from workers.rate_limiter import RateLimiter

    def emit(rec):
        # One sync write+flush, no await between -> lines never interleave.
        sys.stdout.write(json.dumps(rec, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    async with HttpPool(RateLimiter()) as raw_pool:
        pool = _FlooredPool(raw_pool, _AsyncFloor(MIN_INTERVAL))
        if pull:
            return await match_pull_items(items, pool, use_beatport=use_beatport, emit=emit)
        return await match_items(items, pool, use_beatport=use_beatport, emit=emit)


def main():
    ap = argparse.ArgumentParser(
        description="Link YouTube tracklist lines to Deezer (then Beatport) tracks and "
        "emit NDJSON on stdout (C14.c L2 container pass — writes nothing to the DB)"
    )
    ap.add_argument("mode", choices=("gate", "lines"))
    ap.add_argument("--beatport", action="store_true", help="Beatport as second resort")
    ap.add_argument("--stats", default=None, help="write the run stats JSON here")
    args = ap.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")
    text = sys.stdin.buffer.read().decode("utf-8")
    pull = False
    if args.mode == "gate":
        items, read_counts = iter_corpus_lines(text)
    elif is_pull_format(text):
        pull = True
        items, malformed = read_pull_records(text)
        read_counts = {"malformed": malformed}
    else:
        items, malformed = read_lines_records(text)
        read_counts = {"malformed": malformed}
    log(f"[yt-tracklist-match] {len(items)} line(s) to link ({read_counts})")

    stats = asyncio.run(_run(items, args.beatport, pull=pull))
    stats.update({f"read_{k}": v for k, v in read_counts.items()})
    log(f"[yt-tracklist-match] done: {stats}")
    if args.stats:
        with open(args.stats, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)


if __name__ == "__main__":
    main()
