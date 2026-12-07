"""Auto-discovered playlist curation (C15.0, L5 — admin back).

The weekly ``discover_playlists`` task follows some editorial playlists on its
own (``watched_entities.origin='auto'``), proposes the others
(``playlist_candidates.state='candidate'``) and retires the stale 'auto' ones
(``watched=false`` — never deleted). This service backs the admin curation of
that output: list the candidates / auto-followed / set-aside playlists, accept
or dismiss a candidate, retire or reinstate a playlist.

Raises LookupError (404) / ValueError (400) and NEVER commits — the thin admin
router audits and commits (mirrors ``channel_service``). DB awaits are
SEQUENTIAL on the one AsyncSession (never ``asyncio.gather``).
"""

import logging
from datetime import datetime, timezone

from models import PlaylistCandidate, WatchedEntity
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CANDIDATE_STATES = ("candidate", "dismissed", "accepted")


def _candidate_item(row: PlaylistCandidate) -> dict:
    return {
        "id": row.id,
        "source": row.source,
        "external_id": row.external_id,
        "title": row.title,
        "owner": row.owner,
        "track_count": row.track_count,
        "fans": row.fans,
        "state": row.state,
        "score": row.score,
        "signals": row.signals,
        "first_seen_at": row.first_seen_at,
        "last_evaluated_at": row.last_evaluated_at,
        "decided_at": row.decided_at,
    }


def _playlist_item(row: WatchedEntity) -> dict:
    return {
        "id": row.id,
        "source": row.source,
        "external_id": row.external_id,
        "title": row.title,
        "owner": row.owner,
        "track_count": row.track_count,
        "origin": row.origin,
        "watched": row.watched,
        "signals": row.signals,
        "last_crawled_at": row.last_crawled_at,
    }


