"""Watchlist (watched playlists) schemas."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from .common import ArtistRef, TopGenreOut  # noqa: F401  (re-exported for compat)


class WatchedEntityIn(BaseModel):
    external_id: str = Field(..., max_length=64)
    source: str = Field(..., max_length=50)
    description: Optional[str] = Field(None, max_length=2000)


class WatchedEntityOut(BaseModel):
    id: int
    external_id: str
    source: str
    title: Optional[str]
    description: Optional[str]
    created_at: Optional[datetime]
    last_crawled_at: Optional[datetime]
    has_artwork: bool = False
    track_count: Optional[int] = None
    owner: Optional[str] = None
    current_task_id: Optional[str] = None

    model_config = {"from_attributes": True}


class WatchedEntityBrowseOut(WatchedEntityOut):
    followed: bool = False
    last_changed_at: Optional[datetime] = None
    top_genres: list[TopGenreOut] = []
    # C16 dominant canonical family, computed on the fly (None = mixed / unclassified).
    genre_family: Optional[str] = None


class PlaylistTrackOut(BaseModel):
    catalog_id: int
    title: str
    artist: Optional[str] = None
    artists: list[ArtistRef] = []
    bpm: Optional[float] = None
    key: Optional[str] = None
    bpm_source: Optional[str] = None
    duration_ms: Optional[int] = None
    has_artwork: bool = False
    has_preview: bool = False
    in_lib: bool = False
    detected_at: Optional[datetime] = None
    # D12: Beatport embed fallback when the row has no Deezer preview.
    beatport_id: Optional[str] = None

    model_config = {"from_attributes": True}


class TopArtistOut(BaseModel):
    """An artist appearing across the playlist's detected tracks, with its count."""

    id: int
    name: str
    has_artwork: bool = False
    count: int


class WatchedEntityDetailOut(WatchedEntityOut):
    followed: bool = False
    tracks: list[PlaylistTrackOut] = []
    top_artists: list[TopArtistOut] = []
    top_genres: list[TopGenreOut] = []


class WatchlistBrowseResponse(BaseModel):
    total: int
    items: list[WatchedEntityBrowseOut]


class CrawlQueuedResponse(BaseModel):
    status: str = "crawl_queued"
    playlist_id: int


class CrawlStatusResponse(BaseModel):
    status: str | None = None


class FetchArtworkResponse(BaseModel):
    ok: bool = True
    has_artwork: bool
