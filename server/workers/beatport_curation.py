"""Beatport editorial curation playlists — API v4 reads (C15, lot 1).

Beatport's editors publish monthly per-genre playlists ("Best New <genre>",
"Best New Hype <genre>", "<genre> Shortlist") under ``/curation/playlists/``.
C15 feeds them into the trending as a watched playlist source (``"beatport"``
in ``source_clients._FETCHERS``) and later lots reuse this module for their own
editorial reads, so it stays generic:

  * :func:`run_beatport` — the sync→async bridge (``asyncio.run`` around a
    coroutine that receives an :class:`HttpPool`), same pattern as the drains;
  * :func:`paginate` — generic ``results``/``next`` pagination of the API v4;
  * :func:`fetch_curation_playlist` (+ the meta/tracks halves) — raw payloads;
  * :func:`track_to_source_track` — raw API track → ``SourceTrack``;
  * :func:`stamp_beatport_payload` — write a playlist track's payload straight
    onto its catalog row, ISRC-guarded (invariant #4);
  * :func:`relevant_beatport_genres` (lot 2) — the Beatport genres matching
    Diggy's genre profile (catalog genre list Redis-cached 7 days), reused by
    the curation discovery and the Top 100 / charts lot;
  * :func:`enumerate_curation_playlists` (lot 2) — curation playlist ids of a
    set of genres.

EVERY call goes through ``HttpPool.beatport_api_get``: it is the only path that
counts the ``BEATPORT_DAILY_REQUEST_CAP`` budget, owns the OAuth token and raises
the run-wide stop errors (``BeatportStopError``). The sync
``beatport.client`` does NOT count the cap — never use it here. The editorial
pool is built WITHOUT a reserve: the reserve (``BEATPORT_TRENDS_RESERVE``)
exists precisely so these reads keep the whole cap when the enrichment drain
has spent its share.

Errors are left as ``workers.async_http`` raises them (``BeatportHTTPError`` with
its status code, ``BeatportStopError`` subclasses): each caller decides what a
404 or a stop means for it (see ``source_clients``).
"""

import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

CURATION_PLAYLIST_PATH = "/curation/playlists/{playlist_id}/"
CURATION_PLAYLIST_TRACKS_PATH = "/curation/playlists/{playlist_id}/tracks/"
CURATION_PLAYLISTS_PATH = "/curation/playlists/"
CATALOG_GENRES_PATH = "/catalog/genres/"
PAGE_SIZE = 100
# Pages read per paginated call before giving up. A curation playlist grows
# weekly through its month (~100-300 tracks); 20 pages = 2000 tracks is a guard
# against a runaway ``next`` loop eating the daily budget, not a real limit.
MAX_PAGES_DEFAULT = 20

# Beatport ships the version in a separate ``mix_name``; "Original Mix" is the
# default version and carries no information (other sources drop it too).
_DEFAULT_MIX_NAMES = {"", "original mix"}

# Beatport catalog genre list (~35 entries, changes a few times a year): cached
# in Redis so the weekly/daily editorial reads do not spend a call on it.
GENRES_CACHE_KEY = "beatport:catalog_genres:v1"
GENRES_CACHE_TTL = 7 * 24 * 3600
# Max number of relevant genres read per run (env BEATPORT_CHARTS_MAX_GENRES).
MAX_GENRES_DEFAULT = 15


class BeatportPaginationTruncated(Exception):
    """A strict pagination hit its page cap while the API still had a ``next``.

    A playlist tracklist must never be returned partial as if complete: the
    radar diff would mark every unread track as removed.
    """

    def __init__(self, path: str, pages: int):
        self.path = path
        self.pages = pages
        super().__init__(f"Beatport pagination of {path} truncated after {pages} pages")


@dataclass
class CurationPlaylist:
    """Raw payloads of one curation playlist: its metadata + its tracks.

    ``tracks`` are the UNWRAPPED raw track dicts, in playlist order.
    """

    meta: dict
    tracks: list[dict] = field(default_factory=list)


