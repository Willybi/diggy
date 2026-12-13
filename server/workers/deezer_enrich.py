"""
Deezer enrichment utilities for catalog entries.

Searches Deezer API by artist+title and fills:
  deezer_id, isrc, duration_ms, has_preview, has_artwork (+ cover upload).

Used by:
  - resolve_set_tracks (inline enrichment on new entries)
  - enrich_catalog Celery task (daily backfill)
  - enrich_catalog_deezer.py one-shot script
"""

import re as _re
import unicodedata

import httpx
import requests
from services.image_service import BUCKET_ALBUM, BUCKET_CATALOG, ImageService
from workers.catalog_merge import normalize_track_title

DEEZER_API = "https://api.deezer.com"
RATE_LIMIT = 0.12  # seconds between requests


# Non-significant suffixes — safe to strip, they don't change the track identity
_SAFE_STRIP = _re.compile(
    r"\s*[\(\[]"
    r"\s*(?:"
    r"(?:Extended|Original|Radio|Club|Dub|Instrumental|Short|Long)(?:\s+(?:Mix|Edit|Version))?"
    r"|Album Version"
    r"|Main Mix"
    r"|Remastered(?:\s+\d{4})?"
    r"|feat\.?\s+[^)\]]*"
    r"|ft\.?\s+[^)\]]*"
    r")"
    r"\s*[\)\]]",
    _re.IGNORECASE,
)

# Significant suffixes — these identify a unique remix/edit, must NOT be stripped blindly
# e.g. "(Adam Port Edit)", "(Ferry Corsten Radio Edit)", "(CLIPZ ROLLER MIX)"
# Detection: contains a proper name (capitalized word that isn't a generic term)
_GENERIC_TERMS = {
    "mix",
    "edit",
    "remix",
    "version",
    "dub",
    "rework",
    "bootleg",
    "radio",
    "extended",
    "original",
    "club",
    "instrumental",
    "vocal",
    "short",
    "long",
    "main",
    "album",
    "remastered",
    "remaster",
}


def _is_remix_paren(content: str) -> bool:
    """True if parenthesized content names a specific remixer (significant)."""
    words = _re.findall(r"[A-Za-z]+", content.lower())
    # If it contains any word that isn't a generic mixing term, it's a named remix
    return any(w not in _GENERIC_TERMS for w in words)


def _strip_safe_suffixes(title: str) -> str | None:
    """Remove non-significant suffixes (feat, Extended Mix, Remastered, etc.)."""
    cleaned = _SAFE_STRIP.sub("", title).strip()
    # Also strip nested parens left over, e.g. outer parens wrapping a remastered tag
    cleaned = _re.sub(r"\(\s*\)", "", cleaned).strip()
    return cleaned if cleaned and cleaned != title else None


def _strip_non_remix_parens(title: str) -> str | None:
    """Remove parenthesized content ONLY if it's not a named remix/edit."""

    def _replace(m):
        content = m.group(1)
        if _is_remix_paren(content):
            return m.group(0)  # keep it
        return ""  # strip it

    cleaned = _re.sub(r"\(([^)]*)\)", _replace, title).strip()
    cleaned = _re.sub(r"\[([^\]]*)\]", _replace, cleaned).strip()
    return cleaned if cleaned and cleaned != title else None


def _first_artist(artist: str) -> str | None:
    """Extract first artist from multi-artist string."""
    for sep in [", ", " & ", " feat. ", " feat ", " ft. ", " ft ", " x ", " X "]:
        if sep in artist:
            first = artist.split(sep)[0].strip()
            if first != artist:
                return first
    return None


# ── Hit validation (X3.a) ───────────────────────────────────────────────────
#
# Deezer /search returns hits[0] unchecked, so a REMIX inherits the ORIGINAL's
# deezer_id (measured in prod: 77% of shared-deezer_id groups are DISTINCT
# recordings). Before the cascade returns a candidate it must be confirmed to
# name the SAME recording as the requested track — mirror of
# ``catalog_merge.same_track``: an ISRC present on BOTH sides is the recording
# identity; otherwise a remix-aware title match (kept versions differ) plus a
# tolerant artist match. Tolerant to formatting (feat / "(Original Mix)" /
# accents / "(X Remix)" vs "- X Remix"), strict on a named remix vs its original
# (project invariant #4: err toward separation).

_ARTIST_SPLIT = _re.compile(
    r"\s*(?:,\s*|\s+&\s+|\s+feat\.?\s+|\s+ft\.?\s+|\s+x\s+|\s+vs\.?\s+)", _re.IGNORECASE
)
_TITLE_BRACKETS = _re.compile(r"[()\[\]]")
_TITLE_DASH = _re.compile(r"\s+-\s+")


