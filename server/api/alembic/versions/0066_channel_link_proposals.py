"""channel_link_proposals — data foundation of automatic channel linking (C14.d, L1).

C14.d links artists / organizers to YouTube channels automatically from several
sources; uncertain cases go to an admin "to validate" queue. This migration lays
the data only (no linking logic):

- New table ``channel_link_proposals``: one row per (subject, proposed channel),
  unique ``(subject_key, proposed_external_id)``. ``subject_key`` is
  "artist:{artist_id}" | "org:{folded name}" (NULLs are never equal in a PG
  unique constraint, so the nullable ``artist_id`` / ``org_name`` cannot back
  it). ``subject_kind`` 'artist' | 'organizer', ``proposal_kind`` 'link' |
  'replace', ``decision`` 'auto' | 'review', ``state`` 'pending' | 'accepted' |
  'rejected' — all plain Strings (no PG enum); ``state`` is indexed.
  ``artist_id`` → artists and ``current_channel_id`` → channels both
  ``ON DELETE CASCADE``.
- ``sets.channel_external_id`` (String(64), nullable, indexed): YouTube « UC… »
  id of the channel hosting the video, NULL if unknown. Not a FK to channels.
  No backfill here (later lot).
"""

import sqlalchemy as sa
from alembic import op

revision = "0066"
down_revision = "0065"


def upgrade():
    op.create_table(
        "channel_link_proposals",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("subject_kind", sa.String(length=20), nullable=False),
        sa.Column("subject_key", sa.String(length=300), nullable=False),
        sa.Column("artist_id", sa.Integer(), nullable=True),
        sa.Column("org_name", sa.String(length=255), nullable=True),
        sa.Column(
            "proposal_kind", sa.String(length=20), nullable=False, server_default="link"
        ),
        sa.Column(
            "platform", sa.String(length=20), nullable=False, server_default="youtube"
        ),
        sa.Column("proposed_external_id", sa.String(length=64), nullable=False),
        sa.Column("proposed_name", sa.String(length=255), nullable=True),
        sa.Column("current_channel_id", sa.Integer(), nullable=True),
        sa.Column("decision", sa.String(length=20), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("sources", sa.JSON(), nullable=True),
        sa.Column(
            "state", sa.String(length=20), nullable=False, server_default="pending"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["artist_id"], ["artists.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["current_channel_id"], ["channels.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "subject_key", "proposed_external_id", name="uq_channel_link_proposal"
        ),
    )
    op.create_index(
        "ix_channel_link_proposals_state", "channel_link_proposals", ["state"]
    )

    op.add_column(
        "sets",
        sa.Column("channel_external_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_sets_channel_external_id", "sets", ["channel_external_id"]
    )


def downgrade():
    op.drop_index("ix_sets_channel_external_id", table_name="sets")
    op.drop_column("sets", "channel_external_id")
    op.drop_index(
        "ix_channel_link_proposals_state", table_name="channel_link_proposals"
    )
    op.drop_table("channel_link_proposals")
