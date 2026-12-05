"""playlist_discovery — data foundation of automatic playlist discovery (C15.0).

C15.0 adds an AUTOMATIC discovery of editorial playlists (Deezer/Tidal): some
are followed outright ("auto"), others proposed to the admin ("candidates"),
and "auto" playlists that stop publishing new tracks are retired (no longer
crawled, never deleted — their radar_tracks history keeps feeding the trends).
This migration lays the data only (L1); discovery/scoring are later lots.

- ``watched_entities.origin`` (String(10), NOT NULL, default 'manual'):
  application values 'manual' | 'auto' (plain String, no PG enum).
- ``watched_entities.watched`` (Boolean, NOT NULL, default true): false = a
  retired playlist, kept but skipped by crawl_radar.
- ``watched_entities.signals`` (JSON, nullable): discovery scoring snapshot.
  Existing rows become 'manual' + watched=true through the server defaults.
- New table ``playlist_candidates``: one row per platform playlist (unique
  ``(source, external_id)``), ``state`` 'candidate' | 'dismissed' | 'accepted'
  (plain String, indexed), ``score`` / ``signals`` scoring snapshot and the
  ``first_seen_at`` / ``last_evaluated_at`` / ``decided_at`` timestamps.
"""

import sqlalchemy as sa
from alembic import op

revision = "0063"
down_revision = "0062"


def upgrade():
    op.add_column(
        "watched_entities",
        sa.Column(
            "origin", sa.String(length=10), nullable=False, server_default="manual"
        ),
    )
    op.add_column(
        "watched_entities",
        sa.Column("watched", sa.Boolean(), nullable=False, server_default="true"),
    )
    op.add_column("watched_entities", sa.Column("signals", sa.JSON(), nullable=True))

    op.create_table(
        "playlist_candidates",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("owner", sa.String(length=255), nullable=True),
        sa.Column("track_count", sa.Integer(), nullable=True),
        sa.Column("fans", sa.Integer(), nullable=True),
        sa.Column(
            "state", sa.String(length=20), nullable=False, server_default="candidate"
        ),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("signals", sa.JSON(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_evaluated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source", "external_id", name="uq_playlist_candidate_source_external"
        ),
    )
    op.create_index(
        "ix_playlist_candidates_state", "playlist_candidates", ["state"]
    )


def downgrade():
    op.drop_index("ix_playlist_candidates_state", table_name="playlist_candidates")
    op.drop_table("playlist_candidates")
    op.drop_column("watched_entities", "signals")
    op.drop_column("watched_entities", "watched")
    op.drop_column("watched_entities", "origin")
