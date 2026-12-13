from database import Base
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import relationship


class Artist(Base):
    __tablename__ = "artists"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(500), nullable=False)
    normalized_name = Column(String(500), unique=True, nullable=False)
    real_name = Column(String(255), nullable=True)
    country = Column(String(2), nullable=True)
    deezer_id = Column(String(64), nullable=True)
    deezer_searched_at = Column(DateTime(timezone=True), nullable=True)
    # E1-style re-scan accounting for the Deezer link search (mirror of
    # catalog.deezer_search_attempts): a no-match artist is retried after 30
    # then 90 days and abandoned for good after 3 attempts. Backlog loop-safe.
    deezer_search_attempts = Column(
        SmallInteger, nullable=False, server_default="0", default=0
    )
    soundcloud_id = Column(String(64), nullable=True)
    trackid_id = Column(String(64), nullable=True)
    bio = Column(Text, nullable=True)
    has_artwork = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True))
    # Reversible masking (same convention as catalog.hidden_reason): NULL =
    # visible; otherwise the id of the rule that hid the artist, so a rule can be
    # reverted on its own. A hidden artist is excluded from listings/search but
    # stays reachable by id. Never inferred onto its tracks (masked per track).
    hidden_reason = Column(String(50), nullable=True)
    hidden_at = Column(DateTime(timezone=True), nullable=True)
    # C16: dominant canonical genre family of the artist's tracks (computed later).
    genre_family = Column(String(40), nullable=True)

    # Partial unique index: one row per real Deezer artist, but the NOT_FOUND
    # sentinel may repeat freely (many artists confirmed absent from Deezer).
    # Prod already carries this index (created by hand outside migrations, AU3);
    # migration 0034 declares it with IF NOT EXISTS. sqlite_where is mandatory so
    # the test harness (create_all on SQLite) reproduces the constraint.
    __table_args__ = (
        Index(
            "uq_artists_deezer_id",
            "deezer_id",
            unique=True,
            postgresql_where=text("deezer_id IS NOT NULL AND deezer_id <> 'NOT_FOUND'"),
            sqlite_where=text("deezer_id IS NOT NULL AND deezer_id <> 'NOT_FOUND'"),
        ),
        # Backs the link-candidate tier queries (unlinked artists, by searched_at).
        # postgresql_where ONLY — a non-unique perf index, so the test harness may
        # create it as a full index on SQLite (precedent: ix_catalog_deezer_searched_at).
        Index(
            "ix_artists_deezer_searched_at",
            "deezer_searched_at",
            postgresql_where=text("deezer_id IS NULL"),
        ),
        Index("ix_artists_genre_family", "genre_family"),
    )

    aliases = relationship(
        "ArtistAlias", back_populates="artist", cascade="all, delete-orphan"
    )
    # set_artists.artist_id / catalog_artists.artist_id are PK columns with a
    # DB-level ON DELETE CASCADE. passive_deletes="all" makes the ORM defer that
    # cascade entirely to the DB and NEVER try to NULL the child FK on artist
    # delete — nulling a PK column raises AssertionError ("tried to blank-out
    # primary key column"), and it is always wrong here. "all" (not True) is
    # required because True still nulls out an *already-loaded* collection; only
    # "all" leaves loaded children untouched too. The merge in
    # artist_service.link_to_deezer still reassigns these rows to the canonical
    # artist first (the DB cascade would delete them, not move them); this flag
    # just makes the delete crash-proof regardless of session state.
    set_links = relationship(
        "SetArtist", back_populates="artist", passive_deletes="all"
    )
    catalog_links = relationship(
        "CatalogArtist", back_populates="artist", passive_deletes="all"
    )


