# Re-export all tasks for Celery autodiscover
from workers.tasks.artists import (
    backfill_multi_artists,
    check_followed_artists,
    fetch_artist_artworks,
    link_artists_deezer,
    link_set_artists,
    sync_artists,
)
from workers.tasks.bpm import analyze_bpm_previews
from workers.tasks.catalog import (
    enrich_catalog,
    enrich_catalog_beatport,
    refresh_beatport_token,
)
from workers.tasks.channels import autolink_official_channels
from workers.tasks.charts import ingest_beatport_charts
from workers.tasks.cohort import recompute_artist_cohort
from workers.tasks.genres import (
    classify_new_genres,
    finalize_reclassify,
    reclassify_all_genres,
    reclassify_genres_chunk,
    reclassify_genres_error,
    recompute_genre_families,
)
from workers.tasks.import_rb import import_rekordbox_xml
from workers.tasks.monitoring import snapshot_backlogs
from workers.tasks.playlists import discover_playlists
from workers.tasks.radar import crawl_radar, crawl_single_playlist
from workers.tasks.recommendations import precompute_recommendations
from workers.tasks.sets import (
    backfill_trackid_sets,
    crawl_trackid_latest,
    recrawl_incomplete_sets,
    resolve_set_tracks,
)
from workers.tasks.trends import compute_trends
from workers.tasks.youtube import backfill_youtube_channel, crawl_youtube_channels
from workers.tasks.yt_tracklists import (
    fetch_youtube_tracklists,
    match_community_tracklists,
)

__all__ = [
    "crawl_radar",
    "crawl_single_playlist",
    "enrich_catalog",
    "enrich_catalog_beatport",
    "refresh_beatport_token",
    "analyze_bpm_previews",
    "resolve_set_tracks",
    "recrawl_incomplete_sets",
    "crawl_trackid_latest",
    "backfill_trackid_sets",
    "sync_artists",
    "fetch_artist_artworks",
    "link_artists_deezer",
    "link_set_artists",
    "reclassify_genres_chunk",
    "reclassify_all_genres",
    "finalize_reclassify",
    "classify_new_genres",
    "reclassify_genres_error",
    "recompute_genre_families",
    "compute_trends",
    "import_rekordbox_xml",
    "backfill_multi_artists",
    "check_followed_artists",
    "recompute_artist_cohort",
    "autolink_official_channels",
    "snapshot_backlogs",
    "precompute_recommendations",
    "crawl_youtube_channels",
    "backfill_youtube_channel",
    "fetch_youtube_tracklists",
    "match_community_tracklists",
    "discover_playlists",
    "ingest_beatport_charts",
]
