# Diggy - Database Schema

> **Auto-generated** from `server/api/models/`. Do not edit below the MANUAL block — regenerate via `/schema_doc`.
> 39 tables across 7 domains.

<!-- MANUAL:BEGIN -->
## Conventions & domain rules

These notes are maintained by hand. Everything below the END marker
is auto-generated — do not edit it directly.

### Sentinels
- `artists.deezer_id = "NOT_FOUND"` marks an artist confirmed absent from Deezer.

### Deduplication
- `catalog.normalized_key` = lower(`artist|title`). Primary dedup key.
- `catalog.isrc` = secondary dedup key when available.

### Genre system
- `catalog.genres` is a `TEXT[]` of raw genre names as received from sources.
- Normalization uses the Wikidata-based graph: `genre_nodes` (canonical genres)
  linked by `genre_edges` (subgenre_of, related_to) and mapped from raw names
  via `genre_mappings`.
- Artist genres are computed dynamically from their catalog tracks
  (`artist_service._artist_genres()`), there is no association table.
- C16 canonical genre (migration 0067), alongside the raw `catalog.genres` (kept as a
  signal): `genre_taxonomy` = the Beatport genres + sub-genres, keyed by
  `(kind, beatport_id)` (genre and sub-genre ids are distinct spaces; sub-genre names
  are not unique), with `family` (house/techno/trance/bass/hard/mainstage/electronica/
  dj_tools/other) and `category` (electronic/open_format → family `other`).
  `catalog.genre_id`/`sub_genre_id` point at `genre_taxonomy.id` (NOT the Beatport id);
  `genre_family`, `genre_detail` (precise genre of an "other" track from a reliable
  source), `genre_source` (`beatport` > `admin` > `model`, rule in
  `workers/genre_authority.py`; `genre_forced` = admin override above Beatport),
  `genre_confidence` (model only), `genre_set_at`. `genre_model_at` = last model
  evaluation whatever the outcome (NOT part of the genre block; drives the nightly
  retry). `ai_flagged_at` = admin "AI music" marker, no masking. A catalog merge keeps
  the block of the higher-precedence source. `albums.deezer_genres` (NULL = never read,
  `[]` = Deezer has none) is a classifier signal. `sets.genre_family` /
  `artists.genre_family` = dominant family, recomputed nightly (NULL = mixed / too few).

### Provenance columns
- `catalog.bpm_source` / `catalog.key_source`: track which external source
  provided the authoritative BPM / key value (e.g. `"beatport"`, `"deezer"`).

### Lifecycle & radar columns
- `catalog.scope`: `"shared"` (default) or `"private"` (Rekordbox-only entries before enrichment).
- `catalog.origin`: how the entry entered the catalog (`"deezer"`, `"rekordbox"`, etc.).
- `catalog.status`: `"official"` (default), `"pending"`, etc.
- `radar_tracks.removed_at`: soft-delete timestamp for tracks removed from a playlist.
- `radar_tracks.is_initial_detection`: `true` for tracks present at first crawl
  (avoids inflating trend scores).

### Reserved columns (kept in DB, not exposed by the API)
- `artists.bio` / `artists.country` / `artists.real_name` / `artists.soundcloud_id`:
  never populated by any current source. Removed from the Pydantic schemas in AU3
  (A2-05); columns kept for a future enrichment chantier.
- `sets.event` / `sets.venue` / `sets.description`: no current source (TrackID.net)
  provides them. Removed from the API responses in AU3 (A2-08); columns kept.

### `uq_artists_deezer_id` (partial unique index)
- Partial unique index on `artists.deezer_id`
  (`WHERE deezer_id IS NOT NULL AND deezer_id <> 'NOT_FOUND'`): one row per real
  Deezer artist, while the `NOT_FOUND` sentinel may repeat freely.
- Originally created directly in prod outside any migration (AU3 follow-up). Now
  declared at the model (`Artist.__table_args__`, with `sqlite_where` so the test
  harness reproduces it) and shipped by migration `0034_uq_artists_deezer_id`
  (`CREATE UNIQUE INDEX IF NOT EXISTS`, a no-op against the identical prod index).
  The auto-generated index list above reflects this declaration.

### pg_trgm search indexes (migration-only, not in models)
- Migration `0058_search_trgm_indexes` ships `CREATE EXTENSION pg_trgm` + 10 GIN
  trigram indexes serving `/api/search`'s `ILIKE '%…%'` scopes: plain + compacted
  `replace(col, ' ', '')` expression pairs on `catalog.title`, `catalog.artist`,
  `artists.name`, `sets.search_text`, and `lower(channel)` /
  `replace(lower(channel), ' ', '')` on `trackid_index.channel`. BOTH arms of the
  `space_insensitive_ilike` OR must be indexable or Postgres seq-scans the whole OR.