def _fold(s: str) -> str:
    """Lowercase + strip diacritics for accent-insensitive comparison."""
    return unicodedata.normalize("NFD", s.lower()).encode("ascii", "ignore").decode()


def _hit_artist_names(hit: dict) -> list[str]:
    """Every artist name carried by a Deezer hit (contributors, else single artist)."""
    contributors = hit.get("contributors") or []
    if contributors:
        return [c["name"] for c in contributors if c.get("name")]
    name = (hit.get("artist") or {}).get("name")
    return [name] if name else []


def _artist_matches(artist: str | None, hit: dict) -> bool:
    """True if a hit artist overlaps the requested artist (fold + containment).

    No requested artist → nothing to refute (True). A hit carrying no artist name
    cannot be confirmed → False. Mirrors ``beatport.client._artist_matches``.
    """
    if not artist:
        return True
    hit_names = [_fold(n) for n in _hit_artist_names(hit)]
    if not hit_names:
        return False
    for want in (_fold(n.strip()) for n in _ARTIST_SPLIT.split(artist) if n.strip()):
        for got in hit_names:
            if want and got and (want in got or got in want):
                return True
    return False


def _title_key(title: str) -> str:
    """Remix-aware comparison key: ``normalize_track_title`` (drops feat /
    "(Original Mix)", KEEPS named remixes) then fold accents and unify
    bracket/dash notation so "(X Remix)" and "- X Remix" compare equal."""
    t = _fold(normalize_track_title(title))
    t = _TITLE_BRACKETS.sub(" ", t)
    t = _TITLE_DASH.sub(" ", t)
    return _re.sub(r"\s+", " ", t).strip()


def _deezer_hit_matches(
    hit: dict, artist: str | None, title: str | None, isrc: str | None = None
) -> bool:
    """True only if ``hit`` confidently names the requested recording.

    - ISRC present on BOTH sides → recording identity: accept iff equal (a
      different ISRC is a different recording even under one deezer_id).
    - Otherwise → remix-aware title match AND tolerant artist match.

    Rejects the X3 bug (a remix returned for the original title) while staying
    tolerant to formatting. Missing/blank data on either side → reject.
    """
    if not hit:
        return False

    hit_isrc = hit.get("isrc")
    if isrc and hit_isrc:
        return isrc == hit_isrc

    if not _artist_matches(artist, hit):
        return False

    hit_title = hit.get("title")
    if not title or not hit_title:
        return False
    hk = _title_key(hit_title)
    return bool(hk) and hk == _title_key(title)


def search_deezer(
    artist: str | None,
    title: str | None,
    client: httpx.Client | None = None,
    isrc: str | None = None,
) -> dict | None:
    """Search Deezer for a track. Returns the best VALIDATED match or None.

    Each cascade candidate is checked against the ORIGINAL artist/title (and
    ``isrc`` when known) via ``_deezer_hit_matches`` before being returned; a
    non-matching candidate is treated as "no hit" for that step and the cascade
    continues. Returns None when nothing validates (the caller marks a search
    attempt, keeping the entry eligible for the E1 re-scan).
    """
    if not title:
        return None

    def _get(params):
        if client:
            resp = client.get(f"{DEEZER_API}/search", params=params, timeout=10)
        else:
            resp = requests.get(f"{DEEZER_API}/search", params=params, timeout=10)
        if resp.status_code != 200:
            return {}
        return resp.json()

    def _clean(s):
        """Strip parentheses/brackets that trigger Deezer 403."""
        return s.replace("(", "").replace(")", "").replace("[", "").replace("]", "")

    def _search(t, a=artist):
        clean_t = _clean(t)
        clean_a = _clean(a) if a else a
        # Try structured search first
        if clean_a:
            data = _get({"q": f'artist:"{clean_a}" track:"{clean_t}"', "limit": 1})
            hits = data.get("data", [])
            if hits:
                return hits[0]
        # Fallback: free text search
        q = f"{clean_a} {clean_t}" if clean_a else clean_t
        data = _get({"q": q, "limit": 1})
        hits = data.get("data", [])
        return hits[0] if hits else None

    # 1. Try with original title
    hit = _search(title)
    if hit and _deezer_hit_matches(hit, artist, title, isrc):
        return hit

    # 2. Strip safe suffixes only (feat, Remastered, Extended Mix, etc.)
    #    Keeps named remixes like "(Adam Port Edit)"
    safe = _strip_safe_suffixes(title)
    if safe:
        hit = _search(safe)
        if hit and _deezer_hit_matches(hit, artist, title, isrc):
            return hit

    # 3. Strip non-remix parens (keeps remix/edit credits, strips everything else)
    stripped = _strip_non_remix_parens(title)
    if stripped and stripped != safe:
        hit = _search(stripped)
        if hit and _deezer_hit_matches(hit, artist, title, isrc):
            return hit

    # 4. First artist only + cleaned title (for multi-artist tracks)
    if artist:
        first = _first_artist(artist)
        if first:
            t = stripped or safe or title
            hit = _search(t, a=first)
            if hit and _deezer_hit_matches(hit, artist, title, isrc):
                return hit

    return None


