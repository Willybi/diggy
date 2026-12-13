import enum

from database import Base
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.orm import backref, relationship

from .base import StringArray


class DJSet(Base):
    __tablename__ = "sets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    external_id = Column(String(64), nullable=True)
    source = Column(String(64), nullable=False)
    source_url = Column(Text, nullable=True)
    title = Column(String(500), nullable=False)
    event = Column(String(255), nullable=True)
    venue = Column(String(255), nullable=True)
    played_date = Column(Date, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    description = Column(Text, nullable=True)
    external_slug = Column(String(500), nullable=True)
    has_artwork = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True))
    last_crawled_at = Column(DateTime(timezone=True))
    parent_set_id = Column(
        Integer, ForeignKey("sets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_virtual = Column(Boolean, nullable=False, default=False, server_default="false")
    normalized_title = Column(String(500), nullable=True)
    # Search-only folded form of the set's searchable text (title + artists):
    # lowercased, accent-stripped, punctuation collapsed to spaces (utils.search_fold).
    # Populated by the importer/backfill; drives the accent/punctuation-insensitive
    # set search. NOT an identity key (distinct from normalized_title).
    search_text = Column(String(500), nullable=True)
    part_number = Column(Integer, nullable=True)
    part_total = Column(Integer, nullable=True)
    # C6.b re-crawl state — completion_pct = trackid_index.time_hit_rate for
    # TrackID sets since C12 C.1 (linked/lines for community tracklists)
    completion_pct = Column(Float, nullable=True)
    last_recrawl_at = Column(DateTime(timezone=True), nullable=True)
    # Consecutive re-crawls WITHOUT progression; reset to 0 whenever
    # completion_pct improves, 3 stale runs finalize the set
    recrawl_count = Column(Integer, nullable=False, default=0, server_default="0")
    # 'active' | 'final' — plain String like platform, no PG enum
    recrawl_status = Column(
        String(16), nullable=False, default="active", server_default="active"
    )
    # C8 reliability flag: a low-trust TrackID set (mostly unidentified tracks,
    # no source_url, placeholder artwork). Hidden everywhere + excluded from
    # proximity scoring; the underlying tracks are kept. Recomputed on every
    # (re-)import via trackid.reliability.compute_set_unreliable.
    unreliable = Column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # C12 detail-capture: TrackID exposes whether the audiostream can be
    # reprocessed. Persisted at index time so we don't re-fetch 300k details.
    can_reprocess = Column(Boolean, nullable=True)
    # C13.a set signals — mirrored from the TrackID detail payload at every
    # (re-)import (also backfilled from trackid_index for existing sets). channel
    # and styles surface in the UI (source channel + genre signal); the hit-rate /
    # favourite / like counts are data-only ("it costs nothing, it'll be there").
    channel = Column(String(255), nullable=True)
    styles = Column(StringArray, nullable=True)
    # Share of the set DURATION that is identified, 0..1 — the "% identified"
    # shown everywhere (trackid/coverage.py): TrackID's timeHitRate, else
    # recomputed from the track timecodes; virtual parent = best child.
    time_hit_rate = Column(Float, nullable=True)
    track_hit_rate = Column(Float, nullable=True)
    favourite_count = Column(Integer, nullable=True)
    like_count = Column(Integer, nullable=True)
    # C13.e derived set metadata — computed from the title/channel at every
    # (re-)import (also backfilled for existing sets). event_date is the EVENT
    # date parsed out of the title when unambiguous (the app prefers it over
    # played_date, which is TrackID's often-upload createdOn); channel_canonical
    # normalises channel through a curated gazetteer (unifies "Boiler Room" &
    # variants), raw cleaned passthrough otherwise. Both nullable (abstain when
    # unsure — invariant #4).
    event_date = Column(Date, nullable=True)
    channel_canonical = Column(String(255), nullable=True)
    # C14.c community tracklists. tracklist_source: NULL = TrackID/historical
    # tracklist, 'community' = lines read from the YouTube description/comments
    # (plain String, no SA enum). tracklist_checked_at = last YouTube read of the
    # description + comments.
    tracklist_source = Column(String(20), nullable=True)
    tracklist_checked_at = Column(DateTime(timezone=True), nullable=True)
    # C14.d: YouTube « UC… » id of the channel hosting the video, NULL if unknown.
    # Written when the video is read anyway (crawl / backfill / tracklist fetch).
    # NOT a link to `channels` (no FK): a set's host channel may be unwatched.
    channel_external_id = Column(String(64), nullable=True)
    # C16: dominant canonical genre family of the set's tracks (computed later).
    genre_family = Column(String(40), nullable=True)

    __table_args__ = (
        UniqueConstraint("external_id", "source", name="uq_set_external_source"),
        Index("ix_sets_channel_external_id", "channel_external_id"),
        Index("ix_sets_genre_family", "genre_family"),
    )

    tracks = relationship(
        "SetTrack",
        back_populates="dj_set",
        cascade="all, delete-orphan",
        order_by="SetTrack.position",
    )
    artist_links = relationship(
        "SetArtist",
        back_populates="dj_set",
        cascade="all, delete-orphan",
    )
    children = relationship(
        "DJSet",
        foreign_keys=[parent_set_id],
        backref=backref("parent", remote_side="DJSet.id"),
    )


class SetArtist(Base):
    __tablename__ = "set_artists"

    set_id = Column(
        Integer, ForeignKey("sets.id", ondelete="CASCADE"), primary_key=True
    )
    artist_id = Column(
        Integer,
        ForeignKey("artists.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    role = Column(String(32), nullable=True)
    position = Column(Integer, nullable=True)

    dj_set = relationship("DJSet", back_populates="artist_links")
    artist = relationship("Artist", back_populates="set_links")


class SetTrack(Base):
    __tablename__ = "set_tracks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    set_id = Column(
        Integer, ForeignKey("sets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    catalog_id = Column(
        Integer,
        ForeignKey("catalog.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    position = Column(Integer, nullable=False)
    timecode_ms = Column(Integer, nullable=True)
    raw_title = Column(String(500), nullable=True)
    raw_artist = Column(String(500), nullable=True)
    is_id = Column(Boolean, default=False)
    trackid_music_track_id = Column(Integer, nullable=True, index=True)
    # C12 detail-capture: persisted from the TrackID detail payload so the
    # mass hydration doesn't have to re-fetch it later.
    label = Column(String(255), nullable=True)
    end_time_ms = Column(Integer, nullable=True)
    # C14.c: last attempt at linking a community (text-only) line to a catalog
    # row — keeps the nightly linker from re-searching the same line every run.
    match_attempted_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("set_id", "position", name="uq_set_track_position"),
    )

    dj_set = relationship("DJSet", back_populates="tracks")
    catalog = relationship("CatalogEntry")


class UserSetFollow(Base):
    __tablename__ = "user_set_follows"

    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    set_id = Column(
        Integer,
        ForeignKey("sets.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    followed_at = Column(DateTime(timezone=True))


class SetFlagType(str, enum.Enum):
    duplicate_candidate = "duplicate_candidate"
    part_candidate = "part_candidate"
    part_overlap_anomaly = "part_overlap_anomaly"


class SetFlagStatus(str, enum.Enum):
    pending = "pending"
    attached = "attached"
    rejected = "rejected"


class SetFlag(Base):
    __tablename__ = "set_flags"

    id = Column(Integer, primary_key=True, autoincrement=True)
    set_id_a = Column(
        Integer, ForeignKey("sets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    set_id_b = Column(
        Integer, ForeignKey("sets.id", ondelete="CASCADE"), nullable=True, index=True
    )
    flag_type = Column(SAEnum(SetFlagType, name="set_flag_type"), nullable=False)
    confidence = Column(Float, nullable=True)
    signals = Column(JSON, nullable=True)
    status = Column(
        SAEnum(SetFlagStatus, name="set_flag_status"),
        nullable=False,
        default=SetFlagStatus.pending,
        server_default="pending",
    )
    resolved_by = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    group_key = Column(String(500), nullable=True, index=True)
    member_set_ids = Column(JSON, nullable=True)

    __table_args__ = (
        UniqueConstraint("set_id_a", "set_id_b", name="uq_set_flag_pair"),
        # Partial unique index created as-is in 0030, hence the uq_ name
        Index(
            "uq_set_flag_group_key",
            "group_key",
            unique=True,
            postgresql_where=text("group_key IS NOT NULL"),
        ),
    )
