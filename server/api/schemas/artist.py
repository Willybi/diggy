"""Artist schemas."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel

from .catalog import CatalogEntryOut
from .common import GenreRef


class ArtistAliasOut(BaseModel):
    id: int
    artist_id: int
    alias: str
    normalized_alias: str

    model_config = {"from_attributes": True}


class ArtistOut(BaseModel):
    id: int
    name: str
    normalized_name: str
    deezer_id: Optional[str] = None
    trackid_id: Optional[str] = None
    has_artwork: bool = False
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ArtistListOut(BaseModel):
    id: int
    name: str
    has_artwork: bool = False
    nb_catalog: int = 0
    nb_lib: int = 0
    nb_liked: int = 0
    following: bool = False
    genres: list[GenreRef] = []
    # C16 dominant canonical family (None = mixed / unclassified).
    genre_family: Optional[str] = None

    model_config = {"from_attributes": True}


class ArtistListItemOut(ArtistListOut):
    top_track_artworks: list[str] = []
    tracks_with_artwork: int = 0


class ArtistListResponse(BaseModel):
    items: list[ArtistListItemOut]
    total: int
    pillarCounts: dict[str, int] = {}
    # Admin link panel (no_deezer): the two toggle badges. active_count = the
    # actionable unlinked pool (shown by default); dormant_count = DORMANT unlinked
    # artists — abandoned (>= MAX search attempts) AND not splittable — browsable via
    # ?dormant=true, still tracked by the worker's long-term resurrection sweep. Both
    # 0 when not a no_deezer query.
    active_count: int = 0
    dormant_count: int = 0


class ArtistConnectionComponents(BaseModel):
    collabs: float = 0.0
    sets: float = 0.0
    playlists: float = 0.0
    style: float = 0.0


class ArtistConnectionOut(BaseModel):
    artist_id: int
    name: str
    has_artwork: bool = False
    genres: list[GenreRef] = []
    score: float
    components: ArtistConnectionComponents
    shared_tracks: int = 0
    shared_sets: int = 0
    shared_playlists: int = 0


class ArtistSetOut(BaseModel):
    set_id: int
    title: str
    played_date: Optional[datetime] = None
    role: Optional[str] = None
    has_artwork: bool = False
    total_tracks: int = 0
    identified_tracks: int = 0
    # Share of the set's DURATION that is identified, 0..1 (trackid/coverage.py);
    # None when unknown (YouTube / community tracklists).
    coverage: Optional[float] = None
    artists: list[str] = []
    duration_ms: Optional[int] = None

    model_config = {"from_attributes": True}


class ArtistDetailOut(ArtistOut):
    aliases: list[ArtistAliasOut] = []
    genres: list[GenreRef] = []
    catalog_tracks: list[CatalogEntryOut] = []
    sets: list[ArtistSetOut] = []
    stats: dict = {}
    following: bool = False
    # C16 dominant canonical family (None = mixed / unclassified).
    genre_family: Optional[str] = None
