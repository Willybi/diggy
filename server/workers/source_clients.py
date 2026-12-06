"""
Source-agnostic playlist fetch clients for Deezer, TIDAL, Spotify and Beatport.
Used by crawl tasks to fetch playlist metadata and tracks.
"""

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests
from workers.rate_limiter import RateLimiter

_limiter = RateLimiter()

logger = logging.getLogger(__name__)

DEEZER_API = "https://api.deezer.com"


@dataclass
class PlaylistMeta:
    title: str | None = None
    track_count: int | None = None
    owner: str | None = None
    description: str | None = None
    cover_url: str | None = None


@dataclass
class SourceTrack:
    external_id: str
    title: str
    artist: str | None = None
    isrc: str | None = None
    duration_ms: int | None = None
    # C15: the source's raw track payload, when the crawl can write it straight
    # to the catalog (Beatport curation tracks carry id/bpm/key/isrc/genre).
    # None for every other source.
    raw: dict | None = None


class PlaylistGoneError(Exception):
    """Raised only when the source confirms the playlist no longer exists."""

    def __init__(self, source: str, external_id: str):
        self.source = source
        self.external_id = external_id
        super().__init__(f"Playlist {external_id} no longer exists on {source}")


class DeezerQuotaError(Exception):
    """Raised on a Deezer transient rate-limit / quota error.

    Twin of the invariant "an external HTTP outage is not a search attempt":
    a quota hit is not a terminal failure — the playlist must be retried at the
    next beat, not sent to the DLQ.
    """

    def __init__(self, external_id: str):
        self.external_id = external_id
        super().__init__(f"Deezer quota exceeded for {external_id}")


class BeatportUnavailableError(Exception):
    """Raised when a Beatport run-wide stop condition blocks a playlist crawl.

    Twin of :class:`DeezerQuotaError`: the daily call cap is spent, Beatport
    answered 429, or no token can be had (``BeatportStopError``). Transient,
    never a cleanup trigger — the playlist is retried at the next beat.
    """

    def __init__(self, external_id: str, reason: str):
        self.external_id = external_id
        self.reason = reason
        super().__init__(f"Beatport unavailable ({reason}) for {external_id}")


# ──────────────────────────────────────────────────────────────
# Deezer
# ──────────────────────────────────────────────────────────────

# Deezer "no data" error code — the resource does not exist (anymore)
DEEZER_ERROR_NO_DATA = 800
# Deezer transient rate-limit codes — quota exceeded (4) / service busy (700)
DEEZER_ERROR_QUOTA = 4
DEEZER_ERROR_BUSY = 700


def _deezer_get(url: str, external_id: str) -> dict:
    """GET a Deezer API URL, validating HTTP status and the JSON error payload.

    Deezer signals most failures (including deleted playlists) as HTTP 200
    with an {"error": ...} body, so both layers must be checked before any
    response is treated as complete data.
    """
    resp = requests.get(url, timeout=10)
    if resp.status_code != 200:
        raise RuntimeError(f"Deezer API returned {resp.status_code} on {url}")
    data = resp.json()
    error = data.get("error") if isinstance(data, dict) else None
    if error:
        if (
            error.get("code") == DEEZER_ERROR_NO_DATA
            or error.get("type") == "DataException"
        ):
            raise PlaylistGoneError("deezer", external_id)
        if error.get("code") in (DEEZER_ERROR_QUOTA, DEEZER_ERROR_BUSY):
            raise DeezerQuotaError(external_id)
        raise RuntimeError(f"Deezer API error on {url}: {error}")
    return data


def fetch_deezer_meta(external_id: str) -> PlaylistMeta:
    resp = _deezer_get(f"{DEEZER_API}/playlist/{external_id}", external_id)
    creator = resp.get("creator")
    owner = (
        creator["name"] if isinstance(creator, dict) and creator.get("name") else None
    )
    return PlaylistMeta(
        title=resp.get("title"),
        track_count=resp.get("nb_tracks"),
        owner=owner,
        description=resp.get("description"),
        cover_url=resp.get("picture_big") or resp.get("picture_medium"),
    )


def fetch_deezer_tracks(external_id: str) -> list[SourceTrack]:
    tracks = []
    url = f"{DEEZER_API}/playlist/{external_id}/tracks?limit=100&index=0"
    while url:
        # _deezer_get raises on any page failure: a partial tracklist must
        # never be returned as complete (it would mark absent tracks removed)
        resp = _deezer_get(url, external_id)
        for t in resp.get("data", []):
            artist = (
                t.get("artist", {}).get("name")
                if isinstance(t.get("artist"), dict)
                else None
            )
            tracks.append(
                SourceTrack(
                    external_id=str(t["id"]),
                    title=t.get("title", ""),
                    artist=artist,
                    isrc=t.get("isrc") or None,
                    duration_ms=(t.get("duration") or 0) * 1000 or None,
                )
            )
        url = resp.get("next")
    return tracks


