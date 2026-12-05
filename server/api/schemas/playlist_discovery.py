"""Auto-discovered playlist curation admin schemas (C15.0, L5)."""

from datetime import datetime

from pydantic import BaseModel


class PlaylistCandidateOut(BaseModel):
    id: int
    # 'deezer' | 'tidal' (plain String, no enum).
    source: str
    external_id: str
    title: str | None = None
    owner: str | None = None
    track_count: int | None = None
    fans: int | None = None
    # 'candidate' | 'dismissed' | 'accepted' (plain String, no enum).
    state: str
    score: float | None = None
    signals: dict | None = None
    first_seen_at: datetime | None = None
    last_evaluated_at: datetime | None = None
    decided_at: datetime | None = None


class PlaylistCandidateListOut(BaseModel):
    total: int
    items: list[PlaylistCandidateOut]


class DiscoveredPlaylistOut(BaseModel):
    """A ``watched_entities`` row as seen by the discovery curation (auto-followed
    or retired)."""

    id: int
    source: str
    external_id: str
    title: str | None = None
    owner: str | None = None
    track_count: int | None = None
    # 'manual' | 'auto'.
    origin: str
    # False = retired (kept, never crawled again).
    watched: bool
    signals: dict | None = None
    last_crawled_at: datetime | None = None


class DiscoveredPlaylistListOut(BaseModel):
    total: int
    items: list[DiscoveredPlaylistOut]


class PlaylistDismissedOut(BaseModel):
    """The « Écartés » view: dismissed candidates + retired playlists."""

    candidates: list[PlaylistCandidateOut]
    retired: list[DiscoveredPlaylistOut]


class PlaylistAcceptOut(BaseModel):
    """Result of accepting a candidate: the followed playlist id + the candidate
    (now ``accepted``). The first crawl is queued best-effort by the router."""

    playlist_id: int
    candidate: PlaylistCandidateOut
