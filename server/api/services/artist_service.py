"""
Artist service: list, detail, random track, Deezer linking, flag resolution,
Beatport reset/enrich.

Services raise LookupError (404) or ValueError (400/409), never HTTPException.
"""

import logging
from collections import defaultdict

import httpx
from sqlalchemy import (
    Integer,
    any_,
    bindparam,
    func,
    insert,
    literal,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.concurrency import run_in_threadpool

from services.catalog_service import catalog_visible, catalog_visible_sql
from services.genre_canonical_service import hides_other, not_other
from services.genre_service import (
    ALL_PILLARS,
    ensure_pillar_cache,
    genre_pillar,
)

logger = logging.getLogger(__name__)

# Deezer link-search abandonment threshold — MIRROR of
# workers.tasks.artists.ARTIST_MAX_SEARCH_ATTEMPTS (kept in sync by hand; the API
# must not import the workers package). After this many no-match searches an
# unlinked artist is "dormant": still tracked (the worker resurrects it every ~180
# days) but hidden from the admin link panel UNLESS its name is splittable.
_MAX_SEARCH_ATTEMPTS = 3


def _name_is_splittable(col):
    """Dialect-neutral SQL predicate: the name carries a multi-artist separator.

    An APPROXIMATE display heuristic (LIKE clauses, works on PG + the SQLite test
    harness) mirroring the frontend detectSeparator / backend split detection —
    punctuation separators plus the strong word separators. NOT the authoritative
    splitter: a false positive merely keeps a name visible in the panel (harmless).
    """
    lower = func.lower(col)
    return or_(
        col.like("%&%"),
        col.like("%/%"),
        col.like("%|%"),
        col.like("%;%"),
        col.like("%,%"),
        col.like("%+%"),
        lower.like("% feat %"),
        lower.like("% feat.%"),
        lower.like("% ft %"),
        lower.like("% ft.%"),
        lower.like("% vs %"),
        lower.like("% vs.%"),
        lower.like("% featuring %"),
        lower.like("% presents %"),
        lower.like("% pres %"),
        lower.like("% pres.%"),
        # "with" collaborations, incl. the parenthesised "w"/"w." shorthand
        # ("Freddie McGregor (w The Sound Dimension)"): route to the split lane
        # (a flag button in the panel) rather than treating the whole string as
        # one linkable artist.
        lower.like("% with %"),
        lower.like("%(w %"),
        lower.like("%(w.%"),
    )


def _big_id_filter(col, ids, dialect_name: str):
    """``col IN ids`` without hitting asyncpg's 32767 bind-parameter cap.

    On PostgreSQL the whole id set binds as ONE array parameter
    (``col = ANY($1::int[])``); on SQLite (test harness) a plain ``IN`` — that
    DBAPI has no such cap and no ``ANY(array)``. Only for id sets materialized
    in Python by construction (e.g. the family filter, whose pillar is computed
    Python-side); a filter derivable in SQL should stay a SELECT subquery
    instead (see the "bind-param cap" comments above). ``sorted`` for a
    deterministic parameter value; an empty set stays empty on both paths
    (``ANY('{}')`` / empty ``IN``).
    """
    if dialect_name == "postgresql":
        return col == any_(
            bindparam(None, value=sorted(ids), type_=ARRAY(Integer), unique=True)
        )
    return col.in_(ids)


def _name_is_remix_noise(col):
    """Dialect-neutral SQL predicate: the name is a remix TITLE, not an artist.

    A parser sometimes captures a track title as an artist ("Free Bitch (Sinjin
    Hawke Remix)", "DJLUDOREMIX"). Substring test on a lowercased copy (parity with
    ``workers.artist_names.is_remix_noise``) so the glued form is caught too. Used
    ONLY to hide such rows from the "link an artist" panel — nothing is deleted.
    """
    return func.lower(col).like("%remix%")


async def _ensure_alias(db: AsyncSession, artist_id: int, alias_name: str) -> None:
    """Create an ArtistAlias if it doesn't exist yet (by normalized_alias)."""
    from models import ArtistAlias
    from utils import normalize

    norm = normalize(alias_name)
    if not norm:
        return
    existing = await db.execute(
        select(ArtistAlias).where(ArtistAlias.normalized_alias == norm)
    )
    if existing.scalar_one_or_none():
        return
    db.add(ArtistAlias(artist_id=artist_id, alias=alias_name, normalized_alias=norm))


async def _fanout_source_links(db, model, other_name, source_id, token_ids):
    """Fan a source artist's association rows out to the split tokens.

    ``model`` is a composite-PK association table (``CatalogArtist`` /
    ``SetArtist``) keyed on ``(other_name, artist_id)``. Every link the source
    holds is copied to each token that does not already hold it — conflict-aware
    on the composite PK, preserving ``role`` / ``position``. The source's own
    rows are NOT touched here (they are removed by the DB ON DELETE CASCADE when
    the combined row is deleted); this is a pure fan-out, so a token keeps a
    catalog/set link even after the shared source row is gone. No-op when the
    source holds no links of this kind.
    """
    other_col = getattr(model, other_name)
    source_links = (
        await db.execute(
            select(other_col, model.role, model.position).where(
                model.artist_id == source_id
            )
        )
    ).all()
    if not source_links:
        return
    existing_pairs = {
        (row[0], row[1])
        for row in (
            await db.execute(
                select(other_col, model.artist_id).where(
                    model.artist_id.in_(token_ids)
                )
            )
        ).all()
    }
    new_rows = []
    for other_id, role, position in source_links:
        for token_id in token_ids:
            if (other_id, token_id) in existing_pairs:
                continue
            existing_pairs.add((other_id, token_id))
            new_rows.append(
                {
                    other_name: other_id,
                    "artist_id": token_id,
                    "role": role,
                    "position": position,
                }
            )
    if new_rows:
        await db.execute(insert(model), new_rows)


async def list_artists(
    db: AsyncSession,
    user_id: int | None,
    sort: str,
    family: str | None,
    q: str | None,
    no_deezer: bool,
    ids: str | None,
    limit: int,
    offset: int,
    followed: bool = False,
    genre: str | None = None,
    dormant: bool = False,
    genre_family: list[str] | None = None,
    include_other: bool = True,
) -> dict:
    """Artist listing. C16: ``genre_family`` filters on the artist's dominant
    canonical family (``artists.genre_family``) and ``include_other=False`` (the
    public route default) hides the « mostly Autre » artists — never a mixed /
    unclassified one (NULL). Both drive the rows, ``total`` AND ``pillarCounts``.
    The admin link panel (``no_deezer``) never applies the default « Autre »
    exclusion (admin work list, not a discovery list); an explicit
    ``genre_family`` still filters it."""
    from models import (
        Artist,
        ArtistFlag,
        CatalogArtist,
        CatalogEntry,
        FollowedArtist,
        SetArtist,
        UserRadarState,
        UserTrack,
    )

    await ensure_pillar_cache(db)
    empty = {"items": [], "total": 0, "pillarCounts": {p: 0 for p in ALL_PILLARS}}

    # A guest follows nothing → the "Suivis" filter is always empty for them.
    if followed and user_id is None:
        return empty

    lib_sub = (
        select(UserTrack.catalog_id)
        .where(UserTrack.user_id == user_id)
        .subquery()
    )
    # nb_catalog counts only the tracks the viewer can SEE — the same number as
    # get_detail's "True total count" (masked tracks excluded, a guest sees the
    # non-hidden shared rows only). Equivalent to catalog_visible(user_id), but
    # its user_track EXISTS is expressed through the lib_sub LEFT JOIN already
    # present here: no correlated subquery per row on this all-artists aggregate
    # (the listing query already saturated /dev/shm in prod). A library track is
    # always visible to its holder, so nb_lib is unchanged.
    if user_id is None:
        stats_visible = catalog_visible(None)
    else:
        stats_visible = or_(
            catalog_visible(None),
            CatalogEntry.owner_id == user_id,
            lib_sub.c.catalog_id.isnot(None),
        )
    stats_sub = (
        select(
            CatalogArtist.artist_id,
            func.count(func.distinct(CatalogArtist.catalog_id)).label("nb_catalog"),
            func.count(func.distinct(lib_sub.c.catalog_id)).label("nb_lib"),
        )
        .join(CatalogEntry, CatalogEntry.id == CatalogArtist.catalog_id)
        .outerjoin(lib_sub, CatalogArtist.catalog_id == lib_sub.c.catalog_id)
        .where(stats_visible)
        .group_by(CatalogArtist.artist_id)
        .subquery()
    )
    liked_sub = (
        select(
            CatalogArtist.artist_id,
            func.count(func.distinct(UserRadarState.catalog_id)).label("nb_liked"),
        )
        .join(UserRadarState, UserRadarState.catalog_id == CatalogArtist.catalog_id)
        .where(UserRadarState.status == "added", UserRadarState.user_id == user_id)
        .group_by(CatalogArtist.artist_id)
        .subquery()
    )

    nb_catalog_col = func.coalesce(stats_sub.c.nb_catalog, 0)
    nb_lib_col = func.coalesce(stats_sub.c.nb_lib, 0)
    nb_liked_col = func.coalesce(liked_sub.c.nb_liked, 0)

    # following: does the current user follow the artist. Resolved as a LEFT JOIN
    # on the user's followed rows — NEVER an IN-list of artist ids (the artist
    # table exceeds asyncpg's 32767 bind-param cap; same reason as the genre note
    # below). Guests get a constant False and no join.
    if user_id is not None:
        followed_select = select(FollowedArtist.artist_id).where(
            FollowedArtist.user_id == user_id
        )
        followed_sub = followed_select.subquery()
        following_col = (followed_sub.c.artist_id.isnot(None)).label("following")
    else:
        followed_sub = None
        following_col = literal(False).label("following")

    base_query = (
        select(
            Artist.id,
            Artist.name,
            Artist.has_artwork,
            nb_catalog_col.label("nb_catalog"),
            nb_lib_col.label("nb_lib"),
            nb_liked_col.label("nb_liked"),
            following_col,
            Artist.genre_family,
        )
        .outerjoin(stats_sub, Artist.id == stats_sub.c.artist_id)
        .outerjoin(liked_sub, Artist.id == liked_sub.c.artist_id)
    )
    if followed_sub is not None:
        base_query = base_query.outerjoin(
            followed_sub, Artist.id == followed_sub.c.artist_id
        )

    # Reversible masking: a hidden artist never appears in the listing — rows,
    # total, pillar counts AND the admin active/dormant counters below. Direct
    # access by id (get_detail) stays possible, deliberately.
    not_hidden = Artist.hidden_reason.is_(None)
    base_query = base_query.where(not_hidden)
    id_filter_query = select(Artist.id).where(not_hidden)
    # C16 dominant canonical family (rows + total + pillar counts).
    if genre_family:
        family_match = Artist.genre_family.in_(genre_family)
        base_query = base_query.where(family_match)
        id_filter_query = id_filter_query.where(family_match)
    if not no_deezer and hides_other(genre_family, include_other):
        family_ok = not_other(Artist.genre_family)
        base_query = base_query.where(family_ok)
        id_filter_query = id_filter_query.where(family_ok)
    if ids:
        id_list = [int(i) for i in ids.split(",") if i.strip().isdigit()]
        if not id_list:
            return empty
        base_query = base_query.where(Artist.id.in_(id_list))
        id_filter_query = id_filter_query.where(Artist.id.in_(id_list))
    if q:
        from utils import space_insensitive_ilike

        # X4.f/X4.h: match a space-insensitive "compact" form ON TOP OF the plain
        # ILIKE so an artist whose Deezer name is spaced out letter-by-letter
        # ("t e s t p r e s s") is found by its collapsed spelling ("testpress").
        # Additive OR — never regresses the existing filter. A functional,
        # non-sargable predicate is acceptable (the filter is already `%...%`).
        name_match = space_insensitive_ilike(q, Artist.name)
        base_query = base_query.where(name_match)
        id_filter_query = id_filter_query.where(name_match)
    dormant_count = 0
    active_count = 0
    if no_deezer:
        # Only unlinked artists still ATTACHED to something (catalog or set).
        # Fully orphaned rows (residue of splits/merges/re-imports whose links
        # were dropped) are dead data: linking them to Deezer improves nothing,
        # and they used to pile up in the admin panel (303 rows, all orphans,
        # measured 2026-08-03).
        attached = or_(
            select(CatalogArtist.artist_id)
            .where(CatalogArtist.artist_id == Artist.id)
            .exists(),
            select(SetArtist.artist_id)
            .where(SetArtist.artist_id == Artist.id)
            .exists(),
        )
        # Hide DORMANT dead-ends: an artist searched to abandonment (>= MAX attempts,
        # no match) that ALSO has no separator to split ("Raoul Konan" — a clean name
        # simply not on Deezer) is not actionable here — nothing to link, nothing to
        # split. It stays tracked (the worker resurrects it every ~180 days) but is
        # dropped from the panel. Splittable names and still-searching ones remain.
        splittable = _name_is_splittable(Artist.name)
        actionable = or_(
            Artist.deezer_search_attempts < _MAX_SEARCH_ATTEMPTS,
            Artist.deezer_search_attempts.is_(None),
            splittable,
        )
        # A multi-artist string handled by the "Flags artistes" queue is a SPLIT
        # candidate, not a link candidate — drop it from this panel. Both a PENDING
        # flag (still queued) and a VALIDATED one (already split; a still-attached
        # combined row is a re-import artifact, not something to Deezer-link) count.
        # Only a SKIPPED flag (admin decided it is NOT a multi-artist string) returns
        # the name to the panel as a genuine link candidate. Non-flagged splittables
        # stay visible (with their flag button) until routed.
        not_flagged = ~(
            select(ArtistFlag.id)
            .where(
                ArtistFlag.raw_artist_string == Artist.name,
                ArtistFlag.status.in_(["pending", "validated"]),
            )
            .exists()
        )
        # Hide remix TITLES mistaken for artists (not real, not linkable).
        not_remix = ~_name_is_remix_noise(Artist.name)
        # Two mutually-exclusive views of the unlinked-attached pool, toggled in the
        # admin panel. ACTIVE = still worth a human/worker action (searching or
        # splittable). DORMANT = abandoned by the auto-search (>= MAX attempts) AND
        # unsplittable — nothing left to do here but confirm absence ("✗ Deezer");
        # tracked by the worker's long-term resurrection sweep. Both counts are
        # returned (global, q-independent) so the toggle shows both badges.
        active_conds = (
            Artist.deezer_id.is_(None),
            attached,
            actionable,
            not_flagged,
            not_remix,
        )
        dormant_conds = (
            Artist.deezer_id.is_(None),
            attached,
            Artist.deezer_search_attempts >= _MAX_SEARCH_ATTEMPTS,
            ~splittable,
        )
        view_conds = dormant_conds if dormant else active_conds
        base_query = base_query.where(*view_conds)
        id_filter_query = id_filter_query.where(*view_conds)
        active_count = (
            await db.execute(
                select(func.count())
                .select_from(Artist)
                .where(not_hidden, *active_conds)
            )
        ).scalar() or 0
        dormant_count = (
            await db.execute(
                select(func.count())
                .select_from(Artist)
                .where(not_hidden, *dormant_conds)
            )
        ).scalar() or 0
    if followed and user_id is not None:
        # Restrict to the user's followed artists via the SELECT subquery (not a
        # materialized id list — bind-param cap). Drives both the rows and the
        # id_filter_query (genres/pillars/total).
        base_query = base_query.where(Artist.id.in_(followed_select))
        id_filter_query = id_filter_query.where(Artist.id.in_(followed_select))
    if genre:
        # D8: keep artists with >=1 VISIBLE catalog track carrying the raw genre
        # name (presence, NOT the 20%-thresholded chips — an artist with a single
        # track of the style still counts). Semi-join via SELECT subquery (never a
        # materialized id list — bind-param cap). catalog_visible gates the tracks
        # (C3); the derived genre chips stay viewer-agnostic, so a rare private
        # track could match without showing its chip — accepted (catalog ~all shared).
        genre_artist_ids = (
            select(CatalogArtist.artist_id)
            .join(CatalogEntry, CatalogEntry.id == CatalogArtist.catalog_id)
            .where(CatalogEntry.genres.any(genre), catalog_visible(user_id))
        )
        base_query = base_query.where(Artist.id.in_(genre_artist_ids))
        id_filter_query = id_filter_query.where(Artist.id.in_(genre_artist_ids))

    all_ids_result = await db.execute(id_filter_query)
    all_artist_ids = [r[0] for r in all_ids_result.all()]
    if not all_artist_ids:
        return empty

    # Genres per artist via catalog_artists.
    # Filter through the id_filter_query SUBQUERY, not the materialized
    # all_artist_ids list: asyncpg caps bind parameters at 32767 and the full
    # artist set now exceeds that (a plain IN-list of ~30k ids raises
    # InterfaceError "the number of query arguments cannot exceed 32767").
    genre_col = func.unnest(CatalogEntry.genres).label("genre")
    genre_result = await db.execute(
        select(CatalogArtist.artist_id, genre_col, func.count().label("cnt"))
        .join(CatalogEntry, CatalogEntry.id == CatalogArtist.catalog_id)
        .where(
            func.coalesce(func.array_length(CatalogEntry.genres, 1), 0) > 0,
            CatalogArtist.artist_id.in_(id_filter_query),
        )
        .group_by(CatalogArtist.artist_id, genre_col)
    )
    genre_by_artist: dict[int, dict[str, int]] = defaultdict(dict)
    total_genre_by_artist: dict[int, int] = defaultdict(int)
    for row in genre_result.all():
        genre_by_artist[row.artist_id][row.genre] = row.cnt
        total_genre_by_artist[row.artist_id] += row.cnt

    def _artist_genres(artist_id: int) -> list[str]:
        gc = genre_by_artist.get(artist_id, {})
        tot = total_genre_by_artist.get(artist_id, 0)
        threshold = max(1, int(tot * 0.2))
        return sorted([g for g, c in gc.items() if c >= threshold], key=lambda g: -gc[g])

    def _artist_pillar_key(artist_id: int) -> str:
        genres = _artist_genres(artist_id)
        return genre_pillar(genres[0])[0] if genres else "autres"

    pillar_counts: dict[str, int] = {p: 0 for p in ALL_PILLARS}
    pillar_by_id: dict[int, str] = {}
    for aid in all_artist_ids:
        pil = _artist_pillar_key(aid)
        pillar_by_id[aid] = pil
        pillar_counts[pil] += 1

    if family and family in ALL_PILLARS:
        filtered_ids = {aid for aid, pil in pillar_by_id.items() if pil == family}
        # This id set is materialized by construction (the pillar is computed
        # in Python from the dominant genre), so unlike the filters above it
        # cannot become a SQL subquery. A plain IN of the full set blew
        # asyncpg's 32767 bind-param cap (~30k+ ids → InterfaceError,
        # DIGGY-APP-Q); bind it as one array param on PG instead.
        base_query = base_query.where(
            _big_id_filter(Artist.id, filtered_ids, db.get_bind().dialect.name)
        )

    # Artist.id is the final tiebreaker on EVERY branch: without a total order,
    # ex-aequo rows (very common — many artists share a track count) can be
    # reordered between two LIMIT/OFFSET pages, which surfaced/skipped rows and
    # returned the same artist twice in the infinite scroll.
    if sort == "catalog":
        base_query = base_query.order_by(nb_catalog_col.desc(), Artist.id)
    elif sort == "lib":
        base_query = base_query.order_by(nb_lib_col.desc(), nb_catalog_col.desc(), Artist.id)
    elif sort == "liked":
        base_query = base_query.order_by(nb_liked_col.desc(), nb_catalog_col.desc(), Artist.id)
    elif sort == "disliked":
        base_query = base_query.order_by(func.lower(Artist.name), Artist.id)
    elif sort == "alpha":
        base_query = base_query.order_by(func.lower(Artist.name), Artist.id)

    count_result = await db.execute(select(func.count()).select_from(base_query.subquery()))
    total = count_result.scalar()

    result = await db.execute(base_query.offset(offset).limit(limit))
    rows = result.all()

    page_ids = [row.id for row in rows]
    artworks_map: dict[int, list[str]] = {aid: [] for aid in page_ids}
    artwork_count_map: dict[int, int] = {aid: 0 for aid in page_ids}
    if page_ids:
        try:
            aw_result = await db.execute(
                text(f"""
                WITH matched AS (
                    SELECT ca.artist_id, c.id AS catalog_id,
                           ROW_NUMBER() OVER (PARTITION BY ca.artist_id ORDER BY c.id DESC) AS rn
                    FROM catalog_artists ca
                    JOIN catalog c ON c.id = ca.catalog_id
                    WHERE ca.artist_id = ANY(:ids)
                      AND c.has_artwork = true
                      AND {catalog_visible_sql(user_id)}
                )
                SELECT artist_id,
                       COUNT(*)::int AS total_with_artwork,
                       ARRAY_AGG(catalog_id ORDER BY rn) FILTER (WHERE rn <= 4) AS top_ids
                FROM matched
                GROUP BY artist_id
            """),
                {
                    "ids": page_ids,
                    **({"viewer_id": user_id} if user_id is not None else {}),
                },
            )
            for r in aw_result.fetchall():
                artwork_count_map[r.artist_id] = r.total_with_artwork
                artworks_map[r.artist_id] = [
                    f"/storage/catalog-artworks/{cid}.jpg" for cid in (r.top_ids or [])
                ]
        except Exception:
            await db.rollback()

    items = []
    for row in rows:
        items.append(
            {
                "id": row.id,
                "name": row.name,
                "has_artwork": row.has_artwork,
                "nb_catalog": row.nb_catalog,
                "nb_lib": row.nb_lib,
                "nb_liked": row.nb_liked,
                "following": bool(row.following),
                "genre_family": row.genre_family,
                "genres": [
                    {"name": g, "pillar": genre_pillar(g)[0], "depth": genre_pillar(g)[1]}
                    for g in _artist_genres(row.id)
                ],
                "top_track_artworks": artworks_map.get(row.id, []),
                "tracks_with_artwork": artwork_count_map.get(row.id, 0),
            }
        )

    return {
        "items": items,
        "total": total,
        "pillarCounts": pillar_counts,
        "active_count": active_count,
        "dormant_count": dormant_count,
    }


async def get_detail(
    db: AsyncSession, artist_id: int, user_id: int | None = None
) -> dict:
    import json

    from models import (
        Artist,
        CatalogArtist,
        CatalogEntry,
        DJSet,
        SetArtist,
        SetTrack,
        UserTrack,
    )
    from schemas import (
        ArtistAliasOut,
        ArtistDetailOut,
        ArtistSetOut,
        CatalogEntryOut,
        GenreRef,
    )
    from trackid.reliability import set_reliable

    await ensure_pillar_cache(db)

    result = await db.execute(
        select(Artist).options(selectinload(Artist.aliases)).where(Artist.id == artist_id)
    )
    artist = result.scalar_one_or_none()
    if not artist:
        raise LookupError("Artist not found")

    # Scope the library subquery to THIS viewer (same pattern as list_artists):
    # without it the outerjoin unions every user's user_tracks, leaking another
    # user's private Rekordbox rb_bpm/rb_key/rb_mytags (served as
    # bpm_source='rekordbox') and their library membership, and duplicating a
    # track held by 2+ users. Guests (user_id is None → no matching row) get
    # in_lib=False everywhere and fall back to catalog values.
    lib_sub = (
        select(
            UserTrack.catalog_id,
            UserTrack.rb_mytags.label("tags"),
            UserTrack.rb_bpm.label("bpm"),
            UserTrack.rb_key.label("key"),
        )
        .where(UserTrack.user_id == user_id)
        .subquery()
    )

    cat_result = await db.execute(
        select(
            CatalogEntry,
            lib_sub.c.catalog_id.label("lib_cid"),
            lib_sub.c.tags.label("lib_tags"),
            lib_sub.c.bpm.label("lib_bpm"),
            lib_sub.c.key.label("lib_key"),
        )
        .join(CatalogArtist, CatalogArtist.catalog_id == CatalogEntry.id)
        .outerjoin(lib_sub, CatalogEntry.id == lib_sub.c.catalog_id)
        .where(CatalogArtist.artist_id == artist_id, catalog_visible(user_id))
        .order_by(lib_sub.c.catalog_id.desc().nulls_last(), CatalogEntry.title)
        .limit(200)
    )
    cat_rows = cat_result.all()

    # True total count (may exceed limit) — scoped to visible rows for consistency
    total_count_result = await db.execute(
        select(func.count())
        .select_from(CatalogArtist)
        .join(CatalogEntry, CatalogEntry.id == CatalogArtist.catalog_id)
        .where(CatalogArtist.artist_id == artist_id, catalog_visible(user_id))
    )
    nb_catalog_total = total_count_result.scalar() or len(cat_rows)

    catalog_tracks = []
    nb_lib = 0
    for row in cat_rows:
        entry = row[0]
        is_in_lib = row[1] is not None
        lib_tags = row[2]
        lib_bpm = row[3]
        lib_key = row[4]

        if is_in_lib:
            nb_lib += 1

        lib_style = None
        if lib_tags:
            try:
                tags = json.loads(lib_tags) if isinstance(lib_tags, str) else lib_tags
                lib_style = tags[0] if tags else None
            except Exception:
                pass

        catalog_tracks.append(
            CatalogEntryOut(
                id=entry.id,
                title=entry.title,
                artist=entry.artist,
                isrc=entry.isrc,
                bpm=lib_bpm if lib_bpm else entry.bpm,
                key=lib_key if lib_key else entry.key,
                # A coalesced Rekordbox bpm is 'rekordbox'; otherwise the catalog
                # provenance (may be 'analysis' → front flags "estimé").
                bpm_source="rekordbox" if lib_bpm else entry.bpm_source,
                duration_ms=entry.duration_ms,
                genres=[
                    GenreRef(name=g, pillar=genre_pillar(g)[0], depth=genre_pillar(g)[1])
                    for g in (entry.genres or [])
                ],
                release_date=entry.release_date,
                has_artwork=entry.has_artwork,
                has_preview=entry.has_preview,
                beatport_id=entry.beatport_id,
                created_at=entry.created_at,
                in_lib=is_in_lib,
                style=lib_style,
            )
        )

    sets_result = await db.execute(
        select(
            DJSet.id,
            DJSet.title,
            DJSet.played_date,
            DJSet.has_artwork,
            SetArtist.role,
            func.count(SetTrack.id).label("total_tracks"),
            func.count(SetTrack.catalog_id)
            .filter(SetTrack.is_id.is_(False))
            .label("identified_tracks"),
            DJSet.duration_ms,
            DJSet.time_hit_rate,
        )
        .join(DJSet, DJSet.id == SetArtist.set_id)
        .outerjoin(SetTrack, SetTrack.set_id == DJSet.id)
        # C8: exclude unreliable TrackID sets (adds to roots-only). nb_sets below
        # is len(sets), so the stat follows this filter automatically.
        .where(
            SetArtist.artist_id == artist_id,
            DJSet.parent_set_id.is_(None),
            set_reliable(),
        )
        .group_by(
            DJSet.id,
            DJSet.title,
            DJSet.played_date,
            DJSet.has_artwork,
            SetArtist.role,
            DJSet.duration_ms,
            DJSet.time_hit_rate,
        )
        .order_by(DJSet.played_date.desc().nulls_last())
    )
    set_rows = sets_result.all()

    # All artists of every collected set (not just the page artist), ordered by
    # SetArtist.position, for the SetCard grid. Separate query on the same
    # session — awaited sequentially, never asyncio.gather (project pitfall).
    set_ids = [r[0] for r in set_rows]
    artists_by_set: dict[int, list[str]] = defaultdict(list)
    if set_ids:
        set_artists_result = await db.execute(
            select(SetArtist.set_id, Artist.name)
            .join(Artist, Artist.id == SetArtist.artist_id)
            .where(SetArtist.set_id.in_(set_ids))
            .order_by(SetArtist.position.asc().nulls_last())
        )
        for s_id, name in set_artists_result.all():
            artists_by_set[s_id].append(name)

    sets = [
        ArtistSetOut(
            set_id=r[0],
            title=r[1],
            played_date=r[2],
            has_artwork=r[3],
            role=r[4],
            total_tracks=r[5],
            identified_tracks=r[6],
            duration_ms=r[7],
            coverage=r[8],
            artists=artists_by_set.get(r[0], []),
        )
        for r in set_rows
    ]

    from services import following_service

    following = await following_service.is_following(db, user_id, artist_id)

    genre_counts: dict[str, int] = {}
    for row in cat_rows:
        for g in row[0].genres or []:
            genre_counts[g] = genre_counts.get(g, 0) + 1
    total = len(cat_rows)
    threshold = max(1, int(total * 0.2))
    computed_genres = sorted([g for g, c in genre_counts.items() if c >= threshold])

    return ArtistDetailOut(
        id=artist.id,
        name=artist.name,
        normalized_name=artist.normalized_name,
        deezer_id=artist.deezer_id,
        trackid_id=artist.trackid_id,
        has_artwork=artist.has_artwork,
        created_at=artist.created_at,
        aliases=[ArtistAliasOut.model_validate(a) for a in artist.aliases],
        genres=[
            GenreRef(name=g, pillar=genre_pillar(g)[0], depth=genre_pillar(g)[1])
            for g in computed_genres
        ],
        catalog_tracks=catalog_tracks,
        sets=sets,
        stats={
            "nb_catalog": nb_catalog_total,
            "nb_lib": nb_lib,
            "nb_sets": len(sets),
        },
        following=following,
        genre_family=artist.genre_family,
    )


async def random_track(
    db: AsyncSession, artist_id: int, exclude_id: int | None, user_id: int | None = None
) -> dict:
    result = await db.execute(
        text(f"""
        SELECT c.id, c.title, c.artist, c.bpm, c.key FROM catalog c
        JOIN catalog_artists ca ON ca.catalog_id = c.id
        WHERE ca.artist_id = :artist_id
          AND c.has_preview = true
          AND {catalog_visible_sql(user_id)}
          AND (:has_exclude = false OR c.id != :exclude_id)
        ORDER BY random()
        LIMIT 1
    """),
        {
            "artist_id": artist_id,
            "has_exclude": exclude_id is not None,
            "exclude_id": exclude_id or 0,
            **({"viewer_id": user_id} if user_id is not None else {}),
        },
    )
    row = result.fetchone()
    if not row:
        raise LookupError("No previewable track for this artist")
    return {
        "catalog_id": row.id,
        "title": row.title,
        "artist": row.artist,
        "bpm": row.bpm,
        "key": row.key,
    }


async def link_to_deezer(
    db: AsyncSession, artist_id: int, deezer_id: str
) -> dict:
    """Manually link a deezer_id to an artist (fetch name + artwork, merge if duplicate)."""
    from models import Artist, CatalogArtist, SetArtist
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import update as sa_update
    from utils import normalize

    from services.image_service import BUCKET_ARTIST, ImageService

    result = await db.execute(select(Artist).where(Artist.id == artist_id))
    artist = result.scalar_one_or_none()
    if not artist:
        raise LookupError("Artist not found")

    # Unlink
    if not deezer_id:
        artist.deezer_id = None
        await db.commit()
        await db.refresh(artist)
        return {"id": artist.id, "name": artist.name, "deezer_id": None, "has_artwork": artist.has_artwork, "merged": False}

    # Fetch Deezer data
    deezer_name = None
    pic_url = None
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"https://api.deezer.com/artist/{deezer_id}")
            data = resp.json()
        deezer_name = data.get("name")
        pic_url = data.get("picture_xl") or data.get("picture_big") or data.get("picture")
    except Exception:
        logger.warning(
            "Deezer fetch failed while linking artist %s to deezer_id %s",
            artist_id,
            deezer_id,
            exc_info=True,
        )

    # Check if another artist already owns this deezer_id → merge
    existing_result = await db.execute(
        select(Artist).where(Artist.deezer_id == deezer_id, Artist.id != artist_id)
    )
    canonical = existing_result.scalar_one_or_none()

    if canonical:
        old_name = artist.name
        if normalize(old_name) != normalize(canonical.name):
            await _ensure_alias(db, canonical.id, old_name)
        conflict_sets = await db.execute(
            select(SetArtist.set_id).where(SetArtist.artist_id == canonical.id)
        )
        conflict_set_ids = {r[0] for r in conflict_sets.all()}
        if conflict_set_ids:
            await db.execute(
                sa_delete(SetArtist).where(
                    SetArtist.artist_id == artist_id,
                    SetArtist.set_id.in_(conflict_set_ids),
                )
            )
        await db.execute(
            sa_update(SetArtist)
            .where(SetArtist.artist_id == artist_id)
            .values(artist_id=canonical.id)
            .execution_options(synchronize_session=False)
        )
        # Reassign catalog links the same way. catalog_artists.artist_id is a PK
        # column, so leaving rows behind makes the ORM try to NULL it out on
        # db.delete(artist) → AssertionError (500). Drop rows for catalogs the
        # canonical already links, then move the rest.
        conflict_catalogs = await db.execute(
            select(CatalogArtist.catalog_id).where(
                CatalogArtist.artist_id == canonical.id
            )
        )
        conflict_catalog_ids = {r[0] for r in conflict_catalogs.all()}
        if conflict_catalog_ids:
            await db.execute(
                sa_delete(CatalogArtist).where(
                    CatalogArtist.artist_id == artist_id,
                    CatalogArtist.catalog_id.in_(conflict_catalog_ids),
                )
            )
        await db.execute(
            sa_update(CatalogArtist)
            .where(CatalogArtist.artist_id == artist_id)
            .values(artist_id=canonical.id)
            .execution_options(synchronize_session=False)
        )
        await db.delete(artist)
        await db.flush()
        if pic_url and not canonical.has_artwork:
            if await run_in_threadpool(
                ImageService.upload_from_url,
                pic_url,
                BUCKET_ARTIST,
                f"{canonical.id}.jpg",
            ):
                canonical.has_artwork = True
        await db.commit()
        await db.refresh(canonical)
        return {
            "id": canonical.id,
            "name": canonical.name,
            "deezer_id": canonical.deezer_id,
            "has_artwork": canonical.has_artwork,
            "merged": True,
            "merged_id": artist_id,
            "merged_name": old_name,
        }

    # No duplicate — update this artist
    old_name = artist.name
    artist.deezer_id = deezer_id
    if deezer_name and normalize(deezer_name) != normalize(old_name):
        await _ensure_alias(db, artist.id, old_name)
        artist.name = deezer_name

    if pic_url:
        try:
            if await run_in_threadpool(
                ImageService.upload_from_url, pic_url, BUCKET_ARTIST, f"{artist.id}.jpg"
            ):
                artist.has_artwork = True
        except Exception:
            pass

    await db.commit()
    await db.refresh(artist)
    return {
        "id": artist.id,
        "name": artist.name,
        "deezer_id": artist.deezer_id,
        "has_artwork": artist.has_artwork,
        "merged": False,
    }


