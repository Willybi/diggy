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
from sqlalchemy.orm import relationship


class WatchedEntity(Base):
    __tablename__ = "watched_entities"

    id = Column(Integer, primary_key=True, autoincrement=True)
    external_id = Column(String(64), unique=True, nullable=False)
    source = Column(String(64), nullable=False, index=True)
    type = Column(
        String(20), nullable=False, server_default="playlist", default="playlist"
    )
    title = Column(String(255))
    description = Column(Text)
    created_at = Column(DateTime(timezone=True))
    last_crawled_at = Column(DateTime(timezone=True))
    # C6.e: advances only when a crawl inserts or removes a track — feeds the
    # adaptive crawl cadence (NULL falls back to created_at)
    last_changed_at = Column(DateTime(timezone=True), nullable=True)
    has_artwork = Column(Boolean, default=False)
    track_count = Column(Integer, nullable=True)
    owner = Column(String(255), nullable=True)
    current_task_id = Column(String(255), nullable=True)
    crawl_started_at = Column(DateTime(timezone=True), nullable=True)
    # C15.0: 'manual' (followed by a human) | 'auto' (auto-discovered) — plain
    # String, no PG enum. A human follow resets it to 'manual', which protects
    # the playlist from the automatic retirement of stale 'auto' playlists.
    origin = Column(
        String(10), nullable=False, default="manual", server_default="manual"
    )
    # C15.0: False = retired playlist — kept (radar_tracks history feeds the
    # trends) and still listed, but never crawled again by crawl_radar.
    watched = Column(Boolean, nullable=False, default=True, server_default="true")
    # C15.0: snapshot of the discovery scoring signals (filled by later lots)
    signals = Column(JSON, nullable=True)


class PlaylistCandidate(Base):
    """Auto-discovered playlist proposed to the admin (C15.0).

    One row per platform playlist (``source`` + ``external_id`` unique).
    ``state`` is an application-level label ('candidate' | 'dismissed' |
    'accepted'), a plain String (no PG enum). ``score`` / ``signals`` snapshot
    the discovery scoring; ``first_seen_at`` / ``last_evaluated_at`` /
    ``decided_at`` timestamp the discovery, the last re-scoring and the admin
    decision.
    """

    __tablename__ = "playlist_candidates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # 'deezer' | 'tidal' (plain String, no PG enum)
    source = Column(String(64), nullable=False)
    external_id = Column(String(64), nullable=False)
    title = Column(String(255), nullable=True)
    owner = Column(String(255), nullable=True)
    track_count = Column(Integer, nullable=True)
    fans = Column(Integer, nullable=True)
    # Application values: 'candidate' | 'dismissed' | 'accepted'
    state = Column(
        String(20), nullable=False, default="candidate", server_default="candidate"
    )
    score = Column(Float, nullable=True)
    signals = Column(JSON, nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=True)
    last_evaluated_at = Column(DateTime(timezone=True), nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "source", "external_id", name="uq_playlist_candidate_source_external"
        ),
        Index("ix_playlist_candidates_state", "state"),
    )


class EditorialChartEntry(Base):
    """One title of an editorial chart captured from a platform (C15, lot 3).

    Daily snapshots of the Beatport Top 100 per genre (``kind='top100'``,
    ``chart_external_id`` = genre id, ``chart_date`` = UTC capture day) and of
    the charts published by DJs (``kind='dj_chart'``, ``chart_external_id`` =
    chart id, ``chart_date`` = publication day). Written by the
    ``ingest_beatport_charts`` task, read only by the trend computation.
    ``kind`` is an application label (plain String, no PG enum). ``catalog_id``
    is repointed by ``catalog_merge`` (SET NULL alone would lose the signal).
    """

    __tablename__ = "editorial_chart_entries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # 'beatport' (plain String, no PG enum)
    source = Column(String(20), nullable=False)
    # Application values: 'top100' | 'dj_chart'
    kind = Column(String(20), nullable=False)
    chart_external_id = Column(String(64), nullable=False)
    chart_title = Column(String(255), nullable=True)
    genre_name = Column(String(100), nullable=True)
    chart_date = Column(Date, nullable=False)
    position = Column(Integer, nullable=True)
    external_track_id = Column(String(64), nullable=False)
    isrc = Column(String(20), nullable=True)
    catalog_id = Column(
        Integer, ForeignKey("catalog.id", ondelete="SET NULL"), nullable=True
    )
    track_count = Column(Integer, nullable=True)
    captured_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "source",
            "kind",
            "chart_external_id",
            "chart_date",
            "external_track_id",
            name="uq_editorial_chart_entry",
        ),
        Index("ix_editorial_chart_entries_chart_date", "chart_date"),
        Index("ix_editorial_chart_entries_catalog", "catalog_id"),
    )


class UserFollow(Base):
    __tablename__ = "user_follows"

    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    entity_id = Column(
        Integer,
        ForeignKey("watched_entities.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
        index=True,
    )
    followed_at = Column(DateTime(timezone=True))

    user = relationship("User")
    entity = relationship("WatchedEntity")


class UserRadarState(Base):
    __tablename__ = "user_radar_state"

    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    catalog_id = Column(
        Integer,
        ForeignKey("catalog.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    status = Column(String(20), nullable=False, server_default="new", default="new")
    updated_at = Column(DateTime(timezone=True))

    user = relationship("User")
    catalog = relationship("CatalogEntry")


class RadarTrack(Base):
    __tablename__ = "radar_tracks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    watched_entity_id = Column(
        Integer, ForeignKey("watched_entities.id", ondelete="CASCADE"), nullable=False
    )
    external_track_id = Column(String(255), nullable=False)
    source = Column(String(50), nullable=False)
    title = Column(String(500), nullable=False)
    artist = Column(String(500))
    isrc = Column(String(20))
    detected_at = Column(DateTime(timezone=True))
    catalog_id = Column(
        Integer, ForeignKey("catalog.id", ondelete="SET NULL"), nullable=True
    )
    removed_at = Column(DateTime(timezone=True), nullable=True)
    is_initial_detection = Column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    __table_args__ = (
        UniqueConstraint(
            "watched_entity_id", "external_track_id", name="uq_radar_playlist_track"
        ),
        Index("ix_radar_tracks_watched_entity", "watched_entity_id"),
        Index("ix_radar_tracks_catalog", "catalog_id"),
        Index("ix_radar_tracks_source_detected", "source", text("detected_at DESC")),
    )


class RadarTrend(Base):
    __tablename__ = "radar_trends"

    catalog_id = Column(
        Integer, ForeignKey("catalog.id", ondelete="CASCADE"), primary_key=True
    )
    trend_score = Column(Float, nullable=False, server_default="0", default=0)
    window_days = Column(Integer, server_default="30", default=30)
    detection_count = Column(Integer, server_default="0", default=0)
    family = Column(String(50), nullable=True)
    rank_in_family = Column(Integer, nullable=True)
    rank_global = Column(Integer, nullable=True)
    velocity = Column(Float, nullable=True)
    source_count = Column(Integer, nullable=True)
    computed_at = Column(DateTime(timezone=True))

    __table_args__ = (
        # radar_service.list_bi_score: per-family ranking + global rank lookups
        Index("ix_radar_trends_family_rank", "family", "rank_in_family"),
        Index("ix_radar_trends_rank_global", "rank_global"),
    )

    catalog = relationship("CatalogEntry")
