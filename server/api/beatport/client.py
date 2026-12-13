"""Sync Beatport client — Beatport API v4 (catalog endpoints).

Until 2026-11-07 this module scraped the Next.js pages of www.beatport.com
(``__NEXT_DATA__``). Cloudflare now puts a JavaScript challenge in front of the
whole site (every request gets a 403 "Just a moment"), so the client reads the
official JSON API ``https://api.beatport.com/v4`` instead, authenticated by the
OAuth bearer token that ``beatport.auth`` owns (E3, lot L1).

The module also holds the PURE helpers shared with the async twin
``workers.enrichment._search_beatport_async`` (normalisation + the X3/X4 match
validation), so both paths pick a track with exactly the same rules.
"""

import logging
import re
import time
import unicodedata

import requests

from beatport.auth import USER_AGENT, get_auth

logger = logging.getLogger(__name__)

RATE_LIMIT = 1.5  # seconds between API calls (conservative, single-shot admin use)
HTTP_TIMEOUT = 20

# API v4 catalog endpoints (shared with the async twin).
TRACKS_PATH = "/catalog/tracks/"  # ?isrc=…  → {"results": [track…]}
SEARCH_PATH = "/catalog/search/"  # ?q=…&type=tracks|releases → {"tracks"|"releases": […]}
RELEASE_TRACKS_PATH = "/catalog/releases/{release_id}/tracks/"  # → {"results": […]}
ISRC_PAGE_SIZE = 20  # one ISRC can span several releases (Extended / Radio Edit…)
SEARCH_PAGE_SIZE = 10
RELEASE_TRACKS_PAGE_SIZE = 100

# Beatport key name → Camelot notation. The API normally ships the Camelot pair
# (``key.camelot_number`` + ``key.camelot_letter``); this table is the fallback
# when only ``key.name`` is present.
_KEY_TO_CAMELOT = {
    "Ab Minor": "1A",
    "G# Minor": "1A",
    "B Major": "1B",
    "Cb Major": "1B",
    "Eb Minor": "2A",
    "D# Minor": "2A",
    "F# Major": "2B",
    "Gb Major": "2B",
    "Bb Minor": "3A",
    "A# Minor": "3A",
    "Db Major": "3B",
    "C# Major": "3B",
    "F Minor": "4A",
    "Ab Major": "4B",
    "G# Major": "4B",
    "C Minor": "5A",
    "Eb Major": "5B",
    "D# Major": "5B",
    "G Minor": "6A",
    "Bb Major": "6B",
    "A# Major": "6B",
    "D Minor": "7A",
    "F Major": "7B",
    "E# Major": "7B",
    "A Minor": "8A",
    "C Major": "8B",
    "E Minor": "9A",
    "Fb Minor": "9A",
    "G Major": "9B",
    "B Minor": "10A",
    "Cb Minor": "10A",
    "D Major": "10B",
    "F# Minor": "11A",
    "Gb Minor": "11A",
    "A Major": "11B",
    "C# Minor": "12A",
    "Db Minor": "12A",
    "E Major": "12B",
    "Fb Major": "12B",
}


def _key_to_camelot(key_name: str | None) -> str | None:
    """Convert a Beatport key name (e.g. 'Ab Minor') to Camelot (e.g. '1A')."""
    if not key_name:
        return None
    return _KEY_TO_CAMELOT.get(key_name)


def _named_ref(obj) -> dict | None:
    """``{"id", "name"}`` of an API v4 genre / sub-genre object, else None."""
    if not isinstance(obj, dict):
        return None
    if obj.get("id") is None and not obj.get("name"):
        return None
    return {"id": obj.get("id"), "name": obj.get("name")}


def _normalize_api_track(raw: dict) -> dict:
    """Normalize an API v4 track to the dict ``enrich_from_beatport`` consumes.

    Same output shape as the scrape era (``id, name, mix_name, artists, bpm,
    key`` as a Camelot string, ``isrc, label, genre, release{name, label,
    image.dynamic_uri}, publish_date, length_ms``), so the enrichment write path
    and every cached/bundled payload stay unchanged. C16 added (additively) the
    genre ``id`` next to its ``name`` and a ``sub_genre`` ``{"id", "name"}``
    (None when absent); a payload produced before carries neither and stays
    accepted everywhere.
    """
    release = raw.get("release") or {}
    # The label lives under release.label; tolerate a top-level one too.
    label_obj = release.get("label") or raw.get("label") or {}
    label_name = label_obj.get("name") if isinstance(label_obj, dict) else None
    genre_obj = raw.get("genre") or {}
    key_obj = raw.get("key") or {}

    camelot = None
    if key_obj.get("camelot_number") and key_obj.get("camelot_letter"):
        camelot = f"{key_obj['camelot_number']}{key_obj['camelot_letter']}"
    else:
        camelot = _key_to_camelot(key_obj.get("name"))

    release_image = release.get("image") or {}
    publish = raw.get("publish_date") or raw.get("new_release_date") or ""

    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "mix_name": raw.get("mix_name"),
        "artists": [
            {"id": a.get("id"), "name": a.get("name")}
            for a in (raw.get("artists") or [])
        ],
        "bpm": raw.get("bpm"),
        "key": camelot,
        "isrc": raw.get("isrc"),
        "label": {"name": label_name} if label_name else None,
        # C16 — the ids are kept (additive: ``genre["name"]`` is unchanged) so the
        # enrichment can write the canonical genre from the taxonomy.
        "genre": _named_ref(genre_obj),
        "sub_genre": _named_ref(raw.get("sub_genre")),
        "release": {
            "name": release.get("name"),
            "label": {"name": label_name} if label_name else None,
            "image": {
                "dynamic_uri": release_image.get("dynamic_uri"),
            },
        },
        "publish_date": str(publish)[:10] or None,
        "length_ms": raw.get("length_ms"),
    }