_DEEZER_ROLE_MAP = {"Main": "primary", "Featured": "featured"}


def _resolve_or_create_artist(session, name: str, deezer_id: str | None):
    """Find an Artist by deezer_id, name, or alias. Creates one if not found."""
    from models import Artist, ArtistAlias
    from sqlalchemy import select as sa_select
    from utils import normalize
    from workers.artist_names import is_placeholder_artist, strip_artist_noise

    # Clean unambiguous noise before any lookup/creation so a bidon suffix
    # ("Ioannis Siopis (GEMA)") never spawns a junk artist and the stored
    # Artist.name is the cleaned form. Deezer contributor names are already
    # clean → no-op; the win is on flat/local resolution (deezer_id=None).
    name = strip_artist_noise(name)

    # A non-artist placeholder ("Various Artists", "Unknown Artist", "V/A") must
    # never become a graph node — it would be a false co-occurrence hub. Return
    # None; callers skip the catalog_artists link (the track keeps its flat
    # catalog.artist string for display).
    if is_placeholder_artist(name):
        return None

    # 1. Lookup by deezer_id first (most reliable)
    if deezer_id:
        artist = session.execute(
            sa_select(Artist).where(Artist.deezer_id == deezer_id)
        ).scalar_one_or_none()
        if artist:
            return artist

    # 2. Lookup by normalized name
    norm = normalize(name)
    artist = session.execute(
        sa_select(Artist).where(Artist.normalized_name == norm)
    ).scalar_one_or_none()

    # 3. Lookup by alias
    if not artist:
        alias = session.execute(
            sa_select(ArtistAlias).where(ArtistAlias.normalized_alias == norm)
        ).scalar_one_or_none()
        if alias:
            artist = session.get(Artist, alias.artist_id)

    if not artist:
        from datetime import datetime, timezone

        artist = Artist(
            name=name,
            normalized_name=norm,
            created_at=datetime.now(timezone.utc),
        )
        if deezer_id:
            artist.deezer_id = deezer_id
        session.add(artist)
        session.flush()

    return artist


def _link_one_artist(session, catalog_id: int, artist_id: int, role: str, position: int):
    """Insert a CatalogArtist link if it doesn't already exist."""
    from models import CatalogArtist
    from sqlalchemy import select as sa_select

    existing = session.execute(
        sa_select(CatalogArtist).where(
            CatalogArtist.catalog_id == catalog_id,
            CatalogArtist.artist_id == artist_id,
        )
    ).scalar_one_or_none()

    if not existing:
        session.add(
            CatalogArtist(
                catalog_id=catalog_id,
                artist_id=artist_id,
                role=role,
                position=position,
            )
        )


def link_catalog_artist_from_hit(session, catalog_id: int, hit: dict):
    """Link Deezer artists from a track hit to a catalog entry via catalog_artists.

    Uses synchronous session (for Celery tasks).
    When the hit contains a ``contributors`` list (from /track/{id}), links all
    artists with proper roles and positions. Otherwise falls back to the single
    ``hit["artist"]`` object (from /search).
    """
    contributors = hit.get("contributors") or []
    if contributors:
        seen_ids = set()
        for position, contrib in enumerate(contributors):
            artist_name = contrib.get("name")
            dz_id = str(contrib["id"]) if contrib.get("id") else None
            if not artist_name or dz_id in seen_ids:
                continue
            if dz_id:
                seen_ids.add(dz_id)
            artist = _resolve_or_create_artist(session, artist_name, dz_id)
            if artist is None:  # placeholder ("Various Artists"…) → not a graph node
                continue
            role = _DEEZER_ROLE_MAP.get(contrib.get("role", ""), "primary")
            _link_one_artist(session, catalog_id, artist.id, role, position)
        return

    # Fallback: single artist from search results
    dz_artist = hit.get("artist") or {}
    artist_name = dz_artist.get("name")
    dz_artist_id = str(dz_artist.get("id", "")) if dz_artist.get("id") else None
    if not artist_name:
        return
    artist = _resolve_or_create_artist(session, artist_name, dz_artist_id)
    if artist is None:  # placeholder ("Various Artists"…) → not a graph node
        return
    _link_one_artist(session, catalog_id, artist.id, "primary", 0)