async def _get_candidate(db: AsyncSession, candidate_id: int) -> PlaylistCandidate:
    row = (
        await db.execute(
            select(PlaylistCandidate).where(PlaylistCandidate.id == candidate_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LookupError(f"Playlist candidate {candidate_id} not found")
    return row


async def _get_playlist(db: AsyncSession, watched_id: int) -> WatchedEntity:
    row = (
        await db.execute(select(WatchedEntity).where(WatchedEntity.id == watched_id))
    ).scalar_one_or_none()
    if row is None:
        raise LookupError(f"Playlist {watched_id} not found")
    return row


# ---------- Reads (no commit) ----------


async def get_candidate(db: AsyncSession, candidate_id: int) -> dict:
    """One candidate as an item dict. Raises LookupError on an unknown id."""
    return _candidate_item(await _get_candidate(db, candidate_id))


async def list_candidates(
    db: AsyncSession, *, state: str = "candidate", limit: int = 50, offset: int = 0
) -> dict:
    """Candidates in ``state``, best score first (NULL scores last), then id.

    Read-only, no commit. Raises ValueError on an unknown state. Returns
    ``{total, items}``."""
    if state not in CANDIDATE_STATES:
        raise ValueError(f"Unknown candidate state: {state}")

    where = PlaylistCandidate.state == state
    total = (
        await db.execute(select(func.count()).select_from(PlaylistCandidate).where(where))
    ).scalar_one()
    rows = (
        await db.execute(
            select(PlaylistCandidate)
            .where(where)
            .order_by(
                PlaylistCandidate.score.desc().nulls_last(), PlaylistCandidate.id
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return {"total": total, "items": [_candidate_item(r) for r in rows]}


async def list_auto(db: AsyncSession, *, limit: int = 50, offset: int = 0) -> dict:
    """Playlists followed by the discovery itself (``origin='auto'``) and still
    watched, by id. Read-only, no commit. Returns ``{total, items}``."""
    where = (WatchedEntity.origin == "auto") & (WatchedEntity.watched.is_(True))
    total = (
        await db.execute(select(func.count()).select_from(WatchedEntity).where(where))
    ).scalar_one()
    rows = (
        await db.execute(
            select(WatchedEntity)
            .where(where)
            .order_by(WatchedEntity.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return {"total": total, "items": [_playlist_item(r) for r in rows]}


async def list_manual(
    db: AsyncSession, *, limit: int = 50, offset: int = 0
) -> dict:
    """Playlists followed by hand (``origin='manual'``) and still watched, most
    recently created first (``created_at`` DESC NULLS LAST, ``id`` DESC
    tie-break). Same shape as :func:`list_auto`. Read-only, no commit. Returns
    ``{total, items}``."""
    where = (WatchedEntity.origin == "manual") & (WatchedEntity.watched.is_(True))
    total = (
        await db.execute(select(func.count()).select_from(WatchedEntity).where(where))
    ).scalar_one()
    rows = (
        await db.execute(
            select(WatchedEntity)
            .where(where)
            .order_by(
                WatchedEntity.created_at.desc().nulls_last(),
                WatchedEntity.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return {"total": total, "items": [_playlist_item(r) for r in rows]}


def _retired_at(row: WatchedEntity) -> str:
    signals = row.signals if isinstance(row.signals, dict) else {}
    value = signals.get("retired_at")
    return value if isinstance(value, str) else ""


async def list_dismissed(db: AsyncSession) -> dict:
    """The « Écartés » view, as two lists: the dismissed candidates (latest
    decision first) and the retired playlists (``watched=false``, any origin —
    latest ``signals.retired_at`` first, the ISO string sorts chronologically).
    Read-only, no commit. Returns ``{candidates, retired}``."""
    candidates = (
        await db.execute(
            select(PlaylistCandidate)
            .where(PlaylistCandidate.state == "dismissed")
            .order_by(
                PlaylistCandidate.decided_at.desc().nulls_last(),
                PlaylistCandidate.id,
            )
        )
    ).scalars().all()
    retired = (
        await db.execute(
            select(WatchedEntity)
            .where(WatchedEntity.watched.is_(False))
            .order_by(WatchedEntity.id)
        )
    ).scalars().all()
    # JSON ordering is dialect-specific → sort in Python (stable on id).
    retired = sorted(retired, key=_retired_at, reverse=True)
    return {
        "candidates": [_candidate_item(r) for r in candidates],
        "retired": [_playlist_item(r) for r in retired],
    }


# ---------- Mutations (flush, no commit) ----------


async def accept_candidate(db: AsyncSession, candidate_id: int) -> int:
    """Follow a candidate: create its ``WatchedEntity`` (``origin='manual'``,
    ``watched=True``, title/owner/track_count from the candidate), or reactivate
    the existing row for the same ``external_id`` (``watched_entities.external_id``
    is globally unique — same lookup as ``watchlist_service.add_watched``) without
    overwriting its known metadata. The candidate becomes ``accepted``.

    Raises LookupError on an unknown candidate, ValueError if it is already
    accepted. Flushes, does NOT commit and does NOT trigger the crawl (the router
    does both). Returns the playlist id."""
    candidate = await _get_candidate(db, candidate_id)
    if candidate.state == "accepted":
        raise ValueError(f"Playlist candidate {candidate_id} already accepted")

    now = datetime.now(timezone.utc)
    entity = (
        await db.execute(
            select(WatchedEntity).where(
                WatchedEntity.external_id == candidate.external_id
            )
        )
    ).scalar_one_or_none()
    if entity is None:
        entity = WatchedEntity(
            external_id=candidate.external_id,
            source=candidate.source,
            title=candidate.title,
            owner=candidate.owner,
            track_count=candidate.track_count,
            has_artwork=False,
            created_at=now,
        )
        db.add(entity)
    else:
        if entity.title is None:
            entity.title = candidate.title
        if entity.owner is None:
            entity.owner = candidate.owner
        if entity.track_count is None:
            entity.track_count = candidate.track_count

    # A human decision protects the playlist from the auto-retirement.
    entity.origin = "manual"
    entity.watched = True

    candidate.state = "accepted"
    candidate.decided_at = now
    await db.flush()
    return entity.id


async def dismiss_candidate(db: AsyncSession, candidate_id: int) -> dict:
    """Set a candidate aside (``dismissed``). Raises LookupError on an unknown
    id. Flushes, does NOT commit. Returns the item dict."""
    candidate = await _get_candidate(db, candidate_id)
    candidate.state = "dismissed"
    candidate.decided_at = datetime.now(timezone.utc)
    await db.flush()
    return _candidate_item(candidate)


async def reinstate_candidate(db: AsyncSession, candidate_id: int) -> dict:
    """Undo a dismissal: ``dismissed`` → ``candidate``. Raises LookupError on an
    unknown id, ValueError from any other state. Flushes, does NOT commit.
    Returns the item dict."""
    candidate = await _get_candidate(db, candidate_id)
    if candidate.state != "dismissed":
        raise ValueError(
            f"Playlist candidate {candidate_id} is '{candidate.state}', not dismissed"
        )
    candidate.state = "candidate"
    candidate.decided_at = None
    await db.flush()
    return _candidate_item(candidate)


async def retire_playlist(db: AsyncSession, watched_id: int) -> dict:
    """Stop crawling a playlist (``watched=false``, kept — its radar history
    still feeds the trends). Stamps ``signals.retired_at`` + ``retired_by='admin'``
    (an already-retired playlist keeps its original stamp — idempotent). Raises
    LookupError on an unknown id. Flushes, does NOT commit. Returns the item."""
    entity = await _get_playlist(db, watched_id)
    if entity.watched:
        signals = dict(entity.signals) if isinstance(entity.signals, dict) else {}
        signals["retired_at"] = datetime.now(timezone.utc).isoformat()
        signals["retired_by"] = "admin"
        # New dict → the plain JSON column sees the change (no in-place mutation).
        entity.signals = signals
        entity.watched = False
    await db.flush()
    return _playlist_item(entity)


async def reinstate_playlist(db: AsyncSession, watched_id: int) -> dict:
    """Watch a retired playlist again (``watched=true``, ``signals.low_streak=0``
    so the auto-retirement starts over; origin unchanged). Raises LookupError on
    an unknown id. Flushes, does NOT commit. Returns the item dict."""
    entity = await _get_playlist(db, watched_id)
    signals = dict(entity.signals) if isinstance(entity.signals, dict) else {}
    signals["low_streak"] = 0
    entity.signals = signals
    entity.watched = True
    await db.flush()
    return _playlist_item(entity)