- PG-only (SQLite/create_all never sees them); excluded from autogenerate via
  `_AUTOGEN_SKIP_INDEXES` in `alembic/env.py`, so they never appear in the
  auto-generated index lists below.

### Merge asymmetry
- Duplicate rows (false negatives) are cheap storage debt.
- Bad merges (false positives) are expensive data corruption.
- Always err toward separation.

### Model vs DB caveat
- This doc reflects SQLAlchemy model declarations. The actual DB may diverge
  if a migration altered a constraint manually (e.g. `ON DELETE`). When in
  doubt, check `alembic/versions/`.
<!-- MANUAL:END -->

## Table of contents

**Catalog hub:** `catalog` · `catalog_artists` · `albums` · `catalog_albums` · `track_embeddings` · `user_tracks`
**Users:** `users` · `user_opinions` · `user_collections` · `collection_items` · `collection_folders`
**Radar:** `watched_entities` · `playlist_candidates` · `user_follows` · `radar_tracks` · `radar_trends` · `editorial_chart_entries` · `user_radar_state`
**Artists:** `artists` · `artist_aliases` · `artist_flags` · `followed_artists` · `artist_activity` · `artist_cohort`
**Sets:** `sets` · `set_artists` · `set_tracks` · `set_flags` · `user_set_follows` · `trackid_index` · `channels` · `channel_link_proposals`
**Genres:** `genre_taxonomy` · `genre_nodes` · `genre_edges` · `genre_mappings`
**System:** `admin_audit_log` · `crawl_logs` · `metric_snapshots`

## Catalog hub

### `catalog`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `title` | String(500) | no |  |  |  |
| `artist` | String(500) | yes |  |  |  |
| `normalized_key` | String(500) | no | yes |  |  |
| `isrc` | String(20) | yes | yes |  |  |
| `deezer_id` | String(64) | yes |  |  |  |
| `beatport_id` | String(64) | yes |  |  |  |
| `bpm` | Float | yes |  |  |  |
| `key` | String(10) | yes |  |  |  |
| `duration_ms` | Integer | yes |  |  |  |
| `genres` | TEXT[] | yes |  |  | server_default='{}', default=func |
| `release_date` | Date | yes |  |  |  |
| `has_artwork` | Boolean | yes |  |  | default=False |
| `has_preview` | Boolean | yes |  |  | default=False |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `scope` | String(10) | no |  |  | server_default='shared', default='shared' |
| `owner_id` | Integer | yes |  | FK → users.id ON DELETE SET NULL |  |
| `bpm_source` | String(20) | yes |  |  |  |
| `key_source` | String(20) | yes |  |  |  |
| `bpm_analyzed_at` | DateTime(tz) | yes |  |  |  |
| `bpm_analysis_attempts` | Integer | no |  |  | server_default='0', default=0 |
| `label` | String(255) | yes |  |  |  |
| `deezer_searched_at` | DateTime(tz) | yes |  |  |  |
| `beatport_searched_at` | DateTime(tz) | yes |  |  |  |
| `deezer_search_attempts` | SmallInteger | no |  |  | server_default='0', default=0 |
| `beatport_search_attempts` | SmallInteger | no |  |  | server_default='0', default=0 |
| `enrich_priority` | SmallInteger | yes |  |  |  |
| `hidden_reason` | String(50) | yes |  |  |  |
| `hidden_at` | DateTime(tz) | yes |  |  |  |
| `genre_id` | Integer | yes |  | FK → genre_taxonomy.id ON DELETE SET NULL |  |
| `sub_genre_id` | Integer | yes |  | FK → genre_taxonomy.id ON DELETE SET NULL |  |
| `genre_family` | String(40) | yes |  |  |  |
| `genre_detail` | String(100) | yes |  |  |  |
| `genre_source` | String(20) | yes |  |  |  |
| `genre_confidence` | Float | yes |  |  |  |
| `genre_forced` | Boolean | no |  |  | server_default='false', default=False |
| `genre_set_at` | DateTime(tz) | yes |  |  |  |
| `genre_model_at` | DateTime(tz) | yes |  |  |  |
| `ai_flagged_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_catalog_beatport_id`: `beatport_id`
- `ix_catalog_beatport_searched_at`: `beatport_searched_at`
- `ix_catalog_bpm`: `bpm`
- `ix_catalog_bpm_analysis_backlog`: `id`
- `ix_catalog_created_at_id`: 
- `ix_catalog_deezer_id`: `deezer_id`
- `ix_catalog_deezer_searched_at`: `deezer_searched_at`
- `ix_catalog_duration_ms`: `duration_ms`
- `ix_catalog_enrich_priority`: `enrich_priority`
- `ix_catalog_genre_family`: `genre_family`
- `ix_catalog_genre_id`: `genre_id`
- `ix_catalog_genre_model_queue`: `genre_model_at`
- `ix_catalog_genres`: `genres`
- `ix_catalog_key`: `key`
- `ix_catalog_owner`: `owner_id`
- `ix_catalog_release_date`: `release_date`
- `ix_catalog_scope`: `scope`

