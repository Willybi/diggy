"""Admin schemas."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class ArtistFlagOut(BaseModel):
    id: int
    raw_artist_string: str
    reason: str
    tokens: list[str]
    deezer_ids: dict
    status: str
    resolved_artist_ids: list[int] | None = None
    created_at: datetime | None = None

    model_config = {"from_attributes": True}


class ArtistFlagListResponse(BaseModel):
    total: int
    items: list[ArtistFlagOut]


class SyncQueued(BaseModel):
    status: str
    task_id: str


class SyncStatus(BaseModel):
    status: str
    result: dict | None = None
    error: str | None = None


class ResolveIn(BaseModel):
    action: Literal["split", "keep", "skip"]


class ArtistDeezerIn(BaseModel):
    deezer_id: str


class FlagManualIn(BaseModel):
    raw_artist_string: str
    tokens: list[str]
    reason: str = "manual"


class SetArtistIn(BaseModel):
    artist_id: int
    role: str = "dj"


class DeezerArtistHit(BaseModel):
    deezer_id: str
    name: str
    picture: str | None = None
    nb_fan: int | None = None


class LinkDeezerResponse(BaseModel):
    id: int
    name: str
    deezer_id: str | None = None
    has_artwork: bool = False
    merged: bool = False
    merged_id: int | None = None
    merged_name: str | None = None


class NoDeezerResponse(BaseModel):
    id: int
    name: str


class SetArtistAddResponse(BaseModel):
    set_id: int
    artist_id: int
    role: str


class EnrichBeatportResponse(BaseModel):
    status: str
    catalog_id: int
    bpm: float | None = None
    key: str | None = None
    label: str | None = None
    genres: list[str] = []
    beatport_id: str | None = None


class UnclassifiedCountResponse(BaseModel):
    count: int


class DeezerGenreLookupResponse(BaseModel):
    status: str
    genres: list[str] = []
    applied: bool | None = None


class FetchPlaylistArtworksResponse(BaseModel):
    fetched: int
    failed: int
    total: int


class CrawlLogItem(BaseModel):
    id: int
    task_type: str
    target_id: int | None = None
    target_label: str | None = None
    source: str | None = None
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    stats: dict | None = None
    error_message: str | None = None
    celery_task_id: str | None = None


class CrawlLogsResponse(BaseModel):
    items: list[CrawlLogItem]
    total: int
    page: int
    per_page: int


# ── Audit log (GET /admin/audit-log) ──


class AuditLogOut(BaseModel):
    id: int
    user_id: int | None = None
    user_email: str | None = None
    action: str
    target_type: str | None = None
    target_id: int | None = None
    details: dict | None = None
    created_at: datetime


class AuditLogResponse(BaseModel):
    total: int
    items: list[AuditLogOut]


# ── Monitoring (GET /admin/monitoring) ──


class BacklogSnapshotItem(BaseModel):
    captured_at: str
    # Free-form dict keyed by domain (enrich/artists/sets/catalog).
    payload: dict


class ThroughputItem(BaseModel):
    day: str
    task_type: str
    source: str | None = None
    runs: int
    errors: int
    # E3 L3 — runs recorded "degraded" (finished, but mostly failing or aborted
    # by a run-wide stop), counted apart from errors. Default for old cached
    # series bodies that predate the key.
    degraded: int = 0
    enriched: int
    not_found: int
    merged: int
    hit_rate: float | None = None
    duration_ms_avg: int | None = None
    duration_ms_max: int | None = None


class LastRunItem(BaseModel):
    task_type: str
    source: str | None = None
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None


class MonitoringStatus(BaseModel):
    last_runs: list[LastRunItem]
    latest_snapshot: BacklogSnapshotItem | None = None
    # True when the hourly sampler (snapshot_backlogs) has gone silent — no
    # snapshot at all, or the latest older than SNAPSHOT_STALE_AFTER (2 h).
    snapshot_stale: bool = False
    snapshot_age_seconds: int | None = None


class IntegrityCounters(BaseModel):
    # Artist-integrity counters (X4 non-regression tracking). Since L3 they are
    # read from the latest snapshot payload (computed hourly by
    # snapshot_backlogs), not recomputed per display.
    artist_divergence: int
    missing_m2m_link: int


class BeatportHealthWindow(BaseModel):
    runs: int
    total: int
    enriched: int
    not_found: int
    errors: int
    aborted_runs: int
    degraded_runs: int


class BeatportHealth(BaseModel):
    # E3 L3 — beatport.auth status() (ISO dates, never a secret); None when it
    # could not be read.
    auth: dict | None = None
    # API calls counted today (UTC); None when Redis is unavailable.
    calls_today: int | None = None
    daily_cap: int
    last_24h: BeatportHealthWindow
    # enriched / total over the finished drain runs of the last 7 days.
    match_rate_7d: float | None = None


class MonitoringResponse(BaseModel):
    # L3 split: the instant status only — the time-series moved to
    # GET /admin/monitoring/series (MonitoringSeriesResponse). integrity is None
    # until a post-L1-deploy snapshot carries the key.
    status: MonitoringStatus
    integrity: IntegrityCounters | None = None
    beatport_health: BeatportHealth | None = None


class MonitoringSeriesResponse(BaseModel):
    backlog_series: list[BacklogSnapshotItem]
    throughput_series: list[ThroughputItem]


# ── Backlog dashboard (GET /admin/backlog) ──


class EnrichBacklog(BaseModel):
    pending: int
    total_missing: int
    abandoned: int


class ArtistsBacklog(BaseModel):
    to_link: int
    no_artwork: int


class SetsBacklog(BaseModel):
    recrawl: int
    flags_pending: int


class ArtistFlagsBacklog(BaseModel):
    pending: int


class GenresBacklog(BaseModel):
    unclassified: int
    mappings_unmapped: int


class CatalogBacklog(BaseModel):
    bpm_missing: int


class CrawlBacklog(BaseModel):
    playlists_due: int
    dlq: int | None = None


class PlaylistsBacklog(BaseModel):
    candidates_pending: int


class ChannelsBacklog(BaseModel):
    proposals_pending: int


class BacklogResponse(BaseModel):
    captured_at: str | None = None
    beatport: EnrichBacklog
    deezer: EnrichBacklog
    artists: ArtistsBacklog
    sets: SetsBacklog
    artist_flags: ArtistFlagsBacklog
    genres: GenresBacklog
    catalog: CatalogBacklog
    crawl: CrawlBacklog
    playlists: PlaylistsBacklog
    channels: ChannelsBacklog


# ---------- Dead-letter queue ----------


class DlqEntryOut(BaseModel):
    """One dead-letter entry, as written by the Celery task_failure handler.
    An unparsable element carries only ``raw`` (the stored string)."""

    task_id: str | None = None
    task_name: str | None = None
    args: list | None = None
    kwargs: dict | None = None
    exception: str | None = None
    failed_at: str | None = None
    raw: str | None = None


class DlqResponse(BaseModel):
    # False when Redis is unreachable (fail-open: total None, items empty).
    available: bool
    total: int | None = None
    items: list[DlqEntryOut]


class DlqClearedOut(BaseModel):
    cleared: int
