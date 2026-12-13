"""Models package — re-exports all models for backward compatibility."""

from database import Base  # noqa: F401

from .admin import AdminAuditLog, CrawlLog  # noqa: F401
from .album import Album, AlbumType, CatalogAlbum  # noqa: F401
from .artist import (  # noqa: F401
    Artist,
    ArtistActivity,
    ArtistAlias,
    ArtistCohort,
    ArtistFlag,
    FollowedArtist,
)
from .base import NullableStringArray, StringArray  # noqa: F401
from .catalog import (  # noqa: F401
    CatalogArtist,
    CatalogEntry,
    UserTrack,
    bpm_analysis_candidate_filter,
)
from .channel import Channel, ChannelLinkProposal  # noqa: F401
from .collection import (  # noqa: F401
    CollectionFolder,
    CollectionItem,
    UserCollection,
)
from .embedding import (  # noqa: F401
    EMBEDDING_DIM,
    MODEL_NAME,
    MODEL_VERSION,
    TrackEmbedding,
)
from .genre import GenreEdge, GenreMapping, GenreNode, GenreTaxonomy  # noqa: F401
from .monitoring import MetricSnapshot  # noqa: F401
from .opinion import UserOpinion  # noqa: F401
from .radar import (  # noqa: F401
    EditorialChartEntry,
    PlaylistCandidate,
    RadarTrack,
    RadarTrend,
    UserFollow,
    UserRadarState,
    WatchedEntity,
)
from .sets import (  # noqa: F401
    DJSet,
    SetArtist,
    SetFlag,
    SetFlagStatus,
    SetFlagType,
    SetTrack,
    UserSetFollow,
)
from .trackid_index import TrackIdIndex  # noqa: F401
from .user import User  # noqa: F401
