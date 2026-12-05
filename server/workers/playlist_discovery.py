"""Playlist-discovery fetch layer (C15.0 — lot L3).

The I/O counterpart of :mod:`workers.playlist_scoring`: it (a) enumerates the
candidate editorial playlists on each platform and (b) turns one playlist into
a :class:`~workers.playlist_scoring.PlaylistSample` (tracks with ISRC, add date
and — for a bounded sample — release date). No decision and no DB write here:
the Celery task (L4) scores the samples and persists the outcome.

Every function is SYNCHRONOUS (called from a Celery task).

Errors follow the source-client contract (``workers.source_clients``):

* Deezer calls go through ``_deezer_get``, which validates both the HTTP status
  and the Deezer JSON error payload and raises typed errors. On an evaluated
  playlist a ``PlaylistGoneError`` (the playlist no longer exists) and a
  ``DeezerQuotaError`` (transient quota — the caller stops the Deezer pass) are
  re-raised unchanged.
* Tidal playlists are loaded through ``_tidal_playlist``, which translates a
  confirmed 404 / ``ObjectNotFound`` (and nothing else) into
  ``PlaylistGoneError("tidal", id)``.

Tunables are env vars ``PLAYLIST_DISCOVERY_<NAME>`` read once at import.
"""

import logging
import os
import time
from datetime import date, datetime, timezone

from workers.playlist_scoring import PlaylistSample, SampleTrack
from workers.source_clients import (
    DEEZER_API,
    PlaylistGoneError,
    _deezer_get,
    _parse_deezer_date,
    _tidal_playlist,
)

logger = logging.getLogger(__name__)


def _env_csv(name: str, default: str) -> list[str]:
    raw = os.environ.get(f"PLAYLIST_DISCOVERY_{name}", default)
    return [part.strip() for part in raw.split(",") if part.strip()]


# Deezer genre ids whose chart playlists reveal the editor accounts
# (0 = all genres, 106 = Electro, 113 = Dance).
DEEZER_GENRES = _env_csv("DEEZER_GENRES", "0,106,113")
# Tidal editorial pages browsed for playlists.
TIDAL_PAGES = _env_csv(
    "TIDAL_PAGES",
    "pages/genre_dance_electronic,pages/mood_djselector,pages/explore_new_music",
)
# At most N tracks (the most recently added) get a release date per playlist.
RELEASE_SAMPLE = int(os.environ.get("PLAYLIST_DISCOVERY_RELEASE_SAMPLE", 15))
# Pause (seconds) after each Deezer API call.
DEEZER_INTERVAL = float(os.environ.get("PLAYLIST_DISCOVERY_DEEZER_INTERVAL", 0.2))

# Marker identifying a Deezer editorial account in its display name
# ("Georges - Deezer Electronic Editor").
_EDITOR_MARKER = "editor"
# Page sizes of the Deezer list endpoints.
_DEEZER_CHART_LIMIT = 100
_DEEZER_USER_PLAYLISTS_LIMIT = 200
_DEEZER_TRACKS_LIMIT = 400
_TIDAL_TRACKS_LIMIT = 100


def _deezer_call(url: str, external_id: str) -> dict:
    """``_deezer_get`` followed by the discovery pause (rate courtesy)."""
    try:
        return _deezer_get(url, external_id)
    finally:
        if DEEZER_INTERVAL > 0:
            time.sleep(DEEZER_INTERVAL)


def _normalize_isrc(value) -> str | None:
    if not value:
        return None
    isrc = str(value).strip().upper()
    return isrc or None


