"""Beatport enrichment for catalog entries.

Fills: bpm, key, bpm_source, key_source, beatport_id, label, genre, release_date, artwork.

Used by:
  - enrich_catalog_beatport Celery task (weekly backfill)
"""

import logging
from datetime import date, datetime, timezone

logger = logging.getLogger(__name__)


def enrich_from_beatport(
    entry, bp_track: dict, s3=None, session=None, taxonomy=None
) -> bool:
    """Apply Beatport data to a CatalogEntry. Returns True if anything changed.

    X1/L2: when ``session`` is provided (sync worker context), a ``beatport_id``
    already carried by another catalog row triggers a merge of this (loser) row
    into the pre-existing one, raising ``CatalogEntryMerged`` for the caller.
    ``session`` stays optional so the async single-enrich path (no sync merge)
    keeps calling without it.

    C16: the canonical genre (``genre_id``/``sub_genre_id``/``genre_family``,
    source ``beatport``) is written through ``workers.genre_authority`` when a
    taxonomy map is available — ``taxonomy`` as given (the async path loads it
    beforehand), else loaded from ``session``. No taxonomy (no session, empty
    table) or a genre id unknown to it → no canonical genre, no error. A forced
    admin genre is never overwritten (authority rule).
    """
    from services.image_service import BUCKET_CATALOG, ImageService

    changed = False

    # Beatport ID — always set
    bp_id = str(bp_track.get("id", ""))
    if bp_id and entry.beatport_id != bp_id:
        if session is not None:
            from workers.catalog_dedup import fold_if_platform_id_taken

            fold_if_platform_id_taken(session, entry, "beatport_id", bp_id)
        entry.beatport_id = bp_id
        changed = True

    # BPM — Beatport is authoritative for electronic music
    bp_bpm = bp_track.get("bpm")
    if bp_bpm and entry.bpm_source != "beatport":
        entry.bpm = float(bp_bpm)
        entry.bpm_source = "beatport"
        changed = True

    # Key — already Camelot string from _normalize_api_track (e.g. "8A")
    camelot = bp_track.get("key")
    if camelot and isinstance(camelot, str) and entry.key_source != "beatport":
        entry.key = camelot
        entry.key_source = "beatport"
        changed = True

    # Label — fill only if missing (lives under release.label)
    release = bp_track.get("release") or {}
    label_obj = bp_track.get("label") or release.get("label")
    if label_obj and not entry.label:
        label_name = (
            label_obj.get("name") if isinstance(label_obj, dict) else str(label_obj)
        )
        if label_name:
            entry.label = label_name[:255]
            changed = True

    # Genre — fill only if missing
    genre_obj = bp_track.get("genre")
    if genre_obj and not entry.genres:
        genre_name = (
            genre_obj.get("name") if isinstance(genre_obj, dict) else str(genre_obj)
        )
        if genre_name:
            entry.genres = [genre_name[:100]]
            changed = True

    # C16 — canonical genre from the Beatport taxonomy (authority rule applies).
    # ``catalog.genres`` above stays the raw signal read by similarity/trends.
    if taxonomy is None and session is not None:
        from workers.genre_taxonomy import load_taxonomy_map

        taxonomy = load_taxonomy_map(session)
    if taxonomy:
        from workers.genre_authority import apply_genre
        from workers.genre_taxonomy import beatport_genre_values

        values = beatport_genre_values(bp_track, taxonomy)
        if values is not None and apply_genre(
            entry, source="beatport", now=datetime.now(timezone.utc), **values
        ):
            changed = True

    # Release date — fill only if missing
    publish_date = bp_track.get("publish_date")
    if publish_date and not entry.release_date:
        try:
            entry.release_date = date.fromisoformat(str(publish_date)[:10])
            changed = True
        except (ValueError, TypeError):
            pass

    # Artwork — only if missing
    if not entry.has_artwork:
        image = release.get("image") or {}
        image_uri = image.get("dynamic_uri")
        if image_uri:
            cover_url = image_uri.replace("{w}", "500").replace("{h}", "500")
            if ImageService.upload_from_url(cover_url, BUCKET_CATALOG, f"{entry.id}.jpg"):
                entry.has_artwork = True
                changed = True

    # Promote private → shared when Beatport confirms the track exists
    if changed and getattr(entry, "scope", None) == "private" and entry.beatport_id:
        entry.scope = "shared"
        entry.owner_id = None

    return changed