async def resolve_flag(db: AsyncSession, flag_id: int, action: str) -> object:
    """Resolve an artist flag (split/keep/skip). Returns the ArtistFlag ORM object."""
    from datetime import datetime, timezone

    from models import Artist, ArtistFlag, CatalogArtist, CatalogEntry, SetArtist
    from utils import normalize

    result = await db.execute(select(ArtistFlag).where(ArtistFlag.id == flag_id))
    flag = result.scalar_one_or_none()
    if not flag:
        raise LookupError("Flag not found")
    if flag.status != "pending":
        raise ValueError("Flag already resolved")

    if action == "skip":
        flag.status = "skipped"
        flag.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(flag)
        return flag

    from trackid.importer import get_or_create_artist

    names_to_create = flag.tokens if action == "split" else [flag.raw_artist_string]
    deezer_map = flag.deezer_ids or {}

    created_ids = []
    for name in names_to_create:
        artist = await get_or_create_artist(db, name)
        wanted = deezer_map.get(name)
        if wanted and not artist.deezer_id:
            # Ne pas réclamer un deezer_id déjà détenu par un autre artiste
            # (jumeau accent/Unicode) : l'autoflush de l'itération suivante
            # lèverait une UniqueViolation sur uq_artists_deezer_id. On préfère
            # laisser l'artiste sans id (invariant #4) — E1 relinkera plus tard.
            holder = (
                await db.execute(
                    select(Artist.id).where(Artist.deezer_id == str(wanted))
                )
            ).scalar_one_or_none()
            if holder is None:
                artist.deezer_id = str(wanted)
        created_ids.append(artist.id)

    flag.status = "validated"
    flag.resolved_artist_ids = created_ids
    flag.updated_at = datetime.now(timezone.utc)

    cat_entries = await db.execute(
        select(CatalogEntry.id).where(CatalogEntry.artist == flag.raw_artist_string)
    )
    for (cat_id,) in cat_entries.all():
        for pos, artist_id in enumerate(created_ids):
            existing_link = await db.execute(
                select(CatalogArtist).where(
                    CatalogArtist.catalog_id == cat_id,
                    CatalogArtist.artist_id == artist_id,
                )
            )
            if not existing_link.scalar_one_or_none():
                db.add(
                    CatalogArtist(
                        catalog_id=cat_id,
                        artist_id=artist_id,
                        role="primary",
                        position=pos,
                    )
                )

    # N2.a — On a manual split, dispose of the original combined row (e.g.
    # "A | B", deezer_id NULL). Left in place it reappears in the admin
    # "artists without deezer_id" list on every refresh. Fan the combined row's
    # REAL catalog AND set links out to every token (robust against the
    # casing/spacing differences the exact-string relink above misses), then
    # delete it. Fanning out the set_artists links too (L5) is what stops the
    # orphan tokens: a source linked ONLY via sets — the common case, since set
    # titles feed link_set_artists — used to lose those links to the ON DELETE
    # CASCADE, leaving deezer-linked tokens with 0 catalog / 0 set. Its own
    # catalog_artists / set_artists rows are removed by the cascade AFTER the
    # copy; passive_deletes="all" makes db.delete crash-proof — no PK blank-out
    # (see models/artist.py).
    if action == "split":
        combined = (
            await db.execute(
                select(Artist).where(
                    Artist.normalized_name == normalize(flag.raw_artist_string)
                )
            )
        ).scalar_one_or_none()
        # Never delete a row that is itself one of the tokens we just created.
        if combined is not None and combined.id not in created_ids:
            await _fanout_source_links(
                db, CatalogArtist, "catalog_id", combined.id, created_ids
            )
            await _fanout_source_links(
                db, SetArtist, "set_id", combined.id, created_ids
            )
            await db.delete(combined)
            await db.flush()

    await db.commit()
    await db.refresh(flag)
    return flag


