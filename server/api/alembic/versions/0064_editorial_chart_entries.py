"""editorial_chart_entries — Beatport Top 100 + DJ charts snapshots (C15, lot 3).

C15 feeds editorial trend signals into the trend computation. This table stores
the daily Beatport captures written by the ``ingest_beatport_charts`` task and
read only by ``compute_trends`` (later lot):

- ``kind`` (String(20)): application values 'top100' | 'dj_chart' (plain
  String, no PG enum). ``chart_external_id`` = the genre id for a Top 100, the
  chart id for a DJ chart; ``chart_date`` = the UTC capture day for a Top 100,
  the publication day for a DJ chart.
- One row per title of a chart (``external_track_id``, ``position``,
  ``isrc``), unique on ``(source, kind, chart_external_id, chart_date,
  external_track_id)`` so a re-run is idempotent.
- ``catalog_id`` FK ``catalog.id`` ON DELETE SET NULL (repointed by the
  catalog merge), indexed with ``chart_date`` (trend window + retention).
"""

import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"


def upgrade():
    op.create_table(
        "editorial_chart_entries",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("chart_external_id", sa.String(length=64), nullable=False),
        sa.Column("chart_title", sa.String(length=255), nullable=True),
        sa.Column("genre_name", sa.String(length=100), nullable=True),
        sa.Column("chart_date", sa.Date(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=True),
        sa.Column("external_track_id", sa.String(length=64), nullable=False),
        sa.Column("isrc", sa.String(length=20), nullable=True),
        sa.Column("catalog_id", sa.Integer(), nullable=True),
        sa.Column("track_count", sa.Integer(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["catalog_id"], ["catalog.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source",
            "kind",
            "chart_external_id",
            "chart_date",
            "external_track_id",
            name="uq_editorial_chart_entry",
        ),
    )
    op.create_index(
        "ix_editorial_chart_entries_chart_date",
        "editorial_chart_entries",
        ["chart_date"],
    )
    op.create_index(
        "ix_editorial_chart_entries_catalog",
        "editorial_chart_entries",
        ["catalog_id"],
    )


def downgrade():
    op.drop_index(
        "ix_editorial_chart_entries_catalog", table_name="editorial_chart_entries"
    )
    op.drop_index(
        "ix_editorial_chart_entries_chart_date", table_name="editorial_chart_entries"
    )
    op.drop_table("editorial_chart_entries")