def _max_pages() -> int:
    try:
        return max(
            int(os.environ.get("BEATPORT_CURATION_MAX_PAGES", MAX_PAGES_DEFAULT)), 1
        )
    except ValueError:
        return MAX_PAGES_DEFAULT


def run_beatport(coro_factory, *, beatport_reserve: int = 0):
    """Run ``await coro_factory(pool)`` in a fresh event loop, return its result.

    The sync→async bridge for Celery tasks and sync fetchers: opens one
    ``HttpPool`` (so one run-wide Beatport stop state) for the whole coroutine.
    ``beatport_reserve`` stays 0 for the editorial reads (whole daily cap).
    """
    from workers.async_http import HttpPool
    from workers.rate_limiter import RateLimiter

    async def _main():
        async with HttpPool(RateLimiter(), beatport_reserve=beatport_reserve) as pool:
            return await coro_factory(pool)

    return asyncio.run(_main())


def _page_results(data) -> list:
    """The item list of one API page (``results``), tolerating a bare list."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        results = data.get("results")
        if isinstance(results, list):
            return results
    return []


async def paginate(
    pool,
    path: str,
    params: dict | None = None,
    *,
    max_pages: int | None = None,
    strict: bool = True,
) -> list:
    """Read every page of an API v4 list endpoint (``page``/``per_page``).

    Follows the page counter while the response carries a ``next`` link (and
    the page was not empty). Past ``max_pages`` with a ``next`` still present:
    raises :class:`BeatportPaginationTruncated` when ``strict`` (default), else
    logs and returns what was read.
    """
    max_pages = max_pages or _max_pages()
    items: list = []
    page = 1
    while True:
        data = await pool.beatport_api_get(
            path, {**(params or {}), "page": page, "per_page": PAGE_SIZE}
        )
        results = _page_results(data)
        items.extend(results)
        has_next = isinstance(data, dict) and bool(data.get("next"))
        if not results or not has_next:
            return items
        if page >= max_pages:
            if strict:
                raise BeatportPaginationTruncated(path, page)
            logger.warning(
                "Beatport pagination of %s stopped at %d pages (cap)", path, page
            )
            return items
        page += 1


def unwrap_track_item(item) -> dict | None:
    """The raw track of a playlist item, enveloped (``{"position", "track"}``)
    or not. Returns None when no usable track (with an ``id``) is found."""
    if not isinstance(item, dict):
        return None
    inner = item.get("track")
    if isinstance(inner, dict):
        item = inner
    if item.get("id") in (None, ""):
        return None
    return item


async def fetch_curation_playlist_meta(pool, external_id: str) -> dict:
    """Raw metadata payload of a curation playlist (1 API call)."""
    data = await pool.beatport_api_get(
        CURATION_PLAYLIST_PATH.format(playlist_id=external_id)
    )
    return data if isinstance(data, dict) else {}


async def fetch_curation_playlist_tracks(pool, external_id: str) -> list[dict]:
    """Unwrapped raw tracks of a curation playlist, in playlist order."""
    items = await paginate(
        pool, CURATION_PLAYLIST_TRACKS_PATH.format(playlist_id=external_id)
    )
    tracks = []
    for item in items:
        track = unwrap_track_item(item)
        if track is not None:
            tracks.append(track)
    return tracks


def fetch_curation_playlist(external_id: str) -> CurationPlaylist:
    """Metadata + raw tracks of a curation playlist, one pool, one event loop."""

    async def _fetch(pool):
        meta = await fetch_curation_playlist_meta(pool, external_id)
        tracks = await fetch_curation_playlist_tracks(pool, external_id)
        return CurationPlaylist(meta=meta, tracks=tracks)

    return run_beatport(_fetch)


def compose_track_title(raw: dict) -> str:
    """``name`` + `` (mix_name)``, unless the mix is empty or "Original Mix"."""
    name = (raw.get("name") or "").strip()
    mix = (raw.get("mix_name") or "").strip()
    if mix.lower() in _DEFAULT_MIX_NAMES:
        return name
    return f"{name} ({mix})" if name else mix


def compose_track_artist(raw: dict) -> str | None:
    """Artist names joined by ", " (the matchers split on that separator)."""
    names = [
        (a.get("name") or "").strip()
        for a in (raw.get("artists") or [])
        if isinstance(a, dict)
    ]
    names = [n for n in names if n]
    return ", ".join(names) or None


def track_to_source_track(raw: dict):
    """Raw API v4 track → ``SourceTrack`` (the raw dict is kept on ``.raw``)."""
    from workers.source_clients import SourceTrack

    length = raw.get("length_ms")
    try:
        duration_ms = int(length) if length else None
    except (TypeError, ValueError):
        duration_ms = None
    return SourceTrack(
        external_id=str(raw["id"]),
        title=compose_track_title(raw),
        artist=compose_track_artist(raw),
        isrc=(raw.get("isrc") or "").strip() or None,
        duration_ms=duration_ms,
        raw=raw,
    )


def stamp_beatport_payload(session, entry, raw: dict) -> bool:
    """Write a Beatport playlist track's payload onto its catalog row.

    The playlist payload already carries id/bpm/key/isrc/genre, so no search is
    needed — but a playlist track is matched to its catalog row by
    ``bulk_get_or_create_catalog`` (ISRC, else artist|title key), and a
    title-key match is not a proof of identity. Invariant #4 ("better no id than
    a wrong id"): the payload is written ONLY when the row has no
    ``beatport_id`` yet AND its ISRC EQUALS the payload's. Anything else is
    left to the hourly drain and its validated matchers.

    Returns True when the payload was written — including when the write folded
    the row into a pre-existing row carrying the same ``beatport_id``
    (``CatalogEntryMerged``: the canonical already holds the id, the drain has
    nothing left to do). The caller commits.
    """
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")
    from beatport.client import _fold_isrc, _normalize_api_track
    from beatport.enrich import enrich_from_beatport
    from workers.catalog_merge import CatalogEntryMerged
    from workers.enrichment import _mark_searched

    if entry.beatport_id:
        return False
    want = _fold_isrc(raw.get("isrc"))
    if not want or _fold_isrc(entry.isrc) != want:
        return False

    try:
        enrich_from_beatport(entry, _normalize_api_track(raw), session=session)
    except CatalogEntryMerged as m:
        # X1/L2: the row duplicated an existing one (same beatport_id, same
        # recording) and was folded into it — never touch the dead row again.
        logger.info(
            "Beatport curation stamp: folded a duplicate into canonical catalog %s",
            m.surviving_id,
        )
        return True
    # Same provenance as a drain hit, so search counters stay coherent.
    _mark_searched(entry, "beatport", datetime.now(timezone.utc))
    return True


# ──────────────────────────────────────────────────────────────
# Genres (C15, lot 2) — shared by the curation discovery and the charts lot
# ──────────────────────────────────────────────────────────────


def _max_genres() -> int:
    try:
        return max(
            int(os.environ.get("BEATPORT_CHARTS_MAX_GENRES", MAX_GENRES_DEFAULT)), 0
        )
    except ValueError:
        return MAX_GENRES_DEFAULT


def _fold_genre_name(name) -> str:
    """Comparison key of a genre name: case-insensitive, whitespace collapsed."""
    return " ".join(str(name or "").split()).casefold()


def _default_redis_client():
    """A Redis client on ``REDIS_URL``, or None when Redis is unusable (fail-open)."""
    try:
        import redis as redis_lib

        return redis_lib.from_url(
            os.environ.get("REDIS_URL", "redis://redis:6379/0"),
            decode_responses=True,
            socket_timeout=2,
        )
    except Exception:
        logger.warning("Beatport genres: Redis unavailable, cache skipped", exc_info=True)
        return None


def _read_genres_cache(redis_client) -> list[dict] | None:
    if redis_client is None:
        return None
    try:
        raw = redis_client.get(GENRES_CACHE_KEY)
        if raw is None:
            return None
        data = json.loads(raw)
        return data if isinstance(data, list) else None
    except Exception:
        logger.warning("Beatport genres: cache unreadable, refetching", exc_info=True)
        return None


def _write_genres_cache(redis_client, genres: list[dict]) -> None:
    if redis_client is None or not genres:
        return
    try:
        redis_client.set(GENRES_CACHE_KEY, json.dumps(genres), ex=GENRES_CACHE_TTL)
    except Exception:
        logger.warning("Beatport genres: cache not saved", exc_info=True)


async def fetch_catalog_genres(pool) -> list[dict]:
    """Every Beatport catalog genre as ``{"id": int, "name": str}`` (paginated)."""
    items = await paginate(pool, CATALOG_GENRES_PATH, strict=False)
    genres = []
    for item in items:
        if not isinstance(item, dict):
            continue
        gid, name = item.get("id"), (item.get("name") or "").strip()
        if gid in (None, "") or not name:
            continue
        try:
            genres.append({"id": int(gid), "name": name})
        except (TypeError, ValueError):
            continue
    return genres


def load_beatport_genres(redis_client=None) -> list[dict]:
    """Beatport catalog genres, from the Redis cache (7 days) or the API.

    Redis is fail-open: an unreadable/unwritable cache only costs a refetch.
    API errors propagate unchanged (``BeatportStopError`` included).
    """
    cached = _read_genres_cache(redis_client)
    if cached is not None:
        return cached
    genres = run_beatport(fetch_catalog_genres)
    _write_genres_cache(redis_client, genres)
    return genres


def relevant_beatport_genres(
    session, *, redis_client=None, profile=None, max_genres=None
) -> list[tuple[int, str]]:
    """``(id, name)`` of the Beatport genres present in Diggy's genre profile.

    ``profile`` defaults to ``playlist_scoring.load_genre_weights(session)``
    (same names as ``load_genre_profile``, with their weights); a plain
    iterable of names is accepted too. Names are matched case-insensitively,
    whitespace collapsed. The result is ranked by profile weight (heaviest
    first, then name) and capped at ``max_genres`` (env
    ``BEATPORT_CHARTS_MAX_GENRES``, default 15).

    ``redis_client`` holds the genre-list cache; ``None`` → a client is opened
    on ``REDIS_URL`` (fail-open). An empty profile makes NO Beatport call.
    """
    if profile is None:
        from workers.playlist_scoring import load_genre_weights

        profile = load_genre_weights(session)
    if isinstance(profile, dict):
        weights = {_fold_genre_name(g): w for g, w in profile.items() if g}
    else:
        weights = {_fold_genre_name(g): 0 for g in profile if g}
    weights.pop("", None)
    cap = _max_genres() if max_genres is None else max(int(max_genres), 0)
    if not weights or cap == 0:
        return []

    if redis_client is None:
        redis_client = _default_redis_client()
    matched = {}
    for genre in load_beatport_genres(redis_client):
        key = _fold_genre_name(genre.get("name"))
        if key in weights and genre.get("id") is not None:
            matched.setdefault(int(genre["id"]), genre["name"])
    ranked = sorted(
        matched.items(),
        key=lambda item: (-weights[_fold_genre_name(item[1])], item[1].casefold()),
    )
    return ranked[:cap]


# ──────────────────────────────────────────────────────────────
# Curation playlist enumeration (C15, lot 2)
# ──────────────────────────────────────────────────────────────


async def enumerate_curation_playlists(pool, genre_ids) -> list[dict]:
    """Raw listing items of the curation playlists of the given genres.

    One paginated ``/curation/playlists/?genre_id=`` read per genre (non-strict:
    a listing cut by the page cap is still usable for discovery). Items without
    a usable integer ``id`` are dropped; a playlist listed under several genres
    is kept once (first occurrence). The items keep their ``updated_date`` /
    ``created_date``: the caller filters and orders on them (no extra call).
    """
    seen: set[int] = set()
    result: list[dict] = []
    for genre_id in genre_ids:
        items = await paginate(
            pool, CURATION_PLAYLISTS_PATH, {"genre_id": genre_id}, strict=False
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if pid in seen:
                continue
            seen.add(pid)
            result.append(item)
    return result
