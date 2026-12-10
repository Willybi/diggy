from database import Base
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)


class Channel(Base):
    """Watched source channel (C14.b).

    A first-class channel we watch for DJ sets — YouTube for this slice
    ('soundcloud' later). ``external_id`` is the platform-side channel id
    (a YouTube « UC… » id), NULL until resolved. ``channel_type`` is an
    application-level label ('artist' | 'label' | 'organizer' | 'radio'), a
    plain String (no PG enum). ``artist_id`` links to the artist when the
    channel is one (a venue/organiser channel has none). ``watched`` /
    ``excluded`` are the curation flags, ``signals`` snapshots curation/coverage,
    and ``last_checked_at`` (stamped by the later watch lot) drives the cadence.
    """

    __tablename__ = "channels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # 'youtube' for this slice, 'soundcloud' later (plain String, no PG enum)
    platform = Column(String(20), nullable=False)
    # Platform-side channel id (YouTube « UC… »), NULL until resolved
    external_id = Column(String(64), nullable=True)
    name = Column(String(255), nullable=False)
    # Application values: 'artist' | 'label' | 'organizer' | 'radio'
    channel_type = Column(String(20), nullable=True)
    artist_id = Column(
        Integer, ForeignKey("artists.id", ondelete="SET NULL"), nullable=True
    )
    watched = Column(Boolean, nullable=False, default=False, server_default="false")
    excluded = Column(Boolean, nullable=False, default=False, server_default="false")
    # Snapshot of curation/coverage signals
    signals = Column(JSON, nullable=True)
    last_checked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint(
            "platform", "external_id", name="uq_channel_platform_external"
        ),
        # Backs the per-platform "due" selection (platform + last_checked_at
        # ordering) of the watch lot; only watched channels are ever polled, so
        # drop the rest from the index. sqlite_where is mandatory so the test
        # harness (create_all on SQLite) reproduces the partial condition.
        Index(
            "ix_channels_due",
            "platform",
            "last_checked_at",
            postgresql_where=text("watched IS TRUE"),
            sqlite_where=text("watched IS TRUE"),
        ),
    )


class ChannelLinkProposal(Base):
    """Proposed subject ↔ channel link (C14.d).

    One row per (subject, proposed channel) produced by the automatic linking
    rules: the subject is an artist (``artist_id``) or an organizer (``org_name``,
    no artist row). ``subject_key`` is the stable uniqueness key —
    ``"artist:{artist_id}"`` or ``"org:{folded name}"`` — because NULLs are never
    equal in a PG unique constraint, so ``(artist_id, org_name)`` could not back
    one. ``proposal_kind`` is 'link' (no channel yet) or 'replace' (swap the
    channel currently linked, ``current_channel_id``). ``decision`` is what the
    rules decided ('auto' | 'review'), ``state`` what became of it ('pending' |
    'accepted' | 'rejected'); ``sources`` keeps the per-source evidence. Every
    application value is a plain String (no PG enum).
    """

    __tablename__ = "channel_link_proposals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Application values: 'artist' | 'organizer'
    subject_kind = Column(String(20), nullable=False)
    # "artist:{artist_id}" | "org:{folded name}" — stable uniqueness key
    subject_key = Column(String(300), nullable=False)
    artist_id = Column(
        Integer, ForeignKey("artists.id", ondelete="CASCADE"), nullable=True
    )
    # Display name of an organizer subject (NULL for an artist)
    org_name = Column(String(255), nullable=True)
    # Application values: 'link' | 'replace'
    proposal_kind = Column(
        String(20), nullable=False, default="link", server_default="link"
    )
    platform = Column(
        String(20), nullable=False, default="youtube", server_default="youtube"
    )
    # Proposed platform-side channel id (YouTube « UC… »)
    proposed_external_id = Column(String(64), nullable=False)
    proposed_name = Column(String(255), nullable=True)
    # Channel currently linked to the subject (target of a 'replace')
    current_channel_id = Column(
        Integer, ForeignKey("channels.id", ondelete="CASCADE"), nullable=True
    )
    # Application values: 'auto' | 'review' — what the rules decided
    decision = Column(String(20), nullable=False)
    reason = Column(String(64), nullable=True)
    # Per-source evidence
    sources = Column(JSON, nullable=True)
    # Application values: 'pending' | 'accepted' | 'rejected'
    state = Column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now())
    decided_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "subject_key", "proposed_external_id", name="uq_channel_link_proposal"
        ),
        Index("ix_channel_link_proposals_state", "state"),
    )