### `catalog_artists`

Composite PK: (`catalog_id`, `artist_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `catalog_id` **PK** | Integer | no |  | FK → catalog.id ON DELETE CASCADE |  |
| `artist_id` **PK** | Integer | no |  | FK → artists.id ON DELETE CASCADE |  |
| `role` | String(32) | yes |  |  |  |
| `position` | Integer | yes |  |  |  |

**Indexes:**
- `ix_catalog_artists_artist_id`: `artist_id`

### `albums`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `title` | String(500) | no |  |  |  |
| `normalized_title` | String(500) | yes |  |  |  |
| `deezer_album_id` | String(64) | yes |  |  |  |
| `record_type` | Enum | yes |  |  |  |
| `release_date` | Date | yes |  |  |  |
| `label` | String(255) | yes |  |  |  |
| `artist_id` | Integer | yes |  | FK → artists.id ON DELETE SET NULL |  |
| `has_artwork` | Boolean | yes |  |  | default=False |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `deezer_genres` | NullableStringArray | yes |  |  |  |

**Indexes:**
- `ix_albums_artist_id`: `artist_id`
- `uq_albums_deezer_id`: `deezer_album_id` (unique)

### `catalog_albums`

Composite PK: (`catalog_id`, `album_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `catalog_id` **PK** | Integer | no |  | FK → catalog.id ON DELETE CASCADE |  |
| `album_id` **PK** | Integer | no |  | FK → albums.id ON DELETE CASCADE |  |

**Indexes:**
- `ix_catalog_albums_album_id`: `album_id`

### `track_embeddings`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `catalog_id` | Integer | no |  | FK → catalog.id ON DELETE CASCADE |  |
| `model_name` | String(50) | no |  |  |  |
| `model_version` | String(50) | no |  |  |  |
| `embedding` | EmbeddingVector | no |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  |  |

**Unique constraints:**
- `catalog_id`, `model_name`, `model_version` (`uq_track_embeddings_catalog_model`)

### `user_tracks`

Composite PK: (`user_id`, `catalog_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `user_id` **PK** | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `catalog_id` **PK** | Integer | no |  | FK → catalog.id ON DELETE RESTRICT |  |
| `rekordbox_id` | Integer | yes |  |  |  |
| `date_added` | DateTime(tz) | yes |  |  |  |
| `source` | String(50) | yes |  |  | server_default='rekordbox_import', default='rekordbox_import' |
| `file_path` | Text | yes |  |  |  |
| `rb_bpm` | Float | yes |  |  |  |
| `rb_key` | String(10) | yes |  |  |  |
| `rb_mytags` | JSON | yes |  |  | server_default='[]', default=func |
| `avis` | String(20) | yes |  |  |  |
| `has_artwork` | Boolean | yes |  |  | default=False |
| `created_at` | DateTime(tz) | yes |  |  | server_default=now() |

**Indexes:**
- `ix_user_tracks_catalog_id`: `catalog_id`

## Users

### `users`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `email` | String(255) | no | yes |  |  |
| `username` | String(100) | no | yes |  |  |
| `google_id` | String(255) | no | yes |  |  |
| `picture_url` | Text | yes |  |  |  |
| `is_active` | Boolean | no |  |  | default=True |
| `is_admin` | Boolean | no |  |  | server_default='false', default=False |
| `settings` | JSON | no |  |  | server_default='{}', default=func |
| `created_at` | DateTime(tz) | yes |  |  |  |

### `user_opinions`

Composite PK: (`user_id`, `entity_type`, `entity_key`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `user_id` **PK** | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `entity_type` **PK** | String(20) | no |  |  |  |
| `entity_key` **PK** | String(255) | no |  |  |  |
| `opinion` | String(20) | no |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_user_opinions_user_opinion`: `user_id`, `opinion`

### `user_collections`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `user_id` | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `name` | String(255) | no |  |  |  |
| `type` | String(20) | yes |  |  | server_default='playlist', default='playlist' |
| `folder_id` | Integer | yes |  | FK → collection_folders.id ON DELETE SET NULL |  |
| `created_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_user_collections_user_id`: `user_id`

### `collection_items`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `collection_id` | Integer | no |  | FK → user_collections.id ON DELETE CASCADE |  |
| `item_type` | String(20) | no |  |  |  |
| `item_id` | Integer | yes |  |  |  |
| `item_name` | String(255) | yes |  |  |  |
| `position` | Integer | yes |  |  | server_default='0', default=0 |
| `added_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_collection_items_collection_id`: `collection_id`

### `collection_folders`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `user_id` | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `name` | String(255) | no |  |  |  |
| `position` | Integer | yes |  |  | server_default='0', default=0 |
| `created_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_collection_folders_user_id`: `user_id`

## Radar

### `watched_entities`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `external_id` | String(64) | no | yes |  |  |
| `source` | String(64) | no |  |  |  |
| `type` | String(20) | no |  |  | server_default='playlist', default='playlist' |
| `title` | String(255) | yes |  |  |  |
| `description` | Text | yes |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `last_crawled_at` | DateTime(tz) | yes |  |  |  |
| `last_changed_at` | DateTime(tz) | yes |  |  |  |
| `has_artwork` | Boolean | yes |  |  | default=False |
| `track_count` | Integer | yes |  |  |  |
| `owner` | String(255) | yes |  |  |  |
| `current_task_id` | String(255) | yes |  |  |  |
| `crawl_started_at` | DateTime(tz) | yes |  |  |  |
| `origin` | String(10) | no |  |  | server_default='manual', default='manual' |
| `watched` | Boolean | no |  |  | server_default='true', default=True |
| `signals` | JSON | yes |  |  |  |

**Indexes:**
- `ix_watched_entities_source`: `source`

### `playlist_candidates`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `source` | String(64) | no |  |  |  |
| `external_id` | String(64) | no |  |  |  |
| `title` | String(255) | yes |  |  |  |
| `owner` | String(255) | yes |  |  |  |
| `track_count` | Integer | yes |  |  |  |
| `fans` | Integer | yes |  |  |  |
| `state` | String(20) | no |  |  | server_default='candidate', default='candidate' |
| `score` | Float | yes |  |  |  |
| `signals` | JSON | yes |  |  |  |
| `first_seen_at` | DateTime(tz) | yes |  |  |  |
| `last_evaluated_at` | DateTime(tz) | yes |  |  |  |
| `decided_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_playlist_candidates_state`: `state`

**Unique constraints:**
- `source`, `external_id` (`uq_playlist_candidate_source_external`)

### `user_follows`

Composite PK: (`user_id`, `entity_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `user_id` **PK** | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `entity_id` **PK** | Integer | no |  | FK → watched_entities.id ON DELETE CASCADE |  |
| `followed_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_user_follows_entity_id`: `entity_id`

### `radar_tracks`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `watched_entity_id` | Integer | no |  | FK → watched_entities.id ON DELETE CASCADE |  |
| `external_track_id` | String(255) | no |  |  |  |
| `source` | String(50) | no |  |  |  |
| `title` | String(500) | no |  |  |  |
| `artist` | String(500) | yes |  |  |  |
| `isrc` | String(20) | yes |  |  |  |
| `detected_at` | DateTime(tz) | yes |  |  |  |
| `catalog_id` | Integer | yes |  | FK → catalog.id ON DELETE SET NULL |  |
| `removed_at` | DateTime(tz) | yes |  |  |  |
| `is_initial_detection` | Boolean | no |  |  | server_default='false', default=False |

**Indexes:**
- `ix_radar_tracks_catalog`: `catalog_id`
- `ix_radar_tracks_source_detected`: `source`
- `ix_radar_tracks_watched_entity`: `watched_entity_id`

**Unique constraints:**
- `watched_entity_id`, `external_track_id` (`uq_radar_playlist_track`)

### `radar_trends`

PK: `catalog_id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `catalog_id` **PK** | Integer | no |  | FK → catalog.id ON DELETE CASCADE |  |
| `trend_score` | Float | no |  |  | server_default='0', default=0 |
| `window_days` | Integer | yes |  |  | server_default='30', default=30 |
| `detection_count` | Integer | yes |  |  | server_default='0', default=0 |
| `family` | String(50) | yes |  |  |  |
| `rank_in_family` | Integer | yes |  |  |  |
| `rank_global` | Integer | yes |  |  |  |
| `velocity` | Float | yes |  |  |  |
| `source_count` | Integer | yes |  |  |  |
| `computed_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_radar_trends_family_rank`: `family`, `rank_in_family`
- `ix_radar_trends_rank_global`: `rank_global`

### `editorial_chart_entries`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `source` | String(20) | no |  |  |  |
| `kind` | String(20) | no |  |  |  |
| `chart_external_id` | String(64) | no |  |  |  |
| `chart_title` | String(255) | yes |  |  |  |
| `genre_name` | String(100) | yes |  |  |  |
| `chart_date` | Date | no |  |  |  |
| `position` | Integer | yes |  |  |  |
| `external_track_id` | String(64) | no |  |  |  |
| `isrc` | String(20) | yes |  |  |  |
| `catalog_id` | Integer | yes |  | FK → catalog.id ON DELETE SET NULL |  |
| `track_count` | Integer | yes |  |  |  |
| `captured_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_editorial_chart_entries_catalog`: `catalog_id`
- `ix_editorial_chart_entries_chart_date`: `chart_date`

**Unique constraints:**
- `source`, `kind`, `chart_external_id`, `chart_date`, `external_track_id` (`uq_editorial_chart_entry`)

### `user_radar_state`

Composite PK: (`user_id`, `catalog_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `user_id` **PK** | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `catalog_id` **PK** | Integer | no |  | FK → catalog.id ON DELETE CASCADE |  |
| `status` | String(20) | no |  |  | server_default='new', default='new' |
| `updated_at` | DateTime(tz) | yes |  |  |  |

## Artists

### `artists`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `name` | String(500) | no |  |  |  |
| `normalized_name` | String(500) | no | yes |  |  |
| `real_name` | String(255) | yes |  |  |  |
| `country` | String(2) | yes |  |  |  |
| `deezer_id` | String(64) | yes |  |  |  |
| `deezer_searched_at` | DateTime(tz) | yes |  |  |  |
| `deezer_search_attempts` | SmallInteger | no |  |  | server_default='0', default=0 |
| `soundcloud_id` | String(64) | yes |  |  |  |
| `trackid_id` | String(64) | yes |  |  |  |
| `bio` | Text | yes |  |  |  |
| `has_artwork` | Boolean | yes |  |  | default=False |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `hidden_reason` | String(50) | yes |  |  |  |
| `hidden_at` | DateTime(tz) | yes |  |  |  |
| `genre_family` | String(40) | yes |  |  |  |

**Indexes:**
- `ix_artists_deezer_searched_at`: `deezer_searched_at`
- `ix_artists_genre_family`: `genre_family`
- `uq_artists_deezer_id`: `deezer_id` (unique)

### `artist_aliases`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `artist_id` | Integer | no |  | FK → artists.id ON DELETE CASCADE |  |
| `alias` | String(500) | no |  |  |  |
| `normalized_alias` | String(500) | no | yes |  |  |

**Indexes:**
- `ix_artist_aliases_artist_id`: `artist_id`

### `artist_flags`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `raw_artist_string` | String(500) | no | yes |  |  |
| `reason` | String(64) | no |  |  |  |
| `tokens` | JSON | no |  |  |  |
| `deezer_ids` | JSON | no |  |  |  |
| `status` | String(32) | no |  |  | server_default='pending', default='pending' |
| `resolved_artist_ids` | JSON | yes |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `updated_at` | DateTime(tz) | yes |  |  |  |

### `followed_artists`

Composite PK: (`user_id`, `artist_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `user_id` **PK** | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `artist_id` **PK** | Integer | no |  | FK → artists.id ON DELETE CASCADE |  |
| `followed_at` | DateTime(tz) | yes |  |  | server_default=now() |

**Indexes:**
- `ix_followed_artists_artist_id`: `artist_id`

### `artist_activity`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `artist_id` | Integer | no |  | FK → artists.id ON DELETE CASCADE |  |
| `activity_type` | String(16) | no |  |  |  |
| `source` | String(32) | no |  |  |  |
| `external_id` | String(64) | no |  |  |  |
| `title` | String(500) | yes |  |  |  |
| `external_url` | Text | yes |  |  |  |
| `catalog_id` | Integer | yes |  | FK → catalog.id ON DELETE SET NULL |  |
| `set_id` | Integer | yes |  | FK → sets.id ON DELETE SET NULL |  |
| `detected_at` | DateTime(tz) | no |  |  | server_default=now() |
| `payload` | JSON | yes |  |  |  |

**Indexes:**
- `ix_artist_activity_artist_id`: `artist_id`
- `ix_artist_activity_detected_at`: `detected_at`

**Unique constraints:**
- `artist_id`, `activity_type`, `source`, `external_id` (`uq_artist_activity_ext`)

### `artist_cohort`

PK: `artist_id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `artist_id` **PK** | Integer | no |  | FK → artists.id ON DELETE CASCADE |  |
| `tier` | SmallInteger | no |  |  |  |
| `computed_tier` | SmallInteger | yes |  |  |  |
| `forced_tier` | SmallInteger | yes |  |  |  |
| `pinned` | Boolean | no |  |  | server_default='false', default=False |
| `excluded` | Boolean | no |  |  | server_default='false', default=False |
| `signals` | JSON | yes |  |  |  |
| `last_checked_at` | DateTime(tz) | yes |  |  |  |
| `last_recomputed_at` | DateTime(tz) | yes |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  | server_default=now() |

**Indexes:**
- `ix_artist_cohort_tier_checked`: `tier`, `last_checked_at`

## Sets

### `sets`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `external_id` | String(64) | yes |  |  |  |
| `source` | String(64) | no |  |  |  |
| `source_url` | Text | yes |  |  |  |
| `title` | String(500) | no |  |  |  |
| `event` | String(255) | yes |  |  |  |
| `venue` | String(255) | yes |  |  |  |
| `played_date` | Date | yes |  |  |  |
| `duration_ms` | Integer | yes |  |  |  |
| `description` | Text | yes |  |  |  |
| `external_slug` | String(500) | yes |  |  |  |
| `has_artwork` | Boolean | yes |  |  | default=False |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `last_crawled_at` | DateTime(tz) | yes |  |  |  |
| `parent_set_id` | Integer | yes |  | FK → sets.id ON DELETE SET NULL |  |
| `is_virtual` | Boolean | no |  |  | server_default='false', default=False |
| `normalized_title` | String(500) | yes |  |  |  |
| `search_text` | String(500) | yes |  |  |  |
| `part_number` | Integer | yes |  |  |  |
| `part_total` | Integer | yes |  |  |  |
| `completion_pct` | Float | yes |  |  |  |
| `last_recrawl_at` | DateTime(tz) | yes |  |  |  |
| `recrawl_count` | Integer | no |  |  | server_default='0', default=0 |
| `recrawl_status` | String(16) | no |  |  | server_default='active', default='active' |
| `unreliable` | Boolean | no |  |  | server_default='false', default=False |
| `can_reprocess` | Boolean | yes |  |  |  |
| `channel` | String(255) | yes |  |  |  |
| `styles` | TEXT[] | yes |  |  |  |
| `time_hit_rate` | Float | yes |  |  |  |
| `track_hit_rate` | Float | yes |  |  |  |
| `favourite_count` | Integer | yes |  |  |  |
| `like_count` | Integer | yes |  |  |  |
| `event_date` | Date | yes |  |  |  |
| `channel_canonical` | String(255) | yes |  |  |  |
| `tracklist_source` | String(20) | yes |  |  |  |
| `tracklist_checked_at` | DateTime(tz) | yes |  |  |  |
| `channel_external_id` | String(64) | yes |  |  |  |
| `genre_family` | String(40) | yes |  |  |  |

**Indexes:**
- `ix_sets_channel_external_id`: `channel_external_id`
- `ix_sets_genre_family`: `genre_family`
- `ix_sets_parent_set_id`: `parent_set_id`

**Unique constraints:**
- `external_id`, `source` (`uq_set_external_source`)

### `set_artists`

Composite PK: (`set_id`, `artist_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `set_id` **PK** | Integer | no |  | FK → sets.id ON DELETE CASCADE |  |
| `artist_id` **PK** | Integer | no |  | FK → artists.id ON DELETE CASCADE |  |
| `role` | String(32) | yes |  |  |  |
| `position` | Integer | yes |  |  |  |

**Indexes:**
- `ix_set_artists_artist_id`: `artist_id`

### `set_tracks`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `set_id` | Integer | no |  | FK → sets.id ON DELETE CASCADE |  |
| `catalog_id` | Integer | yes |  | FK → catalog.id ON DELETE SET NULL |  |
| `position` | Integer | no |  |  |  |
| `timecode_ms` | Integer | yes |  |  |  |
| `raw_title` | String(500) | yes |  |  |  |
| `raw_artist` | String(500) | yes |  |  |  |
| `is_id` | Boolean | yes |  |  | default=False |
| `trackid_music_track_id` | Integer | yes |  |  |  |
| `label` | String(255) | yes |  |  |  |
| `end_time_ms` | Integer | yes |  |  |  |
| `match_attempted_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_set_tracks_catalog_id`: `catalog_id`
- `ix_set_tracks_set_id`: `set_id`
- `ix_set_tracks_trackid_music_track_id`: `trackid_music_track_id`

**Unique constraints:**
- `set_id`, `position` (`uq_set_track_position`)

### `set_flags`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `set_id_a` | Integer | no |  | FK → sets.id ON DELETE CASCADE |  |
| `set_id_b` | Integer | yes |  | FK → sets.id ON DELETE CASCADE |  |
| `flag_type` | Enum | no |  |  |  |
| `confidence` | Float | yes |  |  |  |
| `signals` | JSON | yes |  |  |  |
| `status` | Enum | no |  |  | server_default='pending', default=<SetFlagStatus.pending: 'pending'> |
| `resolved_by` | Integer | yes |  | FK → users.id ON DELETE SET NULL |  |
| `resolved_at` | DateTime(tz) | yes |  |  |  |
| `created_at` | DateTime(tz) | no |  |  |  |
| `group_key` | String(500) | yes |  |  |  |
| `member_set_ids` | JSON | yes |  |  |  |

**Indexes:**
- `ix_set_flags_group_key`: `group_key`
- `ix_set_flags_set_id_a`: `set_id_a`
- `ix_set_flags_set_id_b`: `set_id_b`
- `uq_set_flag_group_key`: `group_key` (unique)

**Unique constraints:**
- `set_id_a`, `set_id_b` (`uq_set_flag_pair`)

### `user_set_follows`

Composite PK: (`user_id`, `set_id`)

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `user_id` **PK** | Integer | no |  | FK → users.id ON DELETE CASCADE |  |
| `set_id` **PK** | Integer | no |  | FK → sets.id ON DELETE CASCADE |  |
| `followed_at` | DateTime(tz) | yes |  |  |  |

### `trackid_index`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `trackid_id` | Integer | no |  |  |  |
| `slug` | String(500) | yes |  |  |  |
| `title` | String(500) | yes |  |  |  |
| `channel` | String(255) | yes |  |  |  |
| `styles` | TEXT[] | yes |  |  |  |
| `status` | Integer | yes |  |  |  |
| `is_deleted` | Boolean | yes |  |  |  |
| `track_count` | Integer | yes |  |  |  |
| `duration` | String(64) | yes |  |  |  |
| `time_hit_rate` | Float | yes |  |  |  |
| `track_hit_rate` | Float | yes |  |  |  |
| `processing_priority` | Integer | yes |  |  |  |
| `artwork_url` | Text | yes |  |  |  |
| `added_on` | DateTime(tz) | yes |  |  |  |
| `created_on` | DateTime(tz) | yes |  |  |  |
| `added_by` | String(255) | yes |  |  |  |
| `added_by_id` | Integer | yes |  |  |  |
| `audio_stream_type` | Integer | yes |  |  |  |
| `external_id` | String(255) | yes |  |  |  |
| `url` | Text | yes |  |  |  |
| `favourite_count` | Integer | yes |  |  |  |
| `like_count` | Integer | yes |  |  |  |
| `average_rating` | Float | yes |  |  |  |
| `raw_json` | JSON | yes |  |  |  |
| `window_id` | String(64) | yes |  |  |  |
| `dedup_group_id` | Integer | yes |  |  |  |
| `score` | Float | yes |  |  |  |
| `score_components` | JSON | yes |  |  |  |
| `hydration_state` | String(32) | no |  |  | server_default='not_hydrated', default='not_hydrated' |
| `matched_artist_ids` | JSON | yes |  |  |  |
| `set_id` | Integer | yes |  | FK → sets.id ON DELETE SET NULL |  |
| `indexed_at` | DateTime(tz) | yes |  |  |  |
| `claimed_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_trackid_index_added_on`: `added_on`
- `ix_trackid_index_hydration_state`: `hydration_state`
- `ix_trackid_index_set_id`: `set_id`

### `channels`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `platform` | String(20) | no |  |  |  |
| `external_id` | String(64) | yes |  |  |  |
| `name` | String(255) | no |  |  |  |
| `channel_type` | String(20) | yes |  |  |  |
| `artist_id` | Integer | yes |  | FK → artists.id ON DELETE SET NULL |  |
| `watched` | Boolean | no |  |  | server_default='false', default=False |
| `excluded` | Boolean | no |  |  | server_default='false', default=False |
| `signals` | JSON | yes |  |  |  |
| `last_checked_at` | DateTime(tz) | yes |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  | server_default=now() |

**Indexes:**
- `ix_channels_due`: `platform`, `last_checked_at`

**Unique constraints:**
- `platform`, `external_id` (`uq_channel_platform_external`)

### `channel_link_proposals`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `subject_kind` | String(20) | no |  |  |  |
| `subject_key` | String(300) | no |  |  |  |
| `artist_id` | Integer | yes |  | FK → artists.id ON DELETE CASCADE |  |
| `org_name` | String(255) | yes |  |  |  |
| `proposal_kind` | String(20) | no |  |  | server_default='link', default='link' |
| `platform` | String(20) | no |  |  | server_default='youtube', default='youtube' |
| `proposed_external_id` | String(64) | no |  |  |  |
| `proposed_name` | String(255) | yes |  |  |  |
| `current_channel_id` | Integer | yes |  | FK → channels.id ON DELETE CASCADE |  |
| `decision` | String(20) | no |  |  |  |
| `reason` | String(64) | yes |  |  |  |
| `sources` | JSON | yes |  |  |  |
| `state` | String(20) | no |  |  | server_default='pending', default='pending' |
| `created_at` | DateTime(tz) | yes |  |  | server_default=now() |
| `updated_at` | DateTime(tz) | yes |  |  | server_default=now() |
| `decided_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_channel_link_proposals_state`: `state`

**Unique constraints:**
- `subject_key`, `proposed_external_id` (`uq_channel_link_proposal`)

## Genres

### `genre_taxonomy`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `beatport_id` | Integer | no |  |  |  |
| `kind` | String(10) | no |  |  |  |
| `name` | String(150) | no |  |  |  |
| `parent_id` | Integer | yes |  | FK → genre_taxonomy.id ON DELETE SET NULL |  |
| `category` | String(20) | yes |  |  |  |
| `family` | String(40) | yes |  |  |  |
| `description` | Text | yes |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  |  |
| `updated_at` | DateTime(tz) | yes |  |  |  |

**Unique constraints:**
- `kind`, `beatport_id` (`uq_genre_taxonomy_kind_beatport`)

### `genre_nodes`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `wikidata_id` | String(64) | no | yes |  |  |
| `label` | String(255) | no |  |  |  |
| `created_at` | DateTime(tz) | yes |  |  |  |

**Indexes:**
- `ix_genre_nodes_label`: `label`

### `genre_edges`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `from_node_id` | Integer | no |  | FK → genre_nodes.id ON DELETE CASCADE |  |
| `to_node_id` | Integer | no |  | FK → genre_nodes.id ON DELETE CASCADE |  |
| `type` | String(20) | no |  |  |  |
| `source` | String(50) | no |  |  |  |

**Indexes:**
- `ix_genre_edges_from_node_id`: `from_node_id`
- `ix_genre_edges_to_node_id`: `to_node_id`

**Unique constraints:**
- `from_node_id`, `to_node_id`, `type` (`uq_genre_edge`)

### `genre_mappings`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `raw_name` | String(255) | no | yes |  |  |
| `node_id` | Integer | yes |  | FK → genre_nodes.id ON DELETE SET NULL |  |

**Indexes:**
- `ix_genre_mappings_node_id`: `node_id`

## System

### `admin_audit_log`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `user_id` | Integer | yes |  | FK → users.id ON DELETE SET NULL |  |
| `action` | String(64) | no |  |  |  |
| `target_type` | String(64) | yes |  |  |  |
| `target_id` | Integer | yes |  |  |  |
| `details` | JSON | yes |  |  |  |
| `created_at` | DateTime(tz) | no |  |  |  |

**Indexes:**
- `ix_admin_audit_log_action`: `action`
- `ix_admin_audit_log_user_id`: `user_id`

### `crawl_logs`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `task_type` | String(64) | no |  |  |  |
| `target_id` | Integer | yes |  |  |  |
| `target_label` | String(500) | yes |  |  |  |
| `source` | String(64) | yes |  |  |  |
| `status` | String(20) | no |  |  | server_default='running', default='running' |
| `started_at` | DateTime(tz) | no |  |  |  |
| `finished_at` | DateTime(tz) | yes |  |  |  |
| `duration_ms` | Integer | yes |  |  |  |
| `stats` | JSON | yes |  |  |  |
| `error_message` | Text | yes |  |  |  |
| `celery_task_id` | String(255) | yes |  |  |  |

**Indexes:**
- `ix_crawl_logs_started_at`: `started_at`
- `ix_crawl_logs_task_type`: `task_type`
- `ix_crawl_logs_task_type_started_at`: `task_type`, `started_at`

### `metric_snapshots`

PK: `id`

| Column | Type | Nullable | Unique | FK | Default |
|--------|------|----------|--------|----|---------|
| `id` **PK** | Integer | no |  |  |  |
| `captured_at` | DateTime(tz) | no |  |  |  |
| `payload` | JSON | no |  |  |  |

**Indexes:**
- `ix_metric_snapshots_captured_at`: `captured_at`