# Deezer serves playlist dates as naive "YYYY-MM-DD HH:MM:SS" strings with no
# timezone; they are read as Paris local time.
_DEEZER_DATE_TZ = "Europe/Paris"
_DEEZER_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _parse_deezer_date(value) -> "datetime | None":
    """Parse a Deezer playlist date (epoch or "YYYY-MM-DD HH:MM:SS") to UTC.

    Returns None when the value is missing or unparsable.
    """
    from datetime import timezone
    from zoneinfo import ZoneInfo

    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    for parse in (
        lambda v: datetime.strptime(v, _DEEZER_DATE_FORMAT),
        datetime.fromisoformat,
    ):
        try:
            dt = parse(str(value))
        except (ValueError, TypeError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(_DEEZER_DATE_TZ))
        return dt.astimezone(timezone.utc)
    return None


def deezer_has_changed(external_id: str, last_crawled_at) -> bool:
    """Check if a Deezer playlist has been modified since last crawl.

    The playlist payload carries `mod_date` (last modification), `add_date`
    and `creation_date` — there is NO `time_mod` field (reading it made every
    already-crawled playlist look unchanged forever). Any doubt → True: one
    crawl too many is cheaper than a missed update.
    """
    from datetime import timezone

    dz_meta = _deezer_get(f"{DEEZER_API}/playlist/{external_id}", external_id)

    if not last_crawled_at:
        return True

    dz_mod = None
    for field in ("mod_date", "add_date", "creation_date"):
        dz_mod = _parse_deezer_date(dz_meta.get(field))
        if dz_mod is not None:
            break
    if dz_mod is None:
        return True

    try:
        last_crawled = datetime.fromisoformat(str(last_crawled_at))
    except (ValueError, TypeError):
        return True
    if last_crawled.tzinfo is None:
        last_crawled = last_crawled.replace(tzinfo=timezone.utc)

    return dz_mod > last_crawled


# ──────────────────────────────────────────────────────────────
# TIDAL
# ──────────────────────────────────────────────────────────────


def _parse_expiry(value) -> "datetime | None":
    """Parse expiry_time from env var or JSON (datetime string or timestamp)."""
    from datetime import datetime, timezone

    if not value:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (ValueError, TypeError):
        pass
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def _save_tidal_tokens_to_redis(session):
    """Persist refreshed TIDAL tokens to Redis for cross-restart durability.

    Tokens are stored as a JSON hash at key 'tidal:tokens'. This avoids
    relying on .env (read-only in Docker) or ephemeral env vars.
    """
    from datetime import timezone

    import redis as redis_lib

    try:
        r = redis_lib.from_url(
            os.environ.get("REDIS_URL", "redis://redis:6379/0"),
            decode_responses=True,
        )
        expiry_ts = ""
        if session.expiry_time:
            ts = session.expiry_time
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            expiry_ts = str(ts.timestamp())

        r.hset(
            "tidal:tokens",
            mapping={
                "token_type": session.token_type or "Bearer",
                "access_token": session.access_token,
                "refresh_token": session.refresh_token or "",
                "expiry_time": expiry_ts,
            },
        )
        logger.info("TIDAL tokens saved to Redis after refresh")
    except Exception as e:
        logger.warning("Failed to save TIDAL tokens to Redis: %s", e)


def _try_refresh_tidal(session) -> bool:
    """Attempt to refresh an expired TIDAL session and persist new tokens."""
    if not session.refresh_token:
        return False
    try:
        session.token_refresh(session.refresh_token)
        if session.check_login():
            _save_tidal_tokens_to_redis(session)
            logger.info("TIDAL token refreshed successfully")
            return True
    except Exception as e:
        logger.warning("TIDAL token refresh failed: %s", e)
    return False


def _load_tidal_tokens_from_redis():
    """Load TIDAL tokens from Redis (persisted after last refresh)."""
    import redis as redis_lib

    try:
        r = redis_lib.from_url(
            os.environ.get("REDIS_URL", "redis://redis:6379/0"),
            decode_responses=True,
        )
        tokens = r.hgetall("tidal:tokens")
        if tokens and tokens.get("access_token"):
            return tokens
    except Exception as e:
        # Legitimate fallback: env vars / token file are tried next
        logger.debug("Failed to load TIDAL tokens from Redis: %s", e)
    return None


