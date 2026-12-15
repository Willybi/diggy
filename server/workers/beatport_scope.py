"""Beatport search scope: skip release-watch tracks that are clearly not electronic.

The Deezer release watch (``check_followed_artists``) crawls every new release of
the derived artist cohort into the catalog, and the cohort also holds rap / pop /
rock / jazz artists. Those tracks then queue for a Beatport search they almost
never satisfy (measured prod 2026-12-15: ~39 % match on release-watch rows vs
~84 % on set/playlist rows; Electro/Dance ~73 %, Techno/House ~89 %, Trance ~95 %,
Rap/Pop/Rock/R&B 20-35 %, Jazz/Classical/Metal/Folk/Country < 15 %), and William
has little interest in them. Each not-found costs up to 4 Beatport API calls.

A catalog row is OUT of the Beatport scope when ALL of these hold:

1. it is known ONLY through the release watch: linked from ``artist_activity``
   and absent from ``set_tracks``, ``user_tracks``, ``radar_tracks`` and
   ``editorial_chart_entries`` (a track that shows up in a DJ set, a library, a
   followed playlist or a chart is always searched);
2. at least one of its albums has READ, NON-EMPTY Deezer genres
   (``albums.deezer_genres`` NULL = never read, ``[]`` = Deezer has none — both
   stay in scope: no evidence, no exclusion);
3. none of its albums carries a genre of :data:`ELECTRONIC_DEEZER_GENRES`.

Nothing is stamped: the predicate is evaluated at selection time, so a row whose
album genres get read later, or that later appears in a set, moves in or out on
its own. Switch: env ``BEATPORT_SKIP_NON_ELECTRONIC_RELEASES`` (default on, ``0``
= off), read at every call.
"""

import os

# Deezer album genre labels (French, as stored in ``albums.deezer_genres``) that
# keep a release-watch track in the Beatport scope. Measured Beatport match rates
# on release-watch rows (2026-12-15): Electro 73, Dance 73, Techno/House 89,
# Trance 95, Disco 86, Dub 85, Dubstep 100, Hard Rock 86 (Deezer tags some hard
# dance releases this way — kept on the numbers), Grime 48, Dancehall/Ragga 38,
# Chill Out/Trip-Hop/Lounge 35. Electro Pop/Electro Rock kept on its name.
ELECTRONIC_DEEZER_GENRES = (
    "Electro",
    "Dance",
    "Techno/House",
    "Trance",
    "Disco",
    "Dub",
    "Dubstep",
    "Chill Out/Trip-Hop/Lounge",
    "Electro Pop/Electro Rock",
    "Grime",
    "Dancehall/Ragga",
    "Hard Rock",
)


def skip_non_electronic_enabled() -> bool:
    """Env switch, read at every call (flip ``.env`` + recreate the worker)."""
    return os.environ.get("BEATPORT_SKIP_NON_ELECTRONIC_RELEASES", "1") != "0"


def beatport_out_of_scope():
    """SQL predicate on ``CatalogEntry``: True when the row is out of scope.

    Dialect-neutral (``array_any`` / ``array_is_empty`` compile on PostgreSQL
    and on the SQLite test harness).
    """
    from models import (
        Album,
        ArtistActivity,
        CatalogAlbum,
        CatalogEntry,
        EditorialChartEntry,
        RadarTrack,
        SetTrack,
        UserTrack,
    )
    from models.base import array_any, array_is_empty
    from sqlalchemy import and_, exists, literal, not_, or_, select
    from sqlalchemy.types import Text

    def _linked(model):
        return exists(select(1).where(model.catalog_id == CatalogEntry.id))

    def _album_genres(*predicates):
        return exists(
            select(1)
            .select_from(CatalogAlbum)
            .join(Album, Album.id == CatalogAlbum.album_id)
            .where(CatalogAlbum.catalog_id == CatalogEntry.id, *predicates)
        )

    has_electronic = or_(
        *(
            array_any(Album.deezer_genres, literal(g, type_=Text()))
            for g in ELECTRONIC_DEEZER_GENRES
        )
    )

    return and_(
        _linked(ArtistActivity),
        not_(_linked(SetTrack)),
        not_(_linked(UserTrack)),
        not_(_linked(RadarTrack)),
        not_(_linked(EditorialChartEntry)),
        _album_genres(not_(array_is_empty(Album.deezer_genres))),
        not_(_album_genres(has_electronic)),
    )
