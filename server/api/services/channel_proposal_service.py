"""Channel link proposals admin service (C14.d, L7).

The nightly ``autolink_official_channels`` task queues in ``channel_link_proposals``
the YouTube channel ↔ artist/organizer links it is not sure about (decision
'review'), the replacements of a channel already linked (proposal_kind 'replace',
e.g. a VEVO channel while the artist's main channel exists) and, in shadow mode,
what it would have linked on its own (decision 'auto'). This service backs the
admin inbox: list the proposals, accept one (with or without watching) or reject it.

Raises LookupError (404) / ValueError (400) and NEVER commits — the thin admin
router audits and commits, then dispatches the historical backfill best-effort
(mirrors ``channel_service.add_channel``). DB awaits are SEQUENTIAL on the one
AsyncSession (never ``asyncio.gather``).
"""

import logging
from datetime import datetime, timezone

from models import Artist, ArtistCohort, Channel, ChannelLinkProposal
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from services.channel_service import _item as _channel_item

logger = logging.getLogger(__name__)

PROPOSAL_STATES = ("pending", "accepted", "rejected")
PROPOSAL_METHOD = "proposal"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _proposal_item(
    row: ChannelLinkProposal,
    *,
    artist_name: str | None = None,
    tier: int | None = None,
    current: Channel | None = None,
) -> dict:
    return {
        "id": row.id,
        "subject_kind": row.subject_kind,
        "subject_key": row.subject_key,
        "artist_id": row.artist_id,
        "artist_name": artist_name,
        "tier": tier,
        "org_name": row.org_name,
        "proposal_kind": row.proposal_kind,
        "platform": row.platform,
        "proposed_external_id": row.proposed_external_id,
        "proposed_name": row.proposed_name,
        "current_channel_id": row.current_channel_id,
        "current_channel": (
            {
                "id": current.id,
                "external_id": current.external_id,
                "name": current.name,
                "watched": current.watched,
            }
            if current is not None
            else None
        ),
        "decision": row.decision,
        "reason": row.reason,
        "sources": row.sources,
        "state": row.state,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "decided_at": row.decided_at,
    }


async def list_proposals(
    db: AsyncSession,
    *,
    state: str = "pending",
    decision: str | None = None,
    subject_kind: str | None = None,
    page: int = 1,
    limit: int = 50,
) -> dict:
    """Paginated proposals in ``state`` (optional ``decision`` / ``subject_kind``
    filters). Each item carries the artist name + its cohort tier (None outside the
    cohort / for an organizer) and, for a replace, the channel currently linked.

    Order: artists first (cohort tier asc, an artist outside the cohort after tier
    3), organizers last; then created_at desc, id desc. Returns ``{total, items}``.
    """
    conditions = [ChannelLinkProposal.state == state]
    if decision is not None:
        conditions.append(ChannelLinkProposal.decision == decision)
    if subject_kind is not None:
        conditions.append(ChannelLinkProposal.subject_kind == subject_kind)

    total = await db.scalar(
        select(func.count()).select_from(ChannelLinkProposal).where(*conditions)
    )

    current = aliased(Channel)
    is_org = case((ChannelLinkProposal.subject_kind == "organizer", 1), else_=0)
    rows = (
        await db.execute(
            select(ChannelLinkProposal, Artist.name, ArtistCohort.tier, current)
            .outerjoin(Artist, Artist.id == ChannelLinkProposal.artist_id)
            .outerjoin(
                ArtistCohort, ArtistCohort.artist_id == ChannelLinkProposal.artist_id
            )
            .outerjoin(current, current.id == ChannelLinkProposal.current_channel_id)
            .where(*conditions)
            .order_by(
                is_org.asc(),
                func.coalesce(ArtistCohort.tier, 99).asc(),
                ChannelLinkProposal.created_at.desc(),
                ChannelLinkProposal.id.desc(),
            )
            .limit(limit)
            .offset((page - 1) * limit)
        )
    ).all()

    return {
        "total": total or 0,
        "items": [
            _proposal_item(p, artist_name=name, tier=tier, current=cur)
            for p, name, tier, cur in rows
        ],
    }