def _get_tidal_session():
    """Load TIDAL session with automatic token refresh.

    Resolution order:
    1. Redis (tokens persisted from last successful refresh)
    2. Env vars (initial bootstrap from .env on VPS)
    3. Token file (dev fallback)

    If tokens are expired, attempts refresh via tidalapi and persists
    new tokens to Redis for subsequent calls.
    """
    import tidalapi

    session = tidalapi.Session()

    # 1. Try Redis first (refreshed tokens survive container restarts)
    redis_tokens = _load_tidal_tokens_from_redis()
    if redis_tokens:
        session.load_oauth_session(
            token_type=redis_tokens.get("token_type", "Bearer"),
            access_token=redis_tokens["access_token"],
            refresh_token=redis_tokens.get("refresh_token") or None,
            expiry_time=_parse_expiry(redis_tokens.get("expiry_time")),
        )
        if session.check_login():
            return session
        logger.info("TIDAL Redis tokens expired, attempting refresh")
        if _try_refresh_tidal(session):
            return session

    # 2. Try env vars (production bootstrap)
    access_token = os.environ.get("TIDAL_ACCESS_TOKEN")
    if access_token:
        session.load_oauth_session(
            token_type=os.environ.get("TIDAL_TOKEN_TYPE", "Bearer"),
            access_token=access_token,
            refresh_token=os.environ.get("TIDAL_REFRESH_TOKEN"),
            expiry_time=_parse_expiry(os.environ.get("TIDAL_EXPIRY")),
        )
        if session.check_login():
            _save_tidal_tokens_to_redis(session)
            return session
        logger.info("TIDAL env var tokens expired, attempting refresh")
        if _try_refresh_tidal(session):
            return session

    # 3. Fallback: token file (dev) — path overridable to point outside the repo
    token_file = Path(
        os.environ.get(
            "TIDAL_TOKEN_FILE",
            str(Path(__file__).parent.parent / "scripts" / ".tidal_tokens.json"),
        )
    )
    if token_file.exists():
        tokens = json.loads(token_file.read_text())
        session.load_oauth_session(
            token_type=tokens.get("token_type", "Bearer"),
            access_token=tokens["access_token"],
            refresh_token=tokens.get("refresh_token"),
            expiry_time=_parse_expiry(tokens.get("expiry_time")),
        )
        if session.check_login():
            return session
        logger.info("TIDAL token file expired, attempting refresh")
        if _try_refresh_tidal(session):
            return session

    raise RuntimeError(
        "TIDAL: no valid session. Re-run bootstrap_tidal_tokens.py tidal or set TIDAL env vars."
    )


def _tidal_playlist(session, external_id: str):
    """Load a TIDAL playlist, translating a confirmed 404 into PlaylistGoneError.

    Only tidalapi's ObjectNotFound and a real HTTP 404 are translated;
    anything else (auth, quota, 5xx) propagates unchanged.
    """
    from tidalapi.exceptions import ObjectNotFound

    try:
        return session.playlist(external_id)
    except ObjectNotFound as e:
        raise PlaylistGoneError("tidal", external_id) from e
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            raise PlaylistGoneError("tidal", external_id) from e
        raise


def fetch_tidal_meta(external_id: str) -> PlaylistMeta:
    session = _get_tidal_session()
    playlist = _tidal_playlist(session, external_id)
    return PlaylistMeta(
        title=playlist.name,
        track_count=playlist.num_tracks,
        owner=getattr(playlist.creator, "name", None) if playlist.creator else None,
        description=playlist.description,
        cover_url=playlist.image(640) if hasattr(playlist, "image") else None,
    )


def fetch_tidal_tracks(external_id: str) -> list[SourceTrack]:
    session = _get_tidal_session()
    playlist = _tidal_playlist(session, external_id)
    tidal_tracks = playlist.tracks()

    tracks = []
    for t in tidal_tracks:
        with _limiter.acquire_sync("tidal"):
            artist_name = t.artist.name if t.artist else None
            tracks.append(
                SourceTrack(
                    external_id=str(t.id),
                    title=t.name,
                    artist=artist_name,
                    isrc=getattr(t, "isrc", None),
                    duration_ms=(t.duration or 0) * 1000 or None,
                )
            )
    return tracks