def _normalize_api_release(raw: dict) -> dict:
    """Normalize an API v4 release (search result) to ``{id, name, artists}``."""
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "artists": [
            {"id": a.get("id"), "name": a.get("name")}
            for a in (raw.get("artists") or [])
        ],
    }


_ARTIST_SEPARATORS = re.compile(
    r"\s*(?:,\s*|\s+&\s+|\s+feat\.?\s+|\s+ft\.?\s+|\s+x\s+|\s+vs\.?\s+)", re.IGNORECASE
)


def _fold(s: str) -> str:
    """Lowercase + strip diacritics for accent-insensitive comparison."""
    return unicodedata.normalize("NFD", s.lower()).encode("ascii", "ignore").decode()


def _artist_matches(bp_artists: list[dict], catalog_artist: str | None) -> bool:
    """Check if at least one Beatport artist matches the catalog artist string."""
    if not catalog_artist:
        return True
    if not bp_artists:
        return False
    catalog_names = [
        _fold(n.strip()) for n in _ARTIST_SEPARATORS.split(catalog_artist) if n.strip()
    ]
    bp_names = [_fold(a["name"]) for a in bp_artists if a.get("name")]
    for cat in catalog_names:
        for bp in bp_names:
            if cat in bp or bp in cat:
                return True
    return False


def _title_matches(bp_name: str | None, catalog_title: str | None) -> bool:
    """Check if a Beatport track name matches the catalog title (substring)."""
    if not catalog_title or not bp_name:
        return False
    cat = _fold(catalog_title)
    bp = _fold(bp_name)
    return cat in bp or bp in cat


def _release_title_matches(bp_track: dict, catalog_title: str | None) -> bool:
    """Strict, remix-aware title match for the release fallback (Strategy 3).

    A Beatport release shares ONE ``beatport_id`` across its whole tracklist, so
    picking the wrong track out of an EP stamps that id onto a DISTINCT recording
    (the X1 root cause: 94% of beatport_id groups span distinct recordings).
    Unlike the substring ``_title_matches`` (used only AFTER an artist-validated
    track search), this requires the normalized titles to be EQUAL. Version
    markers (remix/edit/extended/…) survive ``normalize_track_title`` while
    feat/original-mix noise is stripped, so an original never matches its remix
    and vice-versa. Beatport keeps the version in a separate ``mix_name`` field,
    so the full title is reconstructed before normalizing.
    """
    from workers.catalog_merge import normalize_track_title

    if not catalog_title:
        return False
    bp_name = bp_track.get("name")
    if not bp_name:
        return False
    mix = (bp_track.get("mix_name") or "").strip()
    full = f"{bp_name} ({mix})" if mix else bp_name
    return normalize_track_title(full) == normalize_track_title(catalog_title)


def _pick_best_track(
    results: list[dict], catalog_artist: str | None, catalog_title: str | None = None
) -> dict | None:
    """Return the first result matching both artist and title."""
    for t in results:
        if not _artist_matches(t.get("artists", []), catalog_artist):
            continue
        if catalog_title and not _title_matches(t.get("name"), catalog_title):
            continue
        return t
    return None


def _fold_isrc(isrc: str | None) -> str:
    return (isrc or "").strip().upper()


def _pick_isrc_track(
    results: list[dict],
    isrc: str,
    catalog_title: str | None = None,
    catalog_artist: str | None = None,
) -> dict | None:
    """Pick the track of an ISRC lookup (Strategy 1).

    The API's ``?isrc=`` filter can return several tracks: the same recording
    published on several releases (single + compilation), or sibling versions
    (Extended / Radio Edit) the label registered under one ISRC. Only results
    whose ISRC EQUALS the requested one are candidates — never a different ISRC,
    whatever the title says (an ISRC is the one per-recording identity we can
    trust; X1). Among several candidates: first the remix-aware exact title
    (``_release_title_matches``), then the artist+title validated pick, else the
    first candidate (same ISRC = same recording for the registrant).
    """
    want = _fold_isrc(isrc)
    if not want:
        return None
    candidates = [t for t in results if _fold_isrc(t.get("isrc")) == want]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    for t in candidates:
        if _release_title_matches(t, catalog_title):
            return t
    best = _pick_best_track(candidates, catalog_artist, catalog_title)
    if best:
        return best
    return candidates[0]


