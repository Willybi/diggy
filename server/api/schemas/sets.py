"""DJ set schemas."""

from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel

from .common import ArtistRef, TopGenreOut


class SetListItemOut(BaseModel):
    id: int
    title: str
    source: str
    source_url: Optional[str] = None
    played_date: Optional[date] = None
    duration_ms: Optional[int] = None
    has_artwork: bool = False
    total_tracks: int = 0
    identified_tracks: int = 0
    # Share of the set's DURATION that is identified, 0..1 (trackid/coverage.py);
    # None when unknown (YouTube / community tracklists).
    coverage: Optional[float] = None
    artists: list[ArtistRef] = []
    top_genres: list[TopGenreOut] = []
    # C13.a TrackID set signals surfaced in the UI (source channel + genre signal).
    channel: Optional[str] = None
    styles: list[str] = []
    # C13.e derived metadata: canonical channel (drives the ?channel= filter) +
    # event date parsed from the title (the UI prefers it over played_date).
    channel_canonical: Optional[str] = None
    event_date: Optional[date] = None
    # C16 dominant canonical family (None = mixed / unclassified).
    genre_family: Optional[str] = None

    model_config = {"from_attributes": True}


class SetListResponse(BaseModel):
    total: int
    items: list[SetListItemOut]


class SetTrackOut(BaseModel):
    id: int
    set_id: int
    catalog_id: Optional[int] = None
    position: int
    timecode_ms: Optional[int] = None
    raw_title: Optional[str] = None
    raw_artist: Optional[str] = None
    is_id: bool = False

    model_config = {"from_attributes": True}


class SetArtistOut(BaseModel):
    set_id: int
    artist_id: int
    role: Optional[str] = None
    position: Optional[int] = None

    model_config = {"from_attributes": True}


class DJSetOut(BaseModel):
    id: int
    external_id: Optional[str] = None
    source: str
    source_url: Optional[str] = None
    title: str
    played_date: Optional[date] = None
    duration_ms: Optional[int] = None
    has_artwork: bool = False
    created_at: Optional[datetime] = None
    last_crawled_at: Optional[datetime] = None
    total_tracks: int = 0
    identified_tracks: int = 0
    # Share of the set's DURATION that is identified, 0..1 (trackid/coverage.py);
    # None when unknown (YouTube / community tracklists).
    coverage: Optional[float] = None
    # C13.a TrackID set signals surfaced in the UI (inherited by DJSetDetailOut).
    channel: Optional[str] = None
    styles: list[str] = []
    # C13.e derived metadata (inherited by DJSetDetailOut).
    channel_canonical: Optional[str] = None
    event_date: Optional[date] = None
    # C16 dominant canonical family (None = mixed / unclassified).
    genre_family: Optional[str] = None

    model_config = {"from_attributes": True}


class DJSetList(BaseModel):
    total: int
    items: list[DJSetOut]


class SetTrackDetailOut(SetTrackOut):
    catalog_title: Optional[str] = None
    catalog_artist: Optional[str] = None
    catalog_artists: list[ArtistRef] = []
    bpm: Optional[float] = None
    key: Optional[str] = None
    bpm_source: Optional[str] = None
    duration_ms: Optional[int] = None
    has_artwork: bool = False
    in_lib: bool = False
    has_preview: bool = False
    # D12: Beatport embed fallback when the row has no Deezer preview.
    beatport_id: Optional[str] = None


class SetArtistDetailOut(BaseModel):
    artist_id: int
    artist_name: str = ""
    has_artwork: bool = False
    role: Optional[str] = None
    position: Optional[int] = None

    model_config = {"from_attributes": True}


class DJSetDetailOut(DJSetOut):
    # Every link of the set: its own plus its direct children's (YouTube first).
    source_urls: list[str] = []
    artists: list[SetArtistDetailOut] = []
    tracklist: list[SetTrackDetailOut] = []
    top_genres: list[TopGenreOut] = []
    # C14.c: NULL = TrackID/historical tracklist, 'community' = YouTube one.
    tracklist_source: Optional[str] = None


class SimilarSetOut(BaseModel):
    """One set close to a seed set, aggregated from the C2 track engine.

    ``score`` is the normalized proximity in (0, 1] (max = 1.0); the frontend may
    surface it or not (Design latitude)."""

    id: int
    title: str
    source: str
    played_date: Optional[date] = None
    duration_ms: Optional[int] = None
    has_artwork: bool = False
    total_tracks: int = 0
    identified_tracks: int = 0
    # Share of the set's DURATION that is identified, 0..1 (trackid/coverage.py);
    # None when unknown (YouTube / community tracklists).
    coverage: Optional[float] = None
    artists: list[str] = []
    score: float


class SetFlagOut(BaseModel):
    id: int
    set_id_a: int
    set_id_b: Optional[int] = None
    flag_type: str
    confidence: Optional[float] = None
    signals: Optional[dict] = None
    status: str
    created_at: datetime
    title_a: str = ""
    title_b: Optional[str] = None
    # C13.e: event dates parsed from each set's title — the disambiguator shown
    # next to the titles in the admin (a divergent pair is not a duplicate).
    event_date_a: Optional[date] = None
    event_date_b: Optional[date] = None
    # Per-set context of a pair flag (None on a group flag): lets the admin decide
    # a pair with no shared track, e.g. a YouTube set against a TrackID set.
    channel_a: Optional[str] = None
    channel_b: Optional[str] = None
    duration_ms_a: Optional[int] = None
    duration_ms_b: Optional[int] = None
    source_url_a: Optional[str] = None
    source_url_b: Optional[str] = None
    played_date_a: Optional[date] = None
    played_date_b: Optional[date] = None
    source_a: Optional[str] = None
    source_b: Optional[str] = None
    group_key: Optional[str] = None
    member_set_ids: Optional[list[int]] = None
    member_titles: list[str] = []
    # Aligned with member_titles / member_set_ids for a group flag.
    member_event_dates: list[Optional[date]] = []

    model_config = {"from_attributes": True}


class SetFlagListResponse(BaseModel):
    total: int
    items: list[SetFlagOut]


class SetFlagAttachResponse(BaseModel):
    ok: bool
    parent_id: int


class SetImportIn(BaseModel):
    url: str | None = None
    slug: str | None = None


class TrackIDSearchResult(BaseModel):
    trackid_id: int
    slug: str
    title: str
    channel: str | None = None
    artwork_url: str | None = None
    track_count: int = 0
    duration: str | None = None
    created_on: str | None = None
    already_imported: bool = False


class SetImportResponse(BaseModel):
    id: int
    title: str