def search_tidal(query: str, limit: int = 20) -> list[dict]:
    """Search TIDAL for tracks matching `query`, newest-relevance first.

    Synchronous (tidalapi blocks). Returns normalized track dicts. Any failure
    to obtain a session or run the search propagates unchanged — graceful
    degradation is the caller's responsibility (mirrors the fetch_* contract).
    """
    session = _get_tidal_session()
    results = session.search(query)
    tidal_tracks = results.get("tracks", []) if isinstance(results, dict) else []

    items: list[dict] = []
    for t in tidal_tracks[:limit]:
        artist_name = t.artist.name if getattr(t, "artist", None) else None
        artwork_url = None
        album = getattr(t, "album", None)
        if album is not None and hasattr(album, "image"):
            try:
                artwork_url = album.image(320)
            except Exception:
                artwork_url = None
        items.append(
            {
                "source": "tidal",
                "external_id": str(t.id),
                "title": t.name,
                "artist": artist_name,
                "isrc": getattr(t, "isrc", None) or None,
                "duration_ms": (getattr(t, "duration", None) or 0) * 1000 or None,
                "artwork_url": artwork_url,
            }
        )
    return items


def fetch_tidal_track(track_id: str) -> dict:
    """Fetch a single TIDAL track's detail for a manual import.

    Synchronous (tidalapi blocks) — the async API calls this via
    run_in_threadpool. TIDAL exposes neither a deezer_id nor rich contributor
    roles, so artists are returned as a plain name list with role "primary".
    A confirmed absence becomes LookupError; other failures propagate.
    """
    from tidalapi.exceptions import ObjectNotFound

    session = _get_tidal_session()
    try:
        t = session.track(track_id)
    except ObjectNotFound as e:
        raise LookupError(f"TIDAL track {track_id} not found") from e
    if t is None:
        raise LookupError(f"TIDAL track {track_id} not found")

    raw_artists = getattr(t, "artists", None) or (
        [t.artist] if getattr(t, "artist", None) else []
    )
    # tidal_artist_id is deliberately NOT called "id": it is a TIDAL id and must
    # never be mistaken for (and written into) Artist.deezer_id downstream.
    artists = [
        {
            "name": a.name,
            "tidal_artist_id": str(a.id) if getattr(a, "id", None) else None,
        }
        for a in raw_artists
        if a and getattr(a, "name", None)
    ]

    artwork_url = None
    album = getattr(t, "album", None)
    if album is not None and hasattr(album, "image"):
        try:
            artwork_url = album.image(640)
        except Exception:
            artwork_url = None

    return {
        "title": t.name,
        "artist": artists[0]["name"] if artists else None,
        "artists": artists,
        "isrc": getattr(t, "isrc", None) or None,
        "duration_ms": (getattr(t, "duration", None) or 0) * 1000 or None,
        "cover_url": artwork_url,
        "release_date": None,
        "preview": None,
        "contributors": [],
    }


def tidal_has_changed(external_id: str, last_crawled_at) -> bool:
    """Check if a TIDAL playlist has been modified since last crawl."""
    from datetime import datetime, timezone

    if not last_crawled_at:
        return True

    session = _get_tidal_session()
    playlist = _tidal_playlist(session, external_id)
    last_updated = getattr(playlist, "last_updated", None)
    if not last_updated:
        return True

    last_crawled = datetime.fromisoformat(str(last_crawled_at)).replace(
        tzinfo=timezone.utc
    )
    if isinstance(last_updated, str):
        last_updated = datetime.fromisoformat(last_updated).replace(tzinfo=timezone.utc)
    elif last_updated.tzinfo is None:
        last_updated = last_updated.replace(tzinfo=timezone.utc)

    return last_updated > last_crawled


# ──────────────────────────────────────────────────────────────
# Spotify
# ──────────────────────────────────────────────────────────────


def fetch_spotify_meta(external_id: str) -> PlaylistMeta:
    from spotify_scraper import SpotifyClient

    client = SpotifyClient()
    try:
        playlist = client.get_playlist(external_id, max_tracks=0)
        return PlaylistMeta(
            title=playlist.name,
            track_count=playlist.total_tracks,
            owner=playlist.owner.name if playlist.owner else None,
            description=playlist.description,
            cover_url=playlist.images[0].url if playlist.images else None,
        )
    finally:
        client.close()


def fetch_spotify_tracks(external_id: str) -> list[SourceTrack]:
    from spotify_scraper import SpotifyClient

    client = SpotifyClient()
    try:
        playlist = client.get_playlist(external_id, max_tracks=None)
        tracks = []
        for pt in playlist.tracks:
            t = pt.track
            artist_name = t.artists[0].name if t.artists else None
            tracks.append(
                SourceTrack(
                    external_id=t.id,
                    title=t.name,
                    artist=artist_name,
                    isrc=None,  # not available via spotifyscraper
                    duration_ms=t.duration_ms,
                )
            )
        return tracks
    finally:
        client.close()


def spotify_has_changed(external_id: str, last_crawled_at) -> bool:
    """Spotify scraping has no reliable last-modified signal. Always crawl."""
    return True


