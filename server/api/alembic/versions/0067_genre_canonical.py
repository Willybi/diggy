"""genre_canonical — data foundation of the canonical track genre (C16, L1).

``catalog.genres`` is a TEXT[] of raw names with no provenance: it cannot say
where a genre came from nor let an admin correct it. C16 gives each track ONE
canonical genre taken from the Beatport taxonomy (genre + sub-genre + family),
with a source (beatport > admin > model), a confidence and a "forced" flag that
lets an admin override Beatport. Non-electronic tracks fall into an "Autre"
family. This migration lays the data only (no seed, no genre written):

- New table ``genre_taxonomy``: one row per Beatport genre or sub-genre,
  ``kind`` 'genre' | 'sub_genre' (plain String, no PG enum). Beatport numbers
  genres and sub-genres in distinct id spaces → unique ``(kind, beatport_id)``.
  ``parent_id`` (sub-genre → genre) self-FK ``ON DELETE SET NULL``.
- ``catalog``: ``genre_id`` / ``sub_genre_id`` (FK genre_taxonomy SET NULL),
  ``genre_family``, ``genre_detail`` (precise genre of an "Autre" track),
  ``genre_source``, ``genre_confidence``, ``genre_forced`` (NOT NULL, default
  false — existing rows must get a value), ``genre_set_at``, ``ai_flagged_at``
  (admin "AI music" marker, no masking effect), ``genre_model_at`` (L7: last
  evaluation by the genre model, whatever the outcome — not part of the genre
  block). Indexed: ``genre_family``, ``genre_id``, and the partial
  ``ix_catalog_genre_model_queue`` on ``genre_model_at`` (rows the model may
  write: visible, empty or model genre) serving the nightly work list. ``catalog.genres`` is untouched (still the raw signal read by
  similarity and trends).
- ``albums.deezer_genres`` (TEXT[], nullable, NO default): NULL = never read,
  ``{}`` = Deezer has no genre for the album.
- ``sets.genre_family`` / ``artists.genre_family`` (String(40), indexed): the
  dominant family, computed in a later lot.
No backfill here.
"""

import sqlalchemy as sa
from alembic import op

revision = "0067"
down_revision = "0066"


def upgrade():
    op.create_table(
        "genre_taxonomy",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("beatport_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("name", sa.String(length=150), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("category", sa.String(length=20), nullable=True),
        sa.Column("family", sa.String(length=40), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["genre_taxonomy.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "kind", "beatport_id", name="uq_genre_taxonomy_kind_beatport"
        ),
    )

    op.add_column("catalog", sa.Column("genre_id", sa.Integer(), nullable=True))
    op.add_column("catalog", sa.Column("sub_genre_id", sa.Integer(), nullable=True))
    op.add_column(
        "catalog", sa.Column("genre_family", sa.String(length=40), nullable=True)
    )
    op.add_column(
        "catalog", sa.Column("genre_detail", sa.String(length=100), nullable=True)
    )
    op.add_column(
        "catalog", sa.Column("genre_source", sa.String(length=20), nullable=True)
    )
    op.add_column("catalog", sa.Column("genre_confidence", sa.Float(), nullable=True))
    op.add_column(
        "catalog",
        sa.Column(
            "genre_forced", sa.Boolean(), nullable=False, server_default="false"
        ),
    )
    op.add_column(
        "catalog",
        sa.Column("genre_set_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "catalog",
        sa.Column("ai_flagged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "catalog",
        sa.Column("genre_model_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "catalog_genre_id_fkey",
        "catalog",
        "genre_taxonomy",
        ["genre_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "catalog_sub_genre_id_fkey",
        "catalog",
        "genre_taxonomy",
        ["sub_genre_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_catalog_genre_family", "catalog", ["genre_family"])
    op.create_index("ix_catalog_genre_id", "catalog", ["genre_id"])
    op.create_index(
        "ix_catalog_genre_model_queue",
        "catalog",
        ["genre_model_at"],
        postgresql_where=sa.text(
            "hidden_reason IS NULL"
            " AND (genre_source IS NULL OR genre_source = 'model')"
        ),
    )

    op.add_column(
        "albums", sa.Column("deezer_genres", sa.ARRAY(sa.Text()), nullable=True)
    )

    op.add_column("sets", sa.Column("genre_family", sa.String(length=40), nullable=True))
    op.create_index("ix_sets_genre_family", "sets", ["genre_family"])

    op.add_column(
        "artists", sa.Column("genre_family", sa.String(length=40), nullable=True)
    )
    op.create_index("ix_artists_genre_family", "artists", ["genre_family"])


def downgrade():
    op.drop_index("ix_artists_genre_family", table_name="artists")
    op.drop_column("artists", "genre_family")

    op.drop_index("ix_sets_genre_family", table_name="sets")
    op.drop_column("sets", "genre_family")

    op.drop_column("albums", "deezer_genres")

    op.drop_index("ix_catalog_genre_model_queue", table_name="catalog")
    op.drop_index("ix_catalog_genre_id", table_name="catalog")
    op.drop_index("ix_catalog_genre_family", table_name="catalog")
    op.drop_constraint("catalog_sub_genre_id_fkey", "catalog", type_="foreignkey")
    op.drop_constraint("catalog_genre_id_fkey", "catalog", type_="foreignkey")
    op.drop_column("catalog", "genre_model_at")
    op.drop_column("catalog", "ai_flagged_at")
    op.drop_column("catalog", "genre_set_at")
    op.drop_column("catalog", "genre_forced")
    op.drop_column("catalog", "genre_confidence")
    op.drop_column("catalog", "genre_source")
    op.drop_column("catalog", "genre_detail")
    op.drop_column("catalog", "genre_family")
    op.drop_column("catalog", "sub_genre_id")
    op.drop_column("catalog", "genre_id")

    op.drop_table("genre_taxonomy")
