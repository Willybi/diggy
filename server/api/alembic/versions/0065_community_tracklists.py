"""community_tracklists — YouTube community tracklists on sets (C14.c, lot 3).

C14.c gives the metadata-only YouTube sets a tracklist read from the video
description or comments. Three nullable columns, no backfill, no index:

- ``sets.tracklist_source`` (String(20)): NULL = TrackID/historical tracklist,
  'community' = YouTube community tracklist (plain String, no PG enum).
- ``sets.tracklist_checked_at``: last YouTube read of the description and
  comments.
- ``set_tracks.match_attempted_at``: last attempt at linking a community
  (text-only) line to a catalog row, so the nightly linker does not re-search
  the same line every run.
"""

import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"


def upgrade():
    op.add_column(
        "sets", sa.Column("tracklist_source", sa.String(length=20), nullable=True)
    )
    op.add_column(
        "sets",
        sa.Column("tracklist_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "set_tracks",
        sa.Column("match_attempted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("set_tracks", "match_attempted_at")
    op.drop_column("sets", "tracklist_checked_at")
    op.drop_column("sets", "tracklist_source")