# Deezer record_type → AlbumType. Deezer uses these lowercase tokens; a
# compilation is sometimes returned as "compile" and sometimes "compilation".
_DEEZER_RECORD_TYPE_MAP = {
    "album": "album",
    "single": "single",
    "ep": "ep",
    "compile": "compile",
    "compilation": "compile",
}


def _map_album_type(record_type):
    """Map a Deezer record_type string to an AlbumType, or None if unknown."""
    if not record_type:
        return None
    from models import AlbumType

    mapped = _DEEZER_RECORD_TYPE_MAP.get(str(record_type).strip().lower())
    return AlbumType(mapped) if mapped else None


def _parse_album_date(value):
    """Parse a Deezer 'YYYY-MM-DD' release_date into a date, or None."""
    from datetime import date

    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _resolve_or_create_album(session, album_obj, artist_id=None):
    """Find an Album by deezer_album_id, or create one. Calqué sur
    _resolve_or_create_artist (sync session, get-or-create, flush).

    Idempotent: a second pass with the same album never inserts a duplicate.
    Returns the Album, or None when the album object is empty or carries no
    Deezer id — an album is NEVER created without a reliable deezer_album_id
    (invariant #4).
    """
    if not album_obj:
        return None
    raw_id = album_obj.get("id")
    if not raw_id:
        return None

    from models import Album
    from sqlalchemy import select as sa_select
    from utils import normalize

    dz_id = str(raw_id)
    album = session.execute(
        sa_select(Album).where(Album.deezer_album_id == dz_id)
    ).scalar_one_or_none()
    if album is not None:
        return album

    from datetime import datetime, timezone

    title = (album_obj.get("title") or "").strip()
    album = Album(
        title=title,
        normalized_title=normalize(title) if title else None,
        deezer_album_id=dz_id,
        artist_id=artist_id,
        created_at=datetime.now(timezone.utc),
    )
    session.add(album)
    session.flush()
    return album


def link_catalog_album_from_hit(session, catalog_id: int, hit: dict, artist_id=None):
    """Upsert the Deezer album of a track hit and link it to the catalog entry.

    Reads ``hit["album"]`` (present on both /search and /track/{id} hits),
    get-or-creates the Album by deezer_album_id, inserts a CatalogAlbum link if
    absent (guard against a duplicate link), and uploads the album cover to
    MinIO once — same has_artwork guard and upload style as the catalog cover
    block in enrich_entry. Idempotent and non-fatal; the caller keeps it in a
    best-effort try/except so a linking hiccup never aborts enrichment. Sync
    session (Celery workers).
    """
    album_obj = hit.get("album") or {}
    album = _resolve_or_create_album(session, album_obj, artist_id=artist_id)
    if album is None:
        return

    from models import CatalogAlbum
    from sqlalchemy import select as sa_select

    existing = session.execute(
        sa_select(CatalogAlbum).where(
            CatalogAlbum.catalog_id == catalog_id,
            CatalogAlbum.album_id == album.id,
        )
    ).scalar_one_or_none()
    if not existing:
        session.add(CatalogAlbum(catalog_id=catalog_id, album_id=album.id))

    # Upload the album cover once — mirrors the enrich_entry catalog-cover block.
    if not album.has_artwork:
        cover_url = album_obj.get("cover_medium") or album_obj.get("cover_big")
        if cover_url and ImageService.upload_from_url(
            cover_url, BUCKET_ALBUM, f"{album.id}.jpg"
        ):
            album.has_artwork = True


def apply_album_release_metadata(session, album_obj, artist_id=None):
    """Top up an Album with release-level fields (record_type, release_date,
    label) known only to the release-crawl path (/artist/{id}/albums), where the
    full album object is in hand — /search and /track hits carry none of them.

    Conservative: never overwrites a present value with None (invariant #4).
    Idempotent. Returns the Album, or None when the album has no Deezer id.
    """
    album = _resolve_or_create_album(session, album_obj, artist_id=artist_id)
    if album is None:
        return None

    record_type = _map_album_type(album_obj.get("record_type"))
    if record_type is not None and album.record_type is None:
        album.record_type = record_type

    release_date = _parse_album_date(album_obj.get("release_date"))
    if release_date is not None and album.release_date is None:
        album.release_date = release_date

    label = (album_obj.get("label") or "").strip()
    if label and not album.label:
        album.label = label

    if artist_id and album.artist_id is None:
        album.artist_id = artist_id

    return album