class ArtistAlias(Base):
    __tablename__ = "artist_aliases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    artist_id = Column(
        Integer,
        ForeignKey("artists.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    alias = Column(String(500), nullable=False)
    normalized_alias = Column(String(500), unique=True, nullable=False)

    artist = relationship("Artist", back_populates="aliases")


class FollowedArtist(Base):
    __tablename__ = "followed_artists"

    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    artist_id = Column(
        Integer,
        ForeignKey("artists.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
        index=True,
    )
    followed_at = Column(DateTime(timezone=True), server_default=func.now())


class ArtistActivity(Base):
    __tablename__ = "artist_activity"

    id = Column(Integer, primary_key=True, autoincrement=True)
    artist_id = Column(
        Integer,
        ForeignKey("artists.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Application values: 'release' | 'set' (plain String, no PG enum)
    activity_type = Column(String(16), nullable=False)
    source = Column(String(32), nullable=False)  # 'deezer' | 'trackid'
    # For 'release': Deezer TRACK id (since C6.c v2 albums are exploded per-track;
    # album id/title live in `payload`). For 'set': Diggy set id as string.
    external_id = Column(String(64), nullable=False)
    title = Column(String(500))
    external_url = Column(Text, nullable=True)
    catalog_id = Column(
        Integer, ForeignKey("catalog.id", ondelete="SET NULL"), nullable=True
    )
    set_id = Column(Integer, ForeignKey("sets.id", ondelete="SET NULL"), nullable=True)
    detected_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    # Never store external image URLs here (has_artwork/MinIO only)
    payload = Column(JSON, nullable=True)

    # Idempotence guarantee for the activity worker
    __table_args__ = (
        UniqueConstraint(
            "artist_id",
            "activity_type",
            "source",
            "external_id",
            name="uq_artist_activity_ext",
        ),
    )


class ArtistCohort(Base):
    """Derived watch cohort of artists (C14.a).

    One row per member artist. ``computed_tier`` is the tier the periodic
    recompute derives from signals already in the DB (library membership, likes,
    reliable DJ-set appearances over 12 months, catalog depth, manual follows);
    ``forced_tier`` / ``pinned`` / ``excluded`` are admin overrides the recompute
    NEVER overwrites. ``tier`` is the EFFECTIVE tier actually used (``forced_tier``
    if set, else ``computed_tier``) — always non-NULL. ``signals`` snapshots the
    last recompute's raw counts for auditability; ``last_checked_at`` (stamped by
    the later release-watch lot, not the recompute) drives the per-tier cadence.
    """

    __tablename__ = "artist_cohort"

    artist_id = Column(
        Integer,
        ForeignKey("artists.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Effective tier (1/2/3): forced_tier if set, else computed_tier. NOT NULL.
    tier = Column(SmallInteger, nullable=False)
    # Tier derived from the thresholds, before any admin override. NULL when the
    # artist no longer qualifies on signals but is kept alive by an override.
    computed_tier = Column(SmallInteger, nullable=True)
    forced_tier = Column(SmallInteger, nullable=True)
    pinned = Column(Boolean, nullable=False, default=False, server_default="false")
    excluded = Column(Boolean, nullable=False, default=False, server_default="false")
    # Snapshot of the last recompute: {nb_lib, nb_likes, nb_sets_12m, nb_catalog,
    # followed}.
    signals = Column(JSON, nullable=True)
    last_checked_at = Column(DateTime(timezone=True), nullable=True)
    last_recomputed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # Backs the per-tier "due" selection (tier + last_checked_at ordering) of
        # the release-watch lot; excluded rows are never watched, so drop them
        # from the index. sqlite_where is mandatory so the test harness
        # (create_all on SQLite) reproduces the partial condition.
        Index(
            "ix_artist_cohort_tier_checked",
            "tier",
            "last_checked_at",
            postgresql_where=text("excluded IS NOT TRUE"),
            sqlite_where=text("excluded IS NOT TRUE"),
        ),
    )


class ArtistFlag(Base):
    __tablename__ = "artist_flags"

    id = Column(Integer, primary_key=True, autoincrement=True)
    raw_artist_string = Column(String(500), nullable=False, unique=True)
    reason = Column(
        String(64), nullable=False
    )  # comma_unresolved | ampersand_ambiguous | ampersand_unknown
    tokens = Column(JSON, nullable=False)  # ["Romy", "Fred again.."]
    deezer_ids = Column(JSON, nullable=False)  # {"Romy": null, "Fred again..": "123"}
    status = Column(
        String(32), nullable=False, default="pending", server_default="pending"
    )  # pending | validated | skipped
    resolved_artist_ids = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True))
    updated_at = Column(DateTime(timezone=True))
