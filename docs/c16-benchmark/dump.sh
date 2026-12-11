#!/bin/bash
q() { # name sql
  echo "COPY ($2) TO STDOUT WITH CSV HEADER" | ssh diggy-vps "cd /root/diggy && docker compose exec -T postgres sh -c 'psql -q -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" | gzip -1'" > sig/$1.csv.gz
  echo "$1 $(stat -c%s sig/$1.csv.gz)"
}
q catalog "SELECT id, title, bpm, bpm_source, key, duration_ms, release_date, label, isrc, genres, (beatport_id ~ '^[0-9]+\$') AS has_bp, (deezer_id IS NOT NULL AND deezer_id<>'NOT_FOUND') AS has_dz, created_at::date AS created FROM catalog WHERE hidden_reason IS NULL"
q catalog_artists "SELECT catalog_id, artist_id, role, position FROM catalog_artists"
q catalog_albums "SELECT catalog_id, album_id FROM catalog_albums"
q albums "SELECT id, label, record_type, release_date, artist_id FROM albums"
q set_tracks "SELECT set_id, catalog_id, position FROM set_tracks WHERE catalog_id IS NOT NULL"
q sets "SELECT id, parent_set_id, source, unreliable, channel_canonical, styles, tracklist_source FROM sets"
q set_artists "SELECT set_id, artist_id, role FROM set_artists"
q radar_tracks "SELECT watched_entity_id, catalog_id FROM radar_tracks WHERE catalog_id IS NOT NULL"
q watched_entities "SELECT id, source, title, owner FROM watched_entities"
q embedded "SELECT catalog_id FROM track_embeddings"