def album_genres_from_payload(data):
    """Extract the Deezer album genres from a ``/album/{id}`` payload (C16 L4).

    Returns ``None`` when the payload carries no usable ``genres`` key (not a dict,
    key absent, or not shaped ``{"data": [...]}``) — the caller then leaves the
    album untouched; ``[]`` when ``genres.data`` is present but empty (Deezer has no
    genre for this album — a meaningful answer, distinct from "never read"); else
    the genre names in Deezer order, stripped, without blanks or duplicates.
    Only the full ``/album/{id}`` payload carries ``genres`` — /search and /track
    hits do not, so this returns None on them.
    """
    if not isinstance(data, dict):
        return None
    genres = data.get("genres")
    if not isinstance(genres, dict):
        return None
    items = genres.get("data")
    if not isinstance(items, list):
        return None
    names = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip() if isinstance(
            item.get("name"), str
        ) else ""
        if name and name not in names:
            names.append(name)
    return names


def apply_album_genres(album, data):
    """Set ``album.deezer_genres`` from a ``/album/{id}`` payload (C16 L4).

    No-op when the payload carries no usable genre value
    (:func:`album_genres_from_payload` → None) or when the value is unchanged.
    An empty list IS written (Deezer answered "no genre"). Returns True when the
    column changed. Writes nothing on ``catalog`` — the canonical-genre classifier
    consumes ``albums.deezer_genres`` later.
    """
    if album is None:
        return False
    genres = album_genres_from_payload(data)
    if genres is None:
        return False
    if album.deezer_genres is not None and list(album.deezer_genres) == genres:
        return False
    album.deezer_genres = genres
    return True


def enrich_entry(
    entry, hit: dict, s3=None, _known_isrcs: set | None = None, session=None,  # s3 ignored, kept for compat
    merge_on_collision: bool = True,
) -> bool:
    """Apply Deezer data to a CatalogEntry. Returns True if anything changed.

    Pass _known_isrcs (set of ISRCs already in DB) to avoid unique constraint violations.
    When session is provided, uses a conflict-safe SQL UPDATE for ISRC assignment.

    X1/L2: when ``session`` is given and ``merge_on_collision`` is True, a
    ``deezer_id`` already carried by another catalog row triggers a merge of this
    (loser) row into the pre-existing one, raising ``CatalogEntryMerged``. Set
    ``merge_on_collision=False`` for callers that keep using ``entry`` afterwards
    (e.g. the release crawler references ``entry.id`` to attach an activity).
    """
    changed = False

    deezer_id = str(hit["id"])
    if entry.deezer_id != deezer_id:
        if session is not None and merge_on_collision:
            from workers.catalog_dedup import fold_if_platform_id_taken

            fold_if_platform_id_taken(session, entry, "deezer_id", deezer_id)
        entry.deezer_id = deezer_id
        changed = True

    isrc = hit.get("isrc")
    if isrc and not entry.isrc:
        # Skip if ISRC already used by another entry (in-memory fast check)
        if _known_isrcs is None or isrc not in _known_isrcs:
            if session is not None:
                from sqlalchemy import text

                result = session.execute(
                    text(
                        "UPDATE catalog SET isrc = :isrc "
                        "WHERE id = :id AND isrc IS NULL "
                        "AND NOT EXISTS (SELECT 1 FROM catalog WHERE isrc = :isrc)"
                    ),
                    {"isrc": isrc, "id": entry.id},
                )
                if result.rowcount > 0:
                    entry.isrc = isrc
                    changed = True
            else:
                entry.isrc = isrc
                changed = True
            if _known_isrcs is not None:
                _known_isrcs.add(isrc)

    duration_s = hit.get("duration")
    if duration_s and not entry.duration_ms:
        entry.duration_ms = duration_s * 1000
        changed = True

    has_preview = bool((hit.get("preview") or "").strip())
    if entry.has_preview != has_preview:
        entry.has_preview = has_preview
        changed = True

    # Upload cover if missing — use cover from search hit directly (no extra API call)
    if not entry.has_artwork:
        cover_url = (hit.get("album") or {}).get("cover_medium") or (
            hit.get("album") or {}
        ).get("cover_big")
        if cover_url and ImageService.upload_from_url(
            cover_url, BUCKET_CATALOG, f"{entry.id}.jpg"
        ):
            entry.has_artwork = True
            changed = True

    # Promote private → shared when Deezer confirms the track exists
    if changed and getattr(entry, "scope", None) == "private" and entry.deezer_id:
        entry.scope = "shared"
        entry.owner_id = None

    return changed
