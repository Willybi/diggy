"""Low-level YouTube client for the DJ-set watch (C14.b, YouTube-first slice).

Pure/async building blocks — NO Celery, NO beat, NO lock, NO endpoint. The admin
router (add-by-URL) and the nightly watch task (L5) compose these. HTTP goes
through an INJECTED ``httpx.AsyncClient`` so every core is unit-testable with a
mock; the only convenience factory that creates a client is :func:`default_client`,
kept separate so the cores stay injectable.

Network cores + pure helpers:

- :func:`parse_channel_feed` (PURE) — parse a channel Atom feed into video dicts.
- :func:`fetch_channel_feed` — GET the ``videos.xml`` Atom feed + parse.
- :func:`fetch_video_durations` — YouTube Data API ``videos.list`` → seconds map.
- :func:`fetch_video_snippets` / :func:`fetch_comment_threads` — description and
  top comments of a video, read by the C14.c tracklist task. A key-level refusal
  (quota, invalid key) raises :class:`YouTubeQuotaError`, which stops the run.
- :func:`uploads_playlist_id` (PURE) — a « UC… » channel id → its « UU… » uploads
  playlist id (no network — a documented YouTube invariant).
- :func:`fetch_channel_uploads` — page the uploads playlist (``playlistItems.list``)
  for the one-shot historical backfill (L7), video dicts shaped like the feed.
- :func:`resolve_channel_id` — a URL/handle → the « UC… » channel id.
- :func:`fetch_channel_title` — a « UC… » channel id → its display title.
- :func:`search_channels` — a free-text query → N channel hits (add-by-search).
- :func:`upsert_youtube_set` — upsert a metadata-only YouTube ``DJSet``, then
  reconcile a new row with its twins.

Guiding rule, mirroring the rest of the pipeline (project invariant #4 — err
toward separation): the row is always created, and only attached to another set
through ``services.set_twin_service`` (a duplicate is cheap storage, a bad merge is
corruption). And, like :class:`~workers.async_http.DeezerHTTPError`, an HTTP failure
raises a typed error and stamps nothing.
"""

import logging
import os
import re
from datetime import datetime, timezone

import httpx
from defusedxml.ElementTree import fromstring as _xml_fromstring
from models import DJSet
from services.set_dedup_service import normalize_set_title
from services.set_twin_service import reconcile_twins_best_effort
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from utils import search_fold
from workers.set_title_meta import canonicalize_channel, extract_event_date

logger = logging.getLogger(__name__)

# ── Endpoints & constants ────────────────────────────────────────────────────

YOUTUBE_FEED_URL = "https://www.youtube.com/feeds/videos.xml"
YOUTUBE_DATA_API = "https://www.googleapis.com/youtube/v3"

# Atom + YouTube + Media RSS namespaces used by the channel feed.
_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_YT_NS = "{http://www.youtube.com/xml/schemas/2015}"
_MEDIA_NS = "{http://search.yahoo.com/mrss/}"

# A YouTube video's thumbnails and its watch page reuse the video id; sets are
# stored metadata-only (no SetTrack), so the same bucket as the TrackID importer.
YOUTUBE_SET_ARTWORK_BUCKET = "set-artworks"

# Data API videos.list caps at 50 ids per call.
_MAX_IDS_PER_CALL = 50

# One-shot historical backfill (L7) cap: how many uploads to page back through the
# channel's « uploads » playlist at add time. Env-tunable; the task passes it to
# :func:`fetch_channel_uploads`.
YOUTUBE_BACKFILL_MAX_VIDEOS = int(os.environ.get("YOUTUBE_BACKFILL_MAX_VIDEOS", "500"))

# A YouTube upload only counts as a DJ set past this duration (env-tunable); the
# GATE itself is applied by the L5 task via :func:`is_set_duration`.
YOUTUBE_MIN_SET_DURATION_SECONDS = int(
    os.environ.get("YOUTUBE_MIN_SET_DURATION_SECONDS", "1800")
)

# Callers' canonical default key; the cores take the key as an explicit arg so no
# core reads the env implicitly.
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")