class BeatportClient:
    """Sync API v4 client (admin single-track enrich).

    Paced at one call per ``RATE_LIMIT`` seconds per instance. Non-200 responses
    raise ``requests.HTTPError`` (``raise_for_status``), except a 404 on a
    release tracklist which means "no such release" → empty list. A missing or
    refused token raises ``beatport.auth.BeatportAuthError``.
    """

    def __init__(self, auth=None, session: requests.Session | None = None):
        self._last_request_time = 0.0
        self._auth = auth
        self._session = session or requests.Session()

    def _get_auth(self):
        return self._auth or get_auth()

    def _send(self, path: str, params: dict | None, token: str) -> requests.Response:
        from beatport.auth import API_BASE

        elapsed = time.monotonic() - self._last_request_time
        if elapsed < RATE_LIMIT:
            time.sleep(RATE_LIMIT - elapsed)
        try:
            return self._session.get(
                f"{API_BASE}{path}",
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
                timeout=HTTP_TIMEOUT,
            )
        finally:
            self._last_request_time = time.monotonic()

    def _api_get(self, path: str, params: dict | None = None) -> requests.Response:
        """GET an API path; on a 401 invalidate the token and replay ONCE."""
        auth = self._get_auth()
        token = auth.get_access_token()
        resp = self._send(path, params, token)
        if resp.status_code == 401:
            auth.invalidate(token)
            resp = self._send(path, params, auth.get_access_token())
        return resp

    def _api_json(self, path: str, params: dict | None = None) -> dict:
        resp = self._api_get(path, params)
        resp.raise_for_status()
        return resp.json()

    # ── Public methods ──

    def search_track(self, title: str, artist: str | None = None) -> list[dict]:
        """Search Beatport for tracks by title+artist. Returns normalized dicts."""
        q = f"{artist} {title}" if artist else title
        data = self._api_json(
            SEARCH_PATH, {"q": q, "type": "tracks", "per_page": SEARCH_PAGE_SIZE}
        )
        return [_normalize_api_track(t) for t in (data.get("tracks") or [])]

    def search_track_by_isrc(
        self, isrc: str, title: str | None = None, artist: str | None = None
    ) -> dict | None:
        """Look a track up by ISRC. Returns the chosen match or None.

        ``title``/``artist`` (optional) only break ties when the ISRC maps to
        several Beatport tracks — see ``_pick_isrc_track``.
        """
        data = self._api_json(TRACKS_PATH, {"isrc": isrc, "per_page": ISRC_PAGE_SIZE})
        results = [_normalize_api_track(t) for t in (data.get("results") or [])]
        return _pick_isrc_track(results, isrc, title, artist)

    def search_releases(self, title: str, artist: str | None = None) -> list[dict]:
        """Search Beatport releases. Returns normalized release dicts."""
        q = f"{artist} {title}" if artist else title
        data = self._api_json(
            SEARCH_PATH, {"q": q, "type": "releases", "per_page": SEARCH_PAGE_SIZE}
        )
        return [_normalize_api_release(r) for r in (data.get("releases") or [])]

    def get_release_tracks(self, release_name: str, release_id: int) -> list[dict]:
        """Full tracklist of a release. ``release_name`` is kept for signature
        compatibility (the scrape URL needed a slug; the API only needs the id).
        A 404 = the release does not exist → empty list."""
        if not release_id:
            return []
        resp = self._api_get(
            RELEASE_TRACKS_PATH.format(release_id=release_id),
            {"per_page": RELEASE_TRACKS_PAGE_SIZE},
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        return [_normalize_api_track(t) for t in (resp.json().get("results") or [])]

    def search_release_fallback(
        self, title: str, artist: str | None = None
    ) -> dict | None:
        """Search releases, filter by artist, read the release tracklist.

        Only returns a track whose title matches (remix-aware) the requested one;
        a release track that does not match is never returned — not even when the
        release holds a single track, so the shared release ``beatport_id`` is
        never stamped onto the wrong recording.
        """
        releases = self.search_releases(title, artist)
        for rel in releases:
            if not _artist_matches(rel.get("artists", []), artist):
                continue
            tracks = self.get_release_tracks(rel["name"], rel["id"])
            for t in tracks:
                if _release_title_matches(t, title):
                    return t
        return None

    def search_track_validated(
        self, title: str, artist: str | None = None
    ) -> dict | None:
        """Search tracks with artist validation, falling back to releases."""
        # Strategy 1: track search with artist + title matching
        results = self.search_track(title, artist)
        match = _pick_best_track(results, artist, title)
        if match:
            return match

        # Strategy 2: release fallback
        return self.search_release_fallback(title, artist)