async def enrich_single_beatport(
    db: AsyncSession, catalog_id: int, force_genre: bool = False
) -> dict:
    """Enrich a single catalog entry via Beatport (sync, ~3s)."""
    from beatport.client import BeatportClient
    from beatport.enrich import enrich_from_beatport
    from models import CatalogEntry

    entry = (
        await db.execute(select(CatalogEntry).where(CatalogEntry.id == catalog_id))
    ).scalar_one_or_none()
    if not entry:
        raise LookupError("Track not found")

    client = BeatportClient()
    bp_track = None

    # BeatportClient calls the API synchronously (requests + a 1.5s rate-limit
    # sleep, token refresh possible): keep it off the event loop.
    if entry.isrc:
        # title/artist only break ties when the ISRC maps to several tracks.
        bp_track = await run_in_threadpool(
            client.search_track_by_isrc, entry.isrc, entry.title, entry.artist
        )
    if not bp_track and entry.title:
        bp_track = await run_in_threadpool(
            client.search_track_validated, entry.title, entry.artist
        )

    if not bp_track:
        if force_genre and entry.genres:
            entry.genres = []
            await db.commit()
        return {"status": "not_found", "catalog_id": catalog_id, "genres": entry.genres}

    if force_genre:
        entry.genres = []

    # C16 — no sync session on this path: load the genre taxonomy beforehand so
    # the canonical Beatport genre is written too (cached per process).
    from workers.genre_taxonomy import load_taxonomy_map

    taxonomy = await db.run_sync(load_taxonomy_map)
    changed = enrich_from_beatport(entry, bp_track, taxonomy=taxonomy)
    if force_genre or changed:
        await db.commit()

    return {
        "status": "enriched" if changed else "unchanged",
        "catalog_id": catalog_id,
        "bpm": entry.bpm,
        "key": entry.key,
        "label": entry.label,
        "genres": entry.genres or [],
        "beatport_id": entry.beatport_id,
    }