# httpx defaults, aligned with async_http.py.
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "20.0"))
HTTP_CONNECT_TIMEOUT = float(os.environ.get("HTTP_CONNECT_TIMEOUT", "10.0"))

# ── Regexes ──────────────────────────────────────────────────────────────────

# ISO-8601 duration, YouTube form (P#DT#H#M#S). The whole time part is optional
# so a currently-airing live stream's "P0D" parses to 0 rather than failing.
_RE_ISO_DURATION = re.compile(
    r"^P(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)
# A « UC… » channel id is UC + 22 base64url chars.
_RE_CHANNEL_URL = re.compile(r"/channel/(UC[\w-]{22})")
_RE_RAW_UC = re.compile(r"^UC[\w-]{22}$")
# @handle anywhere (with or without the youtube.com/ prefix).
_RE_HANDLE = re.compile(r"@([A-Za-z0-9_.\-]+)")
# /c/name or /user/name legacy path.
_RE_C_PATH = re.compile(
    r"youtube\.com/(?:c|user)/([A-Za-z0-9_.\-]+)", re.IGNORECASE
)


class YouTubeHTTPError(Exception):
    """YouTube (feed or Data API) returned a non-200 status.

    Twin of :class:`~workers.async_http.DeezerHTTPError`: lets callers tell a
    feed/API failure apart from a legitimate empty result, so nothing is stamped
    during an outage.
    """

    def __init__(self, status_code: int, context: str):
        self.status_code = status_code
        self.context = context
        super().__init__(f"YouTube returned {status_code} on {context}")


class YouTubeQuotaError(YouTubeHTTPError):
    """The Data API refused the KEY itself (quota exhausted, key invalid…).

    Unlike a per-video refusal (comments disabled, private video), this stops a
    whole run: every following call would fail the same way and burn nothing but
    time. The 10 000 daily units are shared by every YouTube task. The message
    carries the status, the API reason and the endpoint name — never the URL nor
    the query parameters (they hold the key).
    """

    def __init__(self, status_code: int, reason: str, context: str):
        self.reason = reason
        super().__init__(status_code, f"{context} ({reason})")


# Data-API error reasons that mean "the key cannot be used any more today" —
# raised as YouTubeQuotaError whatever the status (keyInvalid comes as a 400).
_QUOTA_STOP_REASONS = frozenset({"quotaExceeded", "dailyLimitExceeded", "keyInvalid"})
# Statuses that stop the run whatever the reason (auth refused / rate limited).
_QUOTA_STOP_STATUSES = frozenset({401, 429})


def _error_reason(resp) -> str:
    """First ``error.errors[].reason`` of a Data-API error body, ``""`` if absent."""
    try:
        return resp.json()["error"]["errors"][0]["reason"] or ""
    except Exception:
        return ""


def _raise_if_quota_stop(resp, context: str) -> str:
    """Raise :class:`YouTubeQuotaError` on a key-level refusal, else return the reason.

    Never calls ``raise_for_status()``: httpx would put the request URL — and so
    the key — in the exception message.
    """
    reason = _error_reason(resp)
    if resp.status_code in _QUOTA_STOP_STATUSES or reason in _QUOTA_STOP_REASONS:
        raise YouTubeQuotaError(resp.status_code, reason or "unknown", context)
    return reason


# ── Pure helpers ─────────────────────────────────────────────────────────────


def _parse_atom_datetime(raw: str | None) -> datetime | None:
    """Parse an Atom ``published`` timestamp to an aware ``datetime`` or ``None``.

    YouTube emits RFC-3339 with a numeric offset ("2021-12-25T18:30:00+00:00");
    a trailing ``Z`` is normalised for ``fromisoformat``. A malformed value
    yields ``None`` (never raises).
    """
    if not raw:
        return None
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(txt)
    except ValueError:
        return None


# YouTube thumbnails, best-resolution first.
_THUMBNAIL_PREFERENCE = ("maxres", "standard", "high", "medium", "default")


def _best_thumbnail(thumbnails) -> str | None:
    """Pick the highest-resolution thumbnail URL from a Data API ``thumbnails`` map.

    A ``playlistItems`` snippet exposes ``thumbnails`` as a dict keyed by size
    (default/medium/high/standard/maxres), unlike the Atom feed's single URL.
    Returns the best available URL, or ``None`` when absent/malformed.
    """
    if not isinstance(thumbnails, dict):
        return None
    for key in _THUMBNAIL_PREFERENCE:
        thumb = thumbnails.get(key)
        if isinstance(thumb, dict) and thumb.get("url"):
            return thumb["url"]
    return None


def parse_channel_feed(xml_bytes) -> list[dict]:
    """Parse a channel Atom feed into a list of video dicts (PURE, defusedxml).

    Each dict is ``{video_id, title, published (datetime|None), thumbnail_url}``.
    Entries without a ``yt:videoId`` are skipped (malformed). Accepts ``bytes``
    or ``str``.
    """
    root = _xml_fromstring(xml_bytes)
    out: list[dict] = []
    for entry in root.iter(f"{_ATOM_NS}entry"):
        video_id = entry.findtext(f"{_YT_NS}videoId")
        if not video_id:
            continue
        title = entry.findtext(f"{_ATOM_NS}title")
        published = _parse_atom_datetime(entry.findtext(f"{_ATOM_NS}published"))
        thumbnail_url = None
        group = entry.find(f"{_MEDIA_NS}group")
        if group is not None:
            thumb = group.find(f"{_MEDIA_NS}thumbnail")
            if thumb is not None:
                thumbnail_url = thumb.get("url")
        out.append(
            {
                "video_id": video_id,
                "title": title,
                "published": published,
                "thumbnail_url": thumbnail_url,
            }
        )
    return out


def parse_iso8601_duration(iso: str | None) -> int | None:
    """Parse an ISO-8601 duration ("PT1H30M15S") to whole seconds, else ``None``.

    Handles the YouTube ``P#DT#H#M#S`` shape (days included) and the live-stream
    ``P0D`` → 0. An unparseable value returns ``None``.
    """
    if not iso:
        return None
    m = _RE_ISO_DURATION.match(iso.strip())
    if not m:
        return None
    days = int(m.group("days") or 0)
    hours = int(m.group("hours") or 0)
    minutes = int(m.group("minutes") or 0)
    seconds = int(m.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def is_set_duration(seconds: int | None) -> bool:
    """True when ``seconds`` clears :data:`YOUTUBE_MIN_SET_DURATION_SECONDS`.

    The duration GATE the L5 task applies to keep only full sets (not shorts /
    clips). ``None`` (unknown duration) is treated as NOT a set.
    """
    return seconds is not None and seconds >= YOUTUBE_MIN_SET_DURATION_SECONDS


def watch_url(video_id: str) -> str:
    """Canonical watch URL for a video id."""
    return f"https://www.youtube.com/watch?v={video_id}"


def default_client() -> httpx.AsyncClient:
    """Convenience ``httpx.AsyncClient`` for callers that don't inject one.

    The cores take an INJECTED client (mockable in tests); this factory exists
    only so the router/task have a sane default in prod. Kept separate so no
    core creates hidden I/O.
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(HTTP_TIMEOUT, connect=HTTP_CONNECT_TIMEOUT),
        follow_redirects=True,
    )


def _chunks(seq: list, size: int):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


# ── Network cores (injected client) ──────────────────────────────────────────


async def fetch_channel_feed(client: httpx.AsyncClient, channel_id: str) -> list[dict]:
    """GET a channel's Atom feed and parse it into video dicts.

    Raises :class:`YouTubeHTTPError` on a non-200 (stamps nothing).
    """
    resp = await client.get(YOUTUBE_FEED_URL, params={"channel_id": channel_id})
    if resp.status_code != 200:
        raise YouTubeHTTPError(resp.status_code, f"feed:{channel_id}")
    return parse_channel_feed(resp.content)


async def fetch_video_durations(
    client: httpx.AsyncClient, video_ids, api_key: str
) -> dict[str, int]:
    """Return ``{video_id: duration_seconds}`` via the Data API ``videos.list``.

    Batches ≤50 ids per call and parses ``contentDetails.duration``. A falsy
    ``api_key`` degrades gracefully to ``{}`` (logs a warning, never raises) so a
    missing key never crashes the caller. A non-200 raises
    :class:`YouTubeHTTPError`.
    """
    if not api_key:
        logger.warning(
            "fetch_video_durations: no YouTube Data API key — skipping durations"
        )
        return {}
    ids = [v for v in (video_ids or []) if v]
    if not ids:
        return {}
    out: dict[str, int] = {}
    for batch in _chunks(ids, _MAX_IDS_PER_CALL):
        resp = await client.get(
            f"{YOUTUBE_DATA_API}/videos",
            params={
                "part": "contentDetails",
                "id": ",".join(batch),
                "key": api_key,
            },
        )
        if resp.status_code != 200:
            raise YouTubeHTTPError(resp.status_code, "videos.list")
        for item in resp.json().get("items", []):
            vid = item.get("id")
            iso = (item.get("contentDetails") or {}).get("duration")
            secs = parse_iso8601_duration(iso)
            if vid and secs is not None:
                out[vid] = secs
    return out


async def fetch_video_snippets(
    client: httpx.AsyncClient, video_ids, api_key: str
) -> dict[str, dict]:
    """Return ``{video_id: {published_at, channel_id, description}}`` (C14.c).

    Data API ``videos.list`` ``part=snippet``, ≤50 ids per call (1 quota unit per
    call). A video missing from the response (deleted, private) is simply absent
    from the dict. A key-level refusal raises :class:`YouTubeQuotaError`; any
    other non-200 raises :class:`YouTubeHTTPError` (the batch is not read, stamps
    nothing). A falsy ``api_key`` degrades to ``{}`` with a warning.
    """
    if not api_key:
        logger.warning(
            "fetch_video_snippets: no YouTube Data API key — skipping snippets"
        )
        return {}
    ids = [v for v in (video_ids or []) if v]
    out: dict[str, dict] = {}
    for batch in _chunks(ids, _MAX_IDS_PER_CALL):
        resp = await client.get(
            f"{YOUTUBE_DATA_API}/videos",
            params={"part": "snippet", "id": ",".join(batch), "key": api_key},
        )
        if resp.status_code != 200:
            _raise_if_quota_stop(resp, "videos.list")
            raise YouTubeHTTPError(resp.status_code, "videos.list")
        for item in resp.json().get("items", []):
            vid = item.get("id")
            if not vid:
                continue
            snippet = item.get("snippet") or {}
            out[vid] = {
                "published_at": snippet.get("publishedAt"),
                "channel_id": snippet.get("channelId"),
                "description": snippet.get("description") or "",
            }
    return out


async def fetch_comment_threads(
    client: httpx.AsyncClient, video_id: str, api_key: str
) -> tuple[list[dict] | None, str | None]:
    """Read ONE page of a video's top-level comments (C14.c, 1 quota unit).

    ``commentThreads.list`` ``part=snippet``, the 100 most relevant comments in
    plain text. Returns ``([{"text", "published_at"}], None)``, or
    ``(None, "<status>:<reason>")`` when the refusal is specific to the video
    (comments disabled, members-only, video gone…): a measured outcome, not a
    crash. A key-level refusal raises :class:`YouTubeQuotaError`. The reason
    string never contains the URL nor the key.
    """
    resp = await client.get(
        f"{YOUTUBE_DATA_API}/commentThreads",
        params={
            "part": "snippet",
            "videoId": video_id,
            "maxResults": 100,
            "order": "relevance",
            "textFormat": "plainText",
            "key": api_key,
        },
    )
    if resp.status_code != 200:
        reason = _raise_if_quota_stop(resp, "commentThreads.list")
        return None, f"{resp.status_code}:{reason or 'unknown'}"
    comments: list[dict] = []
    for item in resp.json().get("items", []):
        top = ((item.get("snippet") or {}).get("topLevelComment") or {}).get(
            "snippet"
        ) or {}
        comments.append(
            {
                "text": top.get("textOriginal") or top.get("textDisplay") or "",
                "published_at": top.get("publishedAt"),
            }
        )
    return comments, None


def uploads_playlist_id(channel_id: str) -> str:
    """Return the « uploads » playlist id for a « UC… » channel id (PURE, no I/O).

    A YouTube channel's automatic « uploads » playlist reuses the channel id with
    the leading ``UC`` swapped for ``UU`` (a documented YouTube invariant), so no
    API call is needed to find it. The input MUST be a « UC… » channel id — an
    explicit precondition (callers resolve a raw id via :func:`resolve_channel_id`
    first); anything else raises ``ValueError`` rather than silently building a
    bogus playlist id.
    """
    if not channel_id or not channel_id.startswith("UC"):
        raise ValueError(f"not a « UC… » channel id: {channel_id!r}")
    return "UU" + channel_id[2:]


async def fetch_channel_uploads(
    client: httpx.AsyncClient,
    channel_id: str,
    api_key: str,
    *,
    max_videos: int = YOUTUBE_BACKFILL_MAX_VIDEOS,
) -> list[dict]:
    """Page a channel's « uploads » playlist → up to ``max_videos`` video dicts.

    Backs the one-shot historical backfill (L7): where the Atom feed only carries
    the ~15 most recent uploads, the Data API ``playlistItems.list`` on the
    ``UU…`` uploads playlist (:func:`uploads_playlist_id`) walks the whole history,
    most-recent first, paginating on ``nextPageToken`` until ``max_videos`` are
    collected or the playlist ends.

    Each item is mapped to the SAME shape as :func:`parse_channel_feed`
    (``{video_id, title, published (datetime|None), thumbnail_url}``) so
    :func:`upsert_youtube_set` consumes it unchanged. A falsy ``api_key`` degrades
    gracefully to ``[]`` (logs a warning, never raises). A non-200 raises
    :class:`YouTubeHTTPError`. Reaching ``max_videos`` with more uploads still
    pending logs a warning (never a silent truncation).
    """
    if not api_key:
        logger.warning(
            "fetch_channel_uploads: no YouTube Data API key — skipping backfill"
        )
        return []
    playlist_id = uploads_playlist_id(channel_id)
    out: list[dict] = []
    page_token: str | None = None
    while len(out) < max_videos:
        params = {
            "part": "snippet",
            "playlistId": playlist_id,
            "maxResults": _MAX_IDS_PER_CALL,
            "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        resp = await client.get(f"{YOUTUBE_DATA_API}/playlistItems", params=params)
        if resp.status_code != 200:
            raise YouTubeHTTPError(resp.status_code, "playlistItems.list")
        data = resp.json()
        for item in data.get("items", []):
            snippet = item.get("snippet") or {}
            video_id = (snippet.get("resourceId") or {}).get("videoId")
            if not video_id:
                continue
            out.append(
                {
                    "video_id": video_id,
                    "title": snippet.get("title"),
                    "published": _parse_atom_datetime(snippet.get("publishedAt")),
                    "thumbnail_url": _best_thumbnail(snippet.get("thumbnails")),
                }
            )
            if len(out) >= max_videos:
                break
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    if page_token and len(out) >= max_videos:
        logger.warning(
            "fetch_channel_uploads: reached max_videos=%d for channel %s "
            "(more uploads remain, not fetched)",
            max_videos,
            channel_id,
        )
    return out


def _extract_handle(text: str) -> str | None:
    """Pull a handle ("@name") or a /c//user/ name out of ``text`` (no network)."""
    m = _RE_HANDLE.search(text)
    if m:
        return "@" + m.group(1)
    m = _RE_C_PATH.search(text)
    if m:
        return m.group(1)
    return None


async def _resolve_by_handle(
    client: httpx.AsyncClient, handle: str, api_key: str
) -> str | None:
    resp = await client.get(
        f"{YOUTUBE_DATA_API}/channels",
        params={"part": "id", "forHandle": handle, "key": api_key},
    )
    if resp.status_code != 200:
        raise YouTubeHTTPError(resp.status_code, "channels.list")
    items = resp.json().get("items", [])
    return items[0].get("id") if items else None


async def _resolve_by_search(
    client: httpx.AsyncClient, query: str, api_key: str
) -> str | None:
    resp = await client.get(
        f"{YOUTUBE_DATA_API}/search",
        params={
            "part": "snippet",
            "type": "channel",
            "q": query,
            "maxResults": 1,
            "key": api_key,
        },
    )
    if resp.status_code != 200:
        raise YouTubeHTTPError(resp.status_code, "search.list")
    items = resp.json().get("items", [])
    if not items:
        return None
    return (items[0].get("id") or {}).get("channelId")


async def resolve_channel_id(
    client: httpx.AsyncClient, url_or_handle: str, api_key: str
) -> str | None:
    """Resolve a channel URL / handle / raw id to a « UC… » channel id, or ``None``.

    A « UC… » id already present (raw, or inside ``/channel/UC…``) is extracted by
    regex WITHOUT any network call. Otherwise a handle (``@name``) or a
    ``/c/``/``/user/`` name is resolved via the Data API (``channels.list``,
    falling back to ``search``). A falsy ``api_key`` with a non-UC input degrades
    gracefully to ``None`` (logs a warning). A non-200 raises
    :class:`YouTubeHTTPError`.
    """
    if not url_or_handle:
        return None
    text = url_or_handle.strip()

    # 1. Direct « UC… » id — no network.
    m = _RE_CHANNEL_URL.search(text)
    if m:
        return m.group(1)
    if _RE_RAW_UC.match(text):
        return text

    # 2. Handle / legacy path → Data API.
    handle = _extract_handle(text)
    if not api_key:
        logger.warning(
            "resolve_channel_id: no API key for non-UC input %r — cannot resolve",
            text,
        )
        return None
    if handle:
        cid = await _resolve_by_handle(client, handle, api_key)
        if cid:
            return cid
    # 3. Last resort: free-text search.
    return await _resolve_by_search(client, handle or text, api_key)


async def fetch_channel_title(
    client: httpx.AsyncClient, channel_id: str, api_key: str
) -> str | None:
    """Return a channel's display title via the Data API ``channels.list``, or ``None``.

    Backs the L8 auto-name: when a channel is added by URL without an explicit
    name, we fetch its real title (``snippet.title``) rather than fall back to the
    raw « UC… » id. A falsy ``api_key`` degrades gracefully to ``None`` (logs a
    warning, never raises) so a missing key never crashes the caller. A non-200
    raises :class:`YouTubeHTTPError`; an empty ``items`` (unknown/removed channel)
    returns ``None``.
    """
    if not api_key:
        logger.warning(
            "fetch_channel_title: no YouTube Data API key — cannot fetch title"
        )
        return None
    resp = await client.get(
        f"{YOUTUBE_DATA_API}/channels",
        params={"part": "snippet", "id": channel_id, "key": api_key},
    )
    if resp.status_code != 200:
        raise YouTubeHTTPError(resp.status_code, "channels.list")
    items = resp.json().get("items", [])
    if not items:
        return None
    return (items[0].get("snippet") or {}).get("title")


async def search_channels(
    client: httpx.AsyncClient, query: str, api_key: str, *, limit: int = 6
) -> list[dict]:
    """Search YouTube for channels matching ``query`` → up to ``limit`` hit dicts.

    The GENERALISATION of :func:`_resolve_by_search` (which keeps only the first
    ``channelId``): backs the admin add-by-search UX where the operator types a
    name and picks the right channel from a list. Each item is
    ``{channel_id, title, description, thumbnail_url}`` (the ``default`` thumbnail).
    A falsy ``api_key`` degrades gracefully to ``[]`` (logs a warning, never raises,
    zero network) so a missing key never crashes the caller. A non-200 raises
    :class:`YouTubeHTTPError`; malformed items (no ``channelId``) are skipped
    defensively.

    NB quota: each ``search.list`` call costs 100 YouTube Data API units — callers
    gate the query length so a stray keystroke never spends the quota.
    """
    if not api_key:
        logger.warning(
            "search_channels: no YouTube Data API key — skipping channel search"
        )
        return []
    resp = await client.get(
        f"{YOUTUBE_DATA_API}/search",
        params={
            "part": "snippet",
            "type": "channel",
            "q": query,
            "maxResults": limit,
            "key": api_key,
        },
    )
    if resp.status_code != 200:
        raise YouTubeHTTPError(resp.status_code, "search.list")
    out: list[dict] = []
    for item in resp.json().get("items", []):
        channel_id = (item.get("id") or {}).get("channelId")
        if not channel_id:
            continue
        snippet = item.get("snippet") or {}
        thumbnails = snippet.get("thumbnails") or {}
        out.append(
            {
                "channel_id": channel_id,
                "title": snippet.get("title"),
                "description": snippet.get("description"),
                "thumbnail_url": (thumbnails.get("default") or {}).get("url"),
            }
        )
    return out


def _int_stat(stats: dict, key: str) -> int:
    try:
        return int(stats.get(key) or 0)
    except (TypeError, ValueError):
        return 0


async def fetch_channels_info(
    client: httpx.AsyncClient, channel_ids, api_key: str
) -> dict[str, dict]:
    """Return ``{channel_id: {"title", "subscribers", "video_count"}}`` (C14.d L4).

    ``channels.list`` ``part=snippet,statistics``, ≤50 ids per call (1 quota unit
    per call). A hidden subscriber count reads as 0. A channel missing from the
    response (deleted, terminated) is absent from the dict. A key-level refusal
    raises :class:`YouTubeQuotaError`, any other non-200 :class:`YouTubeHTTPError`.
    A falsy ``api_key`` degrades to ``{}`` with a warning.
    """
    if not api_key:
        logger.warning("fetch_channels_info: no YouTube Data API key — skipping")
        return {}
    ids: list[str] = []
    for raw in channel_ids or []:
        if raw and raw not in ids:
            ids.append(raw)
    out: dict[str, dict] = {}
    for batch in _chunks(ids, _MAX_IDS_PER_CALL):
        resp = await client.get(
            f"{YOUTUBE_DATA_API}/channels",
            params={
                "part": "snippet,statistics",
                "id": ",".join(batch),
                "maxResults": _MAX_IDS_PER_CALL,
                "key": api_key,
            },
        )
        if resp.status_code != 200:
            _raise_if_quota_stop(resp, "channels.list")
            raise YouTubeHTTPError(resp.status_code, "channels.list")
        for item in resp.json().get("items", []):
            cid = item.get("id")
            if not cid:
                continue
            stats = item.get("statistics") or {}
            out[cid] = {
                "title": (item.get("snippet") or {}).get("title"),
                "subscribers": _int_stat(stats, "subscriberCount"),
                "video_count": _int_stat(stats, "videoCount"),
            }
    return out


async def _lookup_channel(
    client: httpx.AsyncClient, param: str, value: str, api_key: str
) -> str | None:
    """One ``channels.list`` lookup by ``forHandle``/``forUsername`` (1 unit).

    A key-level refusal raises :class:`YouTubeQuotaError`; a 5xx raises
    :class:`YouTubeHTTPError`; another 4xx (malformed handle…) reads as "not found".
    """
    resp = await client.get(
        f"{YOUTUBE_DATA_API}/channels",
        params={"part": "id", param: value, "key": api_key},
    )
    if resp.status_code != 200:
        _raise_if_quota_stop(resp, "channels.list")
        if resp.status_code >= 500:
            raise YouTubeHTTPError(resp.status_code, "channels.list")
        return None
    items = resp.json().get("items", [])
    return items[0].get("id") if items else None


async def resolve_channel_refs(
    client: httpx.AsyncClient, refs, api_key: str
) -> tuple[dict[tuple[str, str], str], int]:
    """Turn ``parse_youtube_ref`` refs into « UC… » ids → ``(mapping, units)``.

    ``mapping`` = ``{(kind, ref): channel_id}`` for the refs that resolved;
    ``units`` = quota units spent. A ``channel_id`` ref costs nothing. A
    ``handle`` → ``forHandle``, a ``user`` → ``forUsername`` (1 unit each). A
    ``custom`` (/c/) ref has no direct lookup: tried as a handle, then as a
    username; still unresolved → ignored. Never ``search.list`` (100 units, a
    manual admin action only). A falsy ``api_key`` resolves only the
    ``channel_id`` refs (warning).
    """
    mapping: dict[tuple[str, str], str] = {}
    units = 0
    warned = False
    for item in refs or []:
        if not item:
            continue
        kind, ref = item
        if not ref or (kind, ref) in mapping:
            continue
        if kind == "channel_id":
            mapping[(kind, ref)] = ref
            continue
        if not api_key:
            if not warned:
                logger.warning(
                    "resolve_channel_refs: no YouTube Data API key — handles skipped"
                )
                warned = True
            continue
        if kind == "handle":
            attempts = [("forHandle", ref)]
        elif kind == "user":
            attempts = [("forUsername", ref)]
        elif kind == "custom":
            attempts = [("forHandle", "@" + ref), ("forUsername", ref)]
        else:
            continue
        for param, value in attempts:
            units += 1
            cid = await _lookup_channel(client, param, value, api_key)
            if cid:
                mapping[(kind, ref)] = cid
                break
    return mapping, units


# ── Upsert ───────────────────────────────────────────────────────────────────


async def upsert_youtube_set(
    db: AsyncSession,
    *,
    video: dict,
    channel_name: str,
    channel_external_id: str | None = None,
) -> tuple[DJSet, bool]:
    """Upsert a metadata-only YouTube ``DJSet``. Returns (set, created).

    The row is upserted on ``(external_id=video_id, source='youtube')`` — updated
    in place if present, else added, even when a twin exists under another source:
    it keeps the YouTube link and the duration, and spares the next crawl a second
    durations lookup. The set is METADATA-ONLY: no ``SetTrack`` rows. ``duration_ms``
    is taken from ``video`` when the caller (L5) has enriched it. Artwork upload
    from the thumbnail is best-effort (never blocks). The row is flushed so its
    id is available.

    A new row is then reconciled with its twins, best-effort: a failure never undoes
    the creation. It runs after the artwork so a virtual parent can inherit it.

    ``channel_external_id`` (C14.d) is the « UC… » id of the hosting channel when
    the caller knows it; it is written when given, never cleared by ``None``.
    """
    video_id = video["video_id"]
    title = video.get("title") or "Untitled"
    published = video.get("published")
    played_date = published.date() if published else None
    event_date = extract_event_date(title)
    now = datetime.now(timezone.utc)

    result = await db.execute(
        select(DJSet).where(
            DJSet.external_id == video_id, DJSet.source == "youtube"
        )
    )
    existing = result.scalar_one_or_none()

    if existing:
        dj_set = existing
        created = False
    else:
        dj_set = DJSet(
            external_id=video_id,
            source="youtube",
            created_at=now,
        )
        db.add(dj_set)
        created = True

    dj_set.title = title
    dj_set.source_url = watch_url(video_id)
    dj_set.played_date = played_date
    dj_set.duration_ms = video.get("duration_ms")
    dj_set.channel = channel_name
    dj_set.channel_canonical = canonicalize_channel(channel_name)
    if channel_external_id:
        dj_set.channel_external_id = channel_external_id
    dj_set.event_date = event_date
    dj_set.styles = []
    dj_set.search_text = search_fold(title)
    # Normalize at the YT funnel (AV12): the import-time global backfill that
    # used to catch NULL-title sets from every source was removed, so each
    # source normalizes its own. Title-derived, recomputed per upsert like
    # search_text above — keeps the dedup base_title consistent with the title.
    _meta = normalize_set_title(title)
    dj_set.normalized_title = _meta.text
    dj_set.part_number = _meta.part_number
    dj_set.part_total = _meta.part_total
    dj_set.last_crawled_at = now

    await db.flush()

    # Artwork best-effort — a failure must never abort the import.
    thumbnail_url = video.get("thumbnail_url")
    if thumbnail_url and not dj_set.has_artwork:
        try:
            from services.image_service import ImageService

            ImageService.ensure_bucket(YOUTUBE_SET_ARTWORK_BUCKET)
            if ImageService.upload_from_url(
                thumbnail_url, YOUTUBE_SET_ARTWORK_BUCKET, f"{dj_set.id}.jpg"
            ):
                dj_set.has_artwork = True
        except Exception:
            logger.warning(
                "youtube artwork upload failed for set %s", dj_set.id, exc_info=True
            )

    if created:
        await reconcile_twins_best_effort(db, dj_set)

    return dj_set, created