async def _get_pending(db: AsyncSession, proposal_id: int) -> ChannelLinkProposal:
    row = (
        await db.execute(
            select(ChannelLinkProposal).where(ChannelLinkProposal.id == proposal_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LookupError(f"Proposal {proposal_id} not found")
    if row.state != "pending":
        raise ValueError(f"Proposal {proposal_id} already {row.state}")
    return row


async def _channel_by_external_id(
    db: AsyncSession, platform: str, external_id: str
) -> Channel | None:
    return (
        await db.execute(
            select(Channel).where(
                Channel.platform == platform, Channel.external_id == external_id
            )
        )
    ).scalar_one_or_none()


async def _default_watch(db: AsyncSession, artist_id: int) -> bool:
    """The nightly task's watch rule: watched only while the artist is tier 1 of
    the cohort (effective tier) and not excluded from it."""
    row = (
        await db.execute(
            select(ArtistCohort.tier, ArtistCohort.excluded).where(
                ArtistCohort.artist_id == artist_id
            )
        )
    ).first()
    return row is not None and row[0] == 1 and not row[1]


def _apply_artist_watch(
    row: Channel, proposal: ChannelLinkProposal, watched: bool | None, rule: bool
) -> None:
    """Set ``watched`` + the curation signals on an artist channel row.

    Explicit ``watched`` → applied and frozen (``watch_manual``). ``watched`` None →
    the tier rule, the row becomes task-managed (``auto_managed``) — EXCEPT a row an
    admin already froze (``watch_manual``), whose ``watched`` is kept as is. The
    existing signals are kept (e.g. ``backfill_dispatched_at``); the JSON column is
    not mutation-tracked → a NEW dict is assigned.
    """
    signals = dict(row.signals or {})
    signals["method"] = PROPOSAL_METHOD
    signals["reason"] = proposal.reason
    if watched is not None:
        row.watched = watched
        signals["watch_manual"] = True
        signals["auto_managed"] = False
    elif signals.get("watch_manual"):
        signals["auto_managed"] = False
    else:
        row.watched = rule
        signals["auto_managed"] = True
        signals["watch_manual"] = False
    row.signals = signals


def _check_reusable(row: Channel, artist_id: int | None) -> None:
    """An existing channel row can take the subject only if it is not excluded and
    not owned by ANOTHER artist (``artist_id`` None = organizer: any owner is
    another)."""
    if row.excluded:
        raise ValueError(f"Channel {row.external_id} is excluded")
    if row.artist_id is not None and row.artist_id != artist_id:
        raise ValueError(
            f"Channel {row.external_id} already linked to artist {row.artist_id}"
        )


async def _accept_artist_link(
    db: AsyncSession, proposal: ChannelLinkProposal, watched: bool | None
) -> Channel:
    rule = await _default_watch(db, proposal.artist_id)
    row = await _channel_by_external_id(
        db, proposal.platform, proposal.proposed_external_id
    )
    if row is None:
        row = Channel(
            platform=proposal.platform,
            external_id=proposal.proposed_external_id,
            name=proposal.proposed_name or proposal.proposed_external_id,
            channel_type="artist",
            artist_id=proposal.artist_id,
            watched=False,
            excluded=False,
        )
        db.add(row)
    else:
        _check_reusable(row, proposal.artist_id)
        row.artist_id = proposal.artist_id
        if row.channel_type is None:
            row.channel_type = "artist"
    _apply_artist_watch(row, proposal, watched, rule)
    return row


async def _accept_replace(
    db: AsyncSession, proposal: ChannelLinkProposal, watched: bool | None
) -> Channel:
    current = None
    if proposal.current_channel_id is not None:
        current = (
            await db.execute(
                select(Channel).where(Channel.id == proposal.current_channel_id)
            )
        ).scalar_one_or_none()
    if current is None:
        raise ValueError(f"Proposal {proposal.id} has no current channel to replace")

    rule = await _default_watch(db, proposal.artist_id)
    old_external_id = current.external_id
    existing = await _channel_by_external_id(
        db, proposal.platform, proposal.proposed_external_id
    )

    if existing is not None and existing.id != current.id:
        # The new channel is already a row: it takes the artist, the old row is
        # set aside (excluded, never deleted — its history stays).
        _check_reusable(existing, proposal.artist_id)
        existing.artist_id = proposal.artist_id
        if existing.channel_type is None:
            existing.channel_type = "artist"
        _apply_artist_watch(existing, proposal, watched, rule)
        existing.signals = {**existing.signals, "replaced_from": old_external_id}
        current.excluded = True
        current.watched = False
        return existing

    # Simple swap: the current row now points at the new channel. Its crawl
    # cursor and backfill marker belonged to the old channel → reset them.
    current.external_id = proposal.proposed_external_id
    current.name = proposal.proposed_name or proposal.proposed_external_id
    current.last_checked_at = None
    _apply_artist_watch(current, proposal, watched, rule)
    signals = {**current.signals, "replaced_from": old_external_id}
    signals.pop("backfill_dispatched_at", None)
    current.signals = signals
    return current


async def _accept_organizer(
    db: AsyncSession, proposal: ChannelLinkProposal, watched: bool | None
) -> Channel:
    target_watched = True if watched is None else watched
    row = await _channel_by_external_id(
        db, proposal.platform, proposal.proposed_external_id
    )
    if row is None:
        row = Channel(
            platform=proposal.platform,
            external_id=proposal.proposed_external_id,
            name=(
                proposal.proposed_name
                or proposal.org_name
                or proposal.proposed_external_id
            ),
            channel_type="organizer",
            artist_id=None,
            excluded=False,
        )
        db.add(row)
    else:
        _check_reusable(row, None)
        if row.channel_type is None:
            row.channel_type = "organizer"
    row.watched = target_watched
    # Never task-managed: the nightly tier sync would demote a channel without a
    # tier-1 artist.
    row.signals = {
        **(row.signals or {}),
        "method": PROPOSAL_METHOD,
        "reason": proposal.reason,
        "auto_managed": False,
        "watch_manual": watched is not None,
    }
    return row


async def accept(
    db: AsyncSession, proposal_id: int, *, watched: bool | None = None
) -> dict:
    """Accept a pending proposal: create or update the matching ``channels`` row.

    ``watched`` None = the default rule (artist → watched only when tier 1, the row
    stays managed by the nightly sync; organizer → watched). An explicit value is
    applied and frozen (``signals.watch_manual``). 404 (LookupError) on an unknown
    id; 400 (ValueError) on a non-pending proposal, an excluded channel or a channel
    already linked to another artist. Flushes, does NOT commit.

    Returns ``{proposal, channel, dispatch_backfill_channel_id}`` — the last is the
    channel id whose historical backfill the router must dispatch after the commit
    (watched and never backfilled), else None.
    """
    proposal = await _get_pending(db, proposal_id)

    if proposal.subject_kind == "organizer":
        channel = await _accept_organizer(db, proposal, watched)
    elif proposal.artist_id is None:
        raise ValueError(f"Proposal {proposal_id} has no artist")
    elif proposal.proposal_kind == "replace":
        channel = await _accept_replace(db, proposal, watched)
    else:
        channel = await _accept_artist_link(db, proposal, watched)

    now = _now()
    proposal.state = "accepted"
    proposal.decided_at = now
    proposal.updated_at = now
    await db.flush()

    dispatch = None
    if channel.watched and not (channel.signals or {}).get("backfill_dispatched_at"):
        dispatch = channel.id
    return {
        "proposal": _proposal_item(proposal),
        "channel": _channel_item(channel),
        "dispatch_backfill_channel_id": dispatch,
    }


async def reject(db: AsyncSession, proposal_id: int) -> dict:
    """Reject a pending proposal (the nightly task never re-proposes it). 404 on an
    unknown id, 400 on a non-pending one. Flushes, does NOT commit."""
    proposal = await _get_pending(db, proposal_id)
    now = _now()
    proposal.state = "rejected"
    proposal.decided_at = now
    proposal.updated_at = now
    await db.flush()
    return _proposal_item(proposal)


async def mark_backfill_dispatched(db: AsyncSession, channel_id: int) -> None:
    """Stamp ``signals.backfill_dispatched_at`` once the router dispatched the
    backfill, so the nightly watch sync never re-launches it. Does NOT commit."""
    row = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if row is None:
        return
    row.signals = {**(row.signals or {}), "backfill_dispatched_at": _now().isoformat()}
    await db.flush()