def _to_date(value) -> date | None:
    """Coerce a Deezer "YYYY-MM-DD" string or a datetime/date to a ``date``."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _to_utc(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _dedup(ids) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for i in ids:
        key = str(i)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


# ──────────────────────────────────────────────────────────────
# Deezer
# ──────────────────────────────────────────────────────────────


def _deezer_editor_ids() -> list[str]:
    """Editor account ids found as creators of the genre chart playlists."""
    editors: dict[str, str] = {}
    for genre in DEEZER_GENRES:
        url = f"{DEEZER_API}/chart/{genre}/playlists?limit={_DEEZER_CHART_LIMIT}"
        data = _deezer_call(url, f"chart:{genre}")
        for pl in data.get("data", []):
            user = pl.get("user") if isinstance(pl, dict) else None
            if not isinstance(user, dict) or user.get("id") is None:
                continue
            name = user.get("name") or ""
            if _EDITOR_MARKER in name.lower():
                editors.setdefault(str(user["id"]), name)
    logger.info("playlist discovery: %d Deezer editor account(s) found", len(editors))
    return list(editors)


def enumerate_deezer_candidates() -> list[str]:
    """Ids of every playlist published by a Deezer editor account (deduplicated).

    A ``DeezerQuotaError`` propagates (the caller stops the Deezer pass); an
    editor account that no longer exists is skipped.
    """
    ids: list[str] = []
    for editor_id in _deezer_editor_ids():
        url = (
            f"{DEEZER_API}/user/{editor_id}/playlists"
            f"?limit={_DEEZER_USER_PLAYLISTS_LIMIT}"
        )
        try:
            while url:
                data = _deezer_call(url, f"user:{editor_id}")
                for pl in data.get("data", []):
                    if isinstance(pl, dict) and pl.get("id") is not None:
                        ids.append(str(pl["id"]))
                url = data.get("next")
        except PlaylistGoneError:
            logger.warning(
                "playlist discovery: Deezer editor %s no longer exists, skipped",
                editor_id,
            )
    result = _dedup(ids)
    logger.info("playlist discovery: %d Deezer candidate playlist(s)", len(result))
    return result


def _deezer_album_release_date(album_id: str, album_cache: dict) -> date | None:
    """Release date of a Deezer album, read at most once per run (cache)."""
    if album_id in album_cache:
        return album_cache[album_id]
    try:
        data = _deezer_call(f"{DEEZER_API}/album/{album_id}", f"album:{album_id}")
    except PlaylistGoneError:
        # A vanished ALBUM must not read as a vanished PLAYLIST: undated track.
        release = None
    else:
        release = _to_date(data.get("release_date"))
    album_cache[album_id] = release
    return release


def evaluate_deezer_playlist(external_id: str, album_cache: dict) -> PlaylistSample:
    """Build the :class:`PlaylistSample` of a Deezer playlist.

    Only the ``RELEASE_SAMPLE`` most recently added tracks get a release date
    (one ``album/{id}`` call per distinct album per run, via ``album_cache``);
    the others carry ``release_date=None``.

    Raises ``PlaylistGoneError`` / ``DeezerQuotaError`` unchanged.
    """
    meta = _deezer_call(f"{DEEZER_API}/playlist/{external_id}", external_id)
    tracks_data = _deezer_call(
        f"{DEEZER_API}/playlist/{external_id}/tracks?limit={_DEEZER_TRACKS_LIMIT}",
        external_id,
    )

    rows = []
    for t in tracks_data.get("data", []):
        if not isinstance(t, dict):
            continue
        album = t.get("album")
        album_id = (
            str(album["id"])
            if isinstance(album, dict) and album.get("id") is not None
            else None
        )
        rows.append(
            {
                "isrc": _normalize_isrc(t.get("isrc")),
                "added_at": _parse_deezer_date(t.get("time_add")),
                "album_id": album_id,
            }
        )

    # Release dates: the N most recently added tracks that have an album.
    dated = sorted(
        (r for r in rows if r["added_at"] is not None and r["album_id"]),
        key=lambda r: r["added_at"],
        reverse=True,
    )[: max(RELEASE_SAMPLE, 0)]
    sampled = {id(r) for r in dated}

    tracks = [
        SampleTrack(
            isrc=r["isrc"],
            added_at=r["added_at"],
            release_date=(
                _deezer_album_release_date(r["album_id"], album_cache)
                if id(r) in sampled
                else None
            ),
        )
        for r in rows
    ]

    creator = meta.get("creator")
    owner = (
        creator["name"] if isinstance(creator, dict) and creator.get("name") else None
    )
    return PlaylistSample(
        source="deezer",
        external_id=str(external_id),
        title=meta.get("title") or "",
        owner=owner,
        track_count=meta.get("nb_tracks"),
        fans=meta.get("fans"),
        tracks=tracks,
    )


# ──────────────────────────────────────────────────────────────
# Tidal
# ──────────────────────────────────────────────────────────────


def enumerate_tidal_candidates(session) -> list[str]:
    """Ids (UUID) of the playlists listed on the Tidal editorial pages.

    ``session`` comes from ``source_clients._get_tidal_session()``. Only
    ``tidalapi.Playlist`` items are kept (mixes, albums, links… are ignored).
    """
    from tidalapi import Playlist

    ids: list[str] = []
    for path in TIDAL_PAGES:
        page = session.page.get(path)
        for category in getattr(page, "categories", None) or []:
            for item in getattr(category, "items", None) or []:
                if isinstance(item, Playlist) and getattr(item, "id", None):
                    ids.append(str(item.id))
    result = _dedup(ids)
    logger.info("playlist discovery: %d Tidal candidate playlist(s)", len(result))
    return result


def evaluate_tidal_playlist(session, external_id: str) -> PlaylistSample:
    """Build the :class:`PlaylistSample` of a Tidal playlist.

    A playlist confirmed gone (404 / ``ObjectNotFound``) raises
    ``PlaylistGoneError("tidal", id)``; any other error propagates unchanged.
    """
    playlist = _tidal_playlist(session, external_id)
    tracks = []
    for t in playlist.tracks(limit=_TIDAL_TRACKS_LIMIT):
        release = getattr(t, "tidal_release_date", None)
        if release is None:
            album = getattr(t, "album", None)
            release = getattr(album, "release_date", None) if album else None
        tracks.append(
            SampleTrack(
                isrc=_normalize_isrc(getattr(t, "isrc", None)),
                added_at=_to_utc(getattr(t, "user_date_added", None)),
                release_date=_to_date(release),
            )
        )
    creator = getattr(playlist, "creator", None)
    return PlaylistSample(
        source="tidal",
        external_id=str(external_id),
        title=getattr(playlist, "name", None) or "",
        owner=getattr(creator, "name", None) if creator else None,
        track_count=getattr(playlist, "num_tracks", None),
        fans=None,
        tracks=tracks,
    )