# ──────────────────────────────────────────────────────────────
# Beatport (editorial curation playlists, C15)
# ──────────────────────────────────────────────────────────────

BEATPORT_DEFAULT_OWNER = "Beatport"


def _beatport_call(external_id: str, coro_factory):
    """Run a curation read, translating the API errors for the crawl.

    A 404 is the API confirming the playlist is gone → ``PlaylistGoneError``
    (the ONLY destructive-cleanup trigger). A run-wide stop (cap, 429, no
    token) → ``BeatportUnavailableError`` (transient skip). Any other failure
    propagates unchanged.
    """
    from workers.async_http import BeatportHTTPError, BeatportStopError
    from workers.beatport_curation import run_beatport

    try:
        return run_beatport(coro_factory)
    except BeatportStopError as e:
        # Before BeatportHTTPError: the stop errors are its subclasses.
        raise BeatportUnavailableError(external_id, e.reason) from e
    except BeatportHTTPError as e:
        if e.status_code == 404:
            raise PlaylistGoneError("beatport", external_id) from e
        raise


_BEATPORT_IMAGE_SIZE_RE = re.compile(r"/image_size/\d+x\d+/")


def _beatport_image_url(meta: dict) -> str | None:
    """Cover URL of a curation playlist payload.

    ``image.uri`` (else the ``dynamic_uri`` template sized like the catalog
    covers) when present; otherwise the first non-empty ``release_images`` entry
    (the real API v4 shape: a list of URL strings — a dict carrying ``uri`` is
    tolerated), resized to 500x500 through its ``/image_size/<W>x<H>/`` segment
    (kept as-is when the segment is absent).
    """
    image = meta.get("image")
    if isinstance(image, dict):
        if image.get("uri"):
            return image["uri"]
        dynamic = image.get("dynamic_uri")
        if dynamic:
            return dynamic.replace("{w}", "500").replace("{h}", "500")
    for entry in meta.get("release_images") or []:
        url = entry.get("uri") if isinstance(entry, dict) else entry
        if isinstance(url, str) and url.strip():
            return _BEATPORT_IMAGE_SIZE_RE.sub("/image_size/500x500/", url.strip(), count=1)
    return None


def _beatport_owner(meta: dict) -> str:
    person = meta.get("person") or meta.get("owner")
    if isinstance(person, dict):
        name = person.get("name") or person.get("username")
        if name:
            return name
    return BEATPORT_DEFAULT_OWNER


def fetch_beatport_meta(external_id: str) -> PlaylistMeta:
    from workers.beatport_curation import fetch_curation_playlist_meta

    meta = _beatport_call(
        external_id, lambda pool: fetch_curation_playlist_meta(pool, external_id)
    )
    track_count = meta.get("track_count")
    if track_count is None:
        track_count = meta.get("tracks_count")
    return PlaylistMeta(
        title=meta.get("name") or meta.get("title"),
        track_count=track_count,
        owner=_beatport_owner(meta),
        description=meta.get("description") or None,
        cover_url=_beatport_image_url(meta),
    )


def fetch_beatport_tracks(external_id: str) -> list[SourceTrack]:
    from workers.beatport_curation import (
        fetch_curation_playlist_tracks,
        track_to_source_track,
    )

    # Any page failure raises: a partial tracklist must never be returned as
    # complete (it would mark the unread tracks removed).
    raws = _beatport_call(
        external_id, lambda pool: fetch_curation_playlist_tracks(pool, external_id)
    )
    return [track_to_source_track(raw) for raw in raws]


def beatport_has_changed(external_id: str, last_crawled_at) -> bool:
    """No reliable last-modified signal on a curation playlist: always crawl.

    crawl_radar's adaptive cadence (C6.e) already bounds how often it runs.
    """
    return True


# ──────────────────────────────────────────────────────────────
# Dispatcher
# ──────────────────────────────────────────────────────────────

_FETCHERS = {
    "deezer": (fetch_deezer_meta, fetch_deezer_tracks, deezer_has_changed),
    "tidal": (fetch_tidal_meta, fetch_tidal_tracks, tidal_has_changed),
    "spotify": (fetch_spotify_meta, fetch_spotify_tracks, spotify_has_changed),
    "beatport": (fetch_beatport_meta, fetch_beatport_tracks, beatport_has_changed),
}


def get_fetchers(source: str):
    """Return (fetch_meta, fetch_tracks, has_changed) for a given source."""
    fetchers = _FETCHERS.get(source)
    if not fetchers:
        raise ValueError(f"Unknown source: {source}")
    return fetchers
