"""Track similarity engine — 4-segment scoring (C2.b + C2.c + C2.d)."""

from __future__ import annotations

import asyncio
import heapq
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import date
from typing import NamedTuple

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SimilarityConfig:
    # BPM
    BPM_MAX_DIFF: float = 15.0
    HALF_DOUBLE_PENALTY: float = 0.9
    BPM_PREFILTER_WINDOW: float = 16.0
    BPM_FACTOR_FLOOR: float = 0.3
    # Era / Label
    ERA_MAX_DIFF: int = 9
    LABEL_MIN_TRACKS: int = 3
    # Segment caps (pts)
    CAP_SETS: float = 3.0
    CAP_PLAYLISTS: float = 2.0
    CAP_STYLE: float = 2.0
    CAP_CONTEXT: float = 1.0
    SCORE_TOTAL_CAP: float = 8.0
    # Asymptotic k (calibrated)
    K_SETS: float = 2.0
    K_PLAYLISTS: float = 0.8
    # Context weights
    W_LABEL: float = 0.6
    W_ERA: float = 0.4
    # Result filter
    TOP_N: int = 20
    SCORE_FLOOR: float = 0.10


CFG = SimilarityConfig()

# Album de-dup (L4): the similarity result keeps at most one track per album, so
# the scorer must over-provision its winners — otherwise a run where several of
# the top ``top_n`` tracks share an album would return fewer than ``top_n`` rows.
# We fetch ``top_n * ALBUM_DEDUP_OVERPROVISION`` winners, drop same-album
# duplicates, then truncate to ``top_n``. A tracks-with-no-album run is never
# de-duped, so the factor only matters when albums repeat in the top region.
ALBUM_DEDUP_OVERPROVISION = 5

# ---------------------------------------------------------------------------
# Camelot helpers
# ---------------------------------------------------------------------------

_CAMELOT_RE = re.compile(r"^(\d{1,2})([ABab])$")


def parse_camelot(key_str: str | None) -> tuple[int, str] | None:
    if not key_str:
        return None
    m = _CAMELOT_RE.match(key_str.strip())
    if not m:
        return None
    num = int(m.group(1))
    if num < 1 or num > 12:
        return None
    return (num, m.group(2).upper())


def _camelot_distance(n1: int, n2: int) -> int:
    d = abs(n1 - n2)
    return min(d, 12 - d)


# ---------------------------------------------------------------------------
# Similarity functions (pure, return [0, 1]) — kept for tests & backwards compat
# ---------------------------------------------------------------------------

def sim_bpm(a: float, b: float) -> float:
    def _score(diff: float) -> float:
        return max(0.0, 1.0 - diff / CFG.BPM_MAX_DIFF)

    direct = _score(abs(a - b))
    half = _score(abs(a - b / 2)) * CFG.HALF_DOUBLE_PENALTY
    double = _score(abs(a - b * 2)) * CFG.HALF_DOUBLE_PENALTY
    return max(direct, half, double)


def sim_key(a: str, b: str) -> float:
    pa = parse_camelot(a)
    pb = parse_camelot(b)
    if pa is None or pb is None:
        return 0.0
    n1, l1 = pa
    n2, l2 = pb
    dist = _camelot_distance(n1, n2)
    same_letter = l1 == l2

    if dist == 0 and same_letter:
        return 1.0
    if dist == 0 and not same_letter:
        return 0.9  # relative major/minor
    if dist == 1 and same_letter:
        return 0.8  # neighbor
    if dist == 2 and same_letter:
        return 0.5  # energy boost
    if dist == 1 and not same_letter:
        return 0.4  # diagonal
    return 0.0


def sim_genre(
    a_nodes: dict[int, float],
    b_nodes: dict[int, float],
) -> float:
    if not a_nodes or not b_nodes:
        return 0.0
    all_keys = a_nodes.keys() | b_nodes.keys()
    numerator = sum(min(a_nodes.get(k, 0.0), b_nodes.get(k, 0.0)) for k in all_keys)
    denominator = sum(max(a_nodes.get(k, 0.0), b_nodes.get(k, 0.0)) for k in all_keys)
    if denominator == 0:
        return 0.0
    return numerator / denominator


def sim_label(a: str, b: str) -> float:
    return 1.0 if a.strip().lower() == b.strip().lower() else 0.0


def sim_era(a: date, b: date) -> float:
    diff = abs(a.year - b.year)
    if diff <= 1:
        return 1.0
    return max(0.0, 1.0 - (diff - 1) / CFG.ERA_MAX_DIFF)


def sim_cooc(a_items: frozenset[int], b_items: frozenset[int]) -> float:
    """Jaccard sur ensembles d'IDs (playlists ou sets)."""
    if not a_items or not b_items:
        return 0.0
    inter = len(a_items & b_items)
    union = len(a_items | b_items)
    return inter / union if union > 0 else 0.0


# ---------------------------------------------------------------------------
# New scoring functions (C2.d — 4-segment additive)
# ---------------------------------------------------------------------------

def bpm_factor(a: float, b: float) -> float:
    """BPM alignment factor in [BPM_FACTOR_FLOOR, 1.0]."""
    def _raw(x: float, y: float) -> float:
        return max(0.0, 1.0 - abs(x - y) / CFG.BPM_MAX_DIFF)
    raw = max(
        _raw(a, b),
        _raw(a, b / 2.0) * CFG.HALF_DOUBLE_PENALTY,
        _raw(a, b * 2.0) * CFG.HALF_DOUBLE_PENALTY,
    )
    return CFG.BPM_FACTOR_FLOOR + (1.0 - CFG.BPM_FACTOR_FLOOR) * raw


def score_style(genre_jac: float, bpm_fac: float) -> float:
    return genre_jac * bpm_fac * CFG.CAP_STYLE


def score_context(label_sim: float, era_sim_val: float) -> float:
    return CFG.CAP_CONTEXT * (CFG.W_LABEL * label_sim + CFG.W_ERA * era_sim_val)


def score_cooc(n: int, k: float, cap: float) -> float:
    """Asymptotic scoring: cap * (1 - e^(-k*n))."""
    if n <= 0:
        return 0.0
    return cap * (1.0 - math.exp(-k * n))


# ---------------------------------------------------------------------------
# Genre resolution helpers
# ---------------------------------------------------------------------------

def _expand_genre_nodes(
    raw_genres: list[str],
    name_to_node: dict[str, int],
    parent_map: dict[int, set[int]],
) -> dict[int, float]:
    """Resolve raw genre strings to weighted node set (direct=1.0, parents=0.5)."""
    nodes: dict[int, float] = {}
    for g in raw_genres:
        nid = name_to_node.get(g)
        if nid is None:
            continue
        nodes[nid] = 1.0
        for pid in parent_map.get(nid, set()):
            if pid not in nodes:
                nodes[pid] = 0.5
    return nodes


async def _load_genre_context(
    db: AsyncSession,
) -> tuple[dict[str, int], dict[int, set[int]]]:
    from models import GenreEdge, GenreMapping

    # raw_name -> node_id
    rows = (await db.execute(select(GenreMapping.raw_name, GenreMapping.node_id))).all()
    name_to_node = {r[0]: r[1] for r in rows if r[1] is not None}

    # node_id -> set of parent node_ids (edge type='parent', from=child, to=parent)
    edge_rows = (
        await db.execute(
            select(GenreEdge.from_node_id, GenreEdge.to_node_id).where(
                GenreEdge.type == "parent"
            )
        )
    ).all()
    parent_map: dict[int, set[int]] = {}
    for child_id, parent_id in edge_rows:
        parent_map.setdefault(child_id, set()).add(parent_id)

    return name_to_node, parent_map


async def _load_label_counts(db: AsyncSession) -> dict[str, int]:
    from models import CatalogEntry

    rows = (
        await db.execute(
            select(
                func.lower(func.trim(CatalogEntry.label)),
                func.count(),
            )
            .where(CatalogEntry.label.isnot(None))
            .group_by(func.lower(func.trim(CatalogEntry.label)))
        )
    ).all()
    return {r[0]: r[1] for r in rows}


async def _load_playlist_map(db: AsyncSession) -> dict[int, frozenset[int]]:
    """catalog_id -> frozenset[watched_entity_id] pour les tracks actives."""
    from models import RadarTrack

    rows = (
        await db.execute(
            select(RadarTrack.catalog_id, RadarTrack.watched_entity_id).where(
                RadarTrack.catalog_id.isnot(None),
                RadarTrack.removed_at.is_(None),
            )
        )
    ).all()
    result: dict[int, set[int]] = {}
    for catalog_id, entity_id in rows:
        result.setdefault(catalog_id, set()).add(entity_id)
    return {k: frozenset(v) for k, v in result.items()}


async def _load_set_map(db: AsyncSession) -> dict[int, frozenset[int]]:
    """catalog_id -> frozenset[set_id], ROOT sets only.

    Only root sets (``parent_set_id IS NULL``) enter the co-occurrence map. A
    virtual parent carries the merged tracklist of its children, so counting the
    parent AND its children would count the SAME logical set 2-3× and inflate the
    co-occurrence weight — same "roots only" rule as trend scoring.

    C8: unreliable TrackID sets are also dropped (``set_reliable()``) so a
    low-trust set never contributes to proximity scoring.
    """
    from models import DJSet, SetTrack
    from trackid.reliability import set_reliable

    rows = (
        await db.execute(
            select(SetTrack.catalog_id, SetTrack.set_id)
            .join(DJSet, DJSet.id == SetTrack.set_id)
            .where(
                SetTrack.catalog_id.isnot(None),
                DJSet.parent_set_id.is_(None),
                set_reliable(),
            )
        )
    ).all()
    result: dict[int, set[int]] = {}
    for catalog_id, set_id in rows:
        result.setdefault(catalog_id, set()).add(set_id)
    return {k: frozenset(v) for k, v in result.items()}


async def _load_album_map(db: AsyncSession) -> dict[int, int]:
    """catalog_id -> ONE representative album_id (L4 album de-dup).

    ``catalog_albums`` is M2M (a track can belong to several albums), so each
    track is collapsed to a single representative album with a DETERMINISTIC
    choice (the smallest ``album_id``) — enough to spot "same album" between two
    candidates in the similarity / reco output. Tracks with no album are simply
    absent from the map (looked up with ``.get`` → None → never de-duped).
    """
    from models import CatalogAlbum

    rows = (
        await db.execute(
            select(
                CatalogAlbum.catalog_id,
                func.min(CatalogAlbum.album_id),
            ).group_by(CatalogAlbum.catalog_id)
        )
    ).all()
    return {catalog_id: album_id for catalog_id, album_id in rows}


# ---------------------------------------------------------------------------
# Shared context (pre-loaded maps, reusable across seeds)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SimilarityContext:
    """Seed-agnostic maps loaded once and reused across many similarity seeds.

    Carries the 5 full-table loads (genre resolution, label counts, playlist and
    set co-occurrence maps, and the catalog→album map) so scoring a batch of
    seeds pays the loading cost once.

    ``set_inverted`` / ``playlist_inverted`` are the INVERSE of ``set_map`` /
    ``playlist_map`` (set_id → catalog_ids, playlist_id → catalog_ids), built from
    the forward maps with no extra DB round-trip. They back the C9.c co-occurrence
    retrieval (:func:`cooc_candidate_ids`).
    """
    name_to_node: dict[str, int]
    parent_map: dict[int, set[int]]
    label_counts: dict[str, int]
    playlist_map: dict[int, frozenset[int]]
    set_map: dict[int, frozenset[int]]
    album_map: dict[int, int]
    set_inverted: dict[int, frozenset[int]]
    playlist_inverted: dict[int, frozenset[int]]


# In-process cache for the seed-agnostic context. The 4 maps are user- AND
# seed-independent (they change only when the nightly jobs mutate catalog / sets
# / playlists / genres), yet load_similarity_context was rebuilt on EVERY request
# — 4 sequential full-table scans, the dominant cost of the reco cold path and
# the C2 "similar tracks" endpoint once the catalog passed ~60k rows. Cache the
# built context with a TTL so both consumers reuse it. Reset between tests via
# reset_similarity_context_cache() (autouse fixture in tests/api/conftest.py).
_CONTEXT_TTL_S: float = float(os.getenv("SIMILARITY_CONTEXT_TTL_S", "21600"))  # 6h
_context_cache: SimilarityContext | None = None
_context_built_at: float = 0.0


def reset_similarity_context_cache() -> None:
    """Drop the cached context (test isolation + forced refresh)."""
    global _context_cache, _context_built_at
    _context_cache = None
    _context_built_at = 0.0


def _invert_cooc_map(
    forward: dict[int, frozenset[int]],
) -> dict[int, frozenset[int]]:
    """Invert a catalog_id → group_ids map into group_id → catalog_ids.

    Pure CPU pass over an already-loaded co-occurrence map (``set_map`` /
    ``playlist_map``), no DB access. Used by the C9.c retrieval to fetch, for a
    seed's sets/playlists, every catalog row sharing at least one of them.
    """
    result: dict[int, set[int]] = {}
    for catalog_id, group_ids in forward.items():
        for group_id in group_ids:
            result.setdefault(group_id, set()).add(catalog_id)
    return {k: frozenset(v) for k, v in result.items()}


async def load_similarity_context(
    db: AsyncSession, *, use_cache: bool = True
) -> SimilarityContext:
    """Load the 5 seed-agnostic maps (genre, label, playlist, set, album), cached in-process.

    The context is user- and seed-independent, so it is built once and reused for
    ``SIMILARITY_CONTEXT_TTL_S`` seconds (default 6h). Pass ``use_cache=False`` to
    force a fresh build (e.g. right after mutating the underlying data).

    Sequential awaits on the same session: an ``AsyncSession`` cannot be accessed
    concurrently. ``asyncio.gather`` here left an asyncpg connection wedged under
    PostgreSQL (the "non-checked-in connection ... will be terminated" hang);
    SQLite masks it. Order-independent — each loader hits disjoint tables.
    """
    global _context_cache, _context_built_at
    if (
        use_cache
        and _context_cache is not None
        and (time.monotonic() - _context_built_at) < _CONTEXT_TTL_S
    ):
        return _context_cache

    name_to_node, parent_map = await _load_genre_context(db)
    label_counts = await _load_label_counts(db)
    playlist_map = await _load_playlist_map(db)
    set_map = await _load_set_map(db)
    album_map = await _load_album_map(db)
    ctx = SimilarityContext(
        name_to_node=name_to_node,
        parent_map=parent_map,
        label_counts=label_counts,
        playlist_map=playlist_map,
        set_map=set_map,
        album_map=album_map,
        set_inverted=_invert_cooc_map(set_map),
        playlist_inverted=_invert_cooc_map(playlist_map),
    )
    if use_cache:
        _context_cache = ctx
        _context_built_at = time.monotonic()
    return ctx


# ---------------------------------------------------------------------------
# Pooled candidate — the scored-row projection, built from a BOUNDED id set
#
# Since C9.c (retrieval-first) no path materialises the ENTIRE visible catalog:
# every consumer retrieves a bounded candidate id set (audio KNN ∪ co-occurrence)
# and hydrates ONLY those rows via :func:`load_candidates_by_ids`. ``PooledCandidate``
# is the per-row projection the scorer consumes; ``_build_pool_candidates`` builds
# it (pure CPU) for whatever id set was retrieved.
# ---------------------------------------------------------------------------

class PooledCandidate(NamedTuple):
    """One catalog row reduced to the fields scoring needs, with the
    seed-INDEPENDENT terms precomputed once.

    ``expanded_genres`` (the genre-node resolution) and ``label_valid`` (the
    label-count threshold) used to be recomputed for EVERY candidate on EVERY
    seed inside the scoring loop, even though they do not depend on the seed.
    Precomputing them once per pool turns per-seed scoring into pure in-memory
    arithmetic: no per-seed DB fetch, no per-candidate genre re-expansion — the
    two costs that made the reco cold path re-read ~55k rows and re-expand
    genres once per seed.
    """
    id: int
    bpm: float | None
    label: str | None
    label_valid: bool
    release_date: date | None
    expanded_genres: dict[int, float]
    playlists: frozenset[int]
    sets: frozenset[int]
    album_id: int | None


def _build_pool_candidates(rows, ctx: SimilarityContext) -> dict[int, PooledCandidate]:
    """Materialise the pool dict from the projected rows (pure CPU, no DB)."""
    pool: dict[int, PooledCandidate] = {}
    for cid, bpm, label, release_date, genres in rows:
        label_lower = (label or "").strip().lower()
        label_valid = bool(label_lower) and (
            ctx.label_counts.get(label_lower, 0) >= CFG.LABEL_MIN_TRACKS
        )
        pool[cid] = PooledCandidate(
            id=cid,
            bpm=bpm,
            label=label,
            label_valid=label_valid,
            release_date=release_date,
            expanded_genres=_expand_genre_nodes(
                genres or [], ctx.name_to_node, ctx.parent_map
            ),
            playlists=ctx.playlist_map.get(cid, frozenset()),
            sets=ctx.set_map.get(cid, frozenset()),
            album_id=ctx.album_map.get(cid),
        )
    return pool


# ---------------------------------------------------------------------------
# Retrieval core (C9.c) — bounded per-seed candidate retrieval
#
# Every similarity/reco surface retrieves a bounded candidate set per seed —
# top-K pgvector audio neighbours ∪ inverted-index co-occurrence — instead of
# scanning the whole visible catalog (~700k rows). The retrieved ids are then
# hydrated by :func:`load_candidates_by_ids` and re-ranked by the existing C2
# scoring core, so the displayed score is unchanged in nature: only the candidate
# UNIVERSE is bounded (an assumed, documented retrieval approximation).
# ---------------------------------------------------------------------------

# Default retrieval widths, consumed by later lots (calibrated then). Kept as
# module constants so the wiring lots share one source of truth.
RETRIEVAL_KNN_K_DEFAULT = 200  # top-K audio neighbours fetched per embedded seed
RETRIEVAL_COOC_CAP_DEFAULT = 500  # max co-occurrence candidates kept per seed


async def content_neighbor_ids(
    db: AsyncSession,
    seed_ids,
    user_id: int | None = None,
    *,
    per_seed_k: int = RETRIEVAL_KNN_K_DEFAULT,
) -> dict[int, list[tuple[int, float]]]:
    """Top-``per_seed_k`` pgvector audio neighbours of each embedded seed.

    Returns ``{seed_id: [(catalog_id, cosine_distance), ...]}`` — for every seed
    that HAS an embedding, its nearest visible neighbours (cosine ``<=>``, seed
    excluded, ``catalog_visible(user_id)``, filtered to ``MODEL_NAME`` /
    ``MODEL_VERSION``), ranked by ascending distance. A seed with no embedding is
    simply absent from the dict. Mirrors :func:`get_content_neighbors`'s KNN,
    id-only (no result-item build, no cache) so the wiring lots can pool the ids.

    **PostgreSQL only.** The KNN relies on the pgvector ``<=>`` operator; on any
    other dialect (the SQLite test path) this returns ``{}`` WITHOUT touching the
    DB — the content channel is PG-only by construction.

    Sequential awaits on the one session (an ``AsyncSession`` is not safe for
    concurrent access — no ``asyncio.gather`` of several ``db.execute``).
    """
    if db.get_bind().dialect.name != "postgresql":
        return {}

    from models import MODEL_NAME, MODEL_VERSION, CatalogEntry, TrackEmbedding

    from services.catalog_service import catalog_visible

    out: dict[int, list[tuple[int, float]]] = {}
    for seed_id in seed_ids:
        seed = (
            await db.execute(
                select(TrackEmbedding.embedding).where(
                    TrackEmbedding.catalog_id == seed_id,
                    TrackEmbedding.model_name == MODEL_NAME,
                    TrackEmbedding.model_version == MODEL_VERSION,
                )
            )
        ).scalar_one_or_none()
        if seed is None:
            continue
        dist = TrackEmbedding.embedding.cosine_distance(seed).label("dist")
        rows = (
            await db.execute(
                select(TrackEmbedding.catalog_id, dist)
                .join(CatalogEntry, CatalogEntry.id == TrackEmbedding.catalog_id)
                .where(
                    TrackEmbedding.model_name == MODEL_NAME,
                    TrackEmbedding.model_version == MODEL_VERSION,
                    TrackEmbedding.catalog_id != seed_id,
                    catalog_visible(user_id),
                )
                .order_by(dist)
                .limit(per_seed_k)
            )
        ).all()
        out[seed_id] = [(cid, float(d)) for cid, d in rows]
    return out


def cooc_candidate_ids(
    ctx: SimilarityContext,
    seed_sets,
    seed_playlists,
    *,
    cap: int = RETRIEVAL_COOC_CAP_DEFAULT,
) -> set[int]:
    """Catalog ids co-occurring with a seed via a shared set or playlist.

    Reads the inverted indexes on ``ctx`` (built once in
    :func:`load_similarity_context`): every catalog row that shares at least one
    of ``seed_sets`` or ``seed_playlists`` with the seed, capped at ``cap``. In
    memory only — no DB access.

    The cap truncates in a STABLE order (ascending id) so the retrieved set is
    reproducible across runs.
    """
    candidates: set[int] = set()
    for set_id in seed_sets:
        candidates |= ctx.set_inverted.get(set_id, frozenset())
    for playlist_id in seed_playlists:
        candidates |= ctx.playlist_inverted.get(playlist_id, frozenset())
    if len(candidates) <= cap:
        return candidates
    return set(sorted(candidates)[:cap])


# asyncpg binds at most 32767 parameters per statement; chunk the IN well under
# it so a large id set never blows the cap (cf. the same bound in search/artist).
_CANDIDATES_BY_IDS_CHUNK = 30_000


async def load_candidates_by_ids(
    db: AsyncSession, user_id: int | None, ctx: SimilarityContext, ids
) -> dict[int, PooledCandidate]:
    """Build the id-keyed :class:`PooledCandidate` pool for a bounded id set.

    A projected query (id, bpm, label, release_date, genres) restricted to
    ``ids`` and to ``catalog_visible(user_id)`` — a retrieved id the viewer cannot
    see is dropped — reusing :func:`_build_pool_candidates` verbatim (off the
    event loop). An empty ``ids`` returns ``{}`` with no query. The ``IN`` is
    chunked so a large id set never trips asyncpg's bind-parameter cap.
    """
    id_list = list(ids)
    if not id_list:
        return {}

    from models import CatalogEntry

    from services.catalog_service import catalog_visible

    rows: list = []
    for start in range(0, len(id_list), _CANDIDATES_BY_IDS_CHUNK):
        chunk = id_list[start : start + _CANDIDATES_BY_IDS_CHUNK]
        rows.extend(
            (
                await db.execute(
                    select(
                        CatalogEntry.id,
                        CatalogEntry.bpm,
                        CatalogEntry.label,
                        CatalogEntry.release_date,
                        CatalogEntry.genres,
                    ).where(
                        CatalogEntry.id.in_(chunk),
                        catalog_visible(user_id),
                    )
                )
            ).all()
        )

    return await asyncio.to_thread(_build_pool_candidates, rows, ctx)


# ---------------------------------------------------------------------------
# Scoring core + public entry points
# ---------------------------------------------------------------------------

def _score_seed_against_pool(
    pool: dict[int, PooledCandidate],
    seed: PooledCandidate,
    *,
    score_floor: float,
    restrict_ids: set[int] | None = None,
    limit: int | None = None,
) -> list[tuple[int, float, dict[str, float], list[str]]]:
    """Score every candidate in ``pool`` against one ``seed``, purely in memory.

    Replicates the EXACT 4-segment math and candidate SET of the pre-pool
    ``_similar_core`` loop:

    * membership = union(BPM-window-or-null rows, co-occurrence rows) — the same
      union the two SQL queries produced (BPM window incl. ``bpm IS NULL``, plus
      rows sharing >=1 playlist or set with the seed);
    * candidate ORDER = BPM members first (pool order) then co-occurrence-only
      members (pool order), reproducing ``bpm_candidates + extra_candidates`` so
      the stable score-descending sort breaks exact ties identically;
    * ``restrict_ids`` (when not None) reproduces the ``in_lib`` pre-filter:
      only library rows are scored.

    Returns ``(cand_id, score_pct, components, available)`` sorted by RAW
    ``score_pct`` descending, floor-filtered. ``score_pct`` stays raw (rounding
    only at output), so the sort order matches the pre-pool behavior exactly.

    When ``limit`` is given, only the top ``limit`` are returned via a bounded
    heap — identical ranking to the full sort (same tie order), but O(limit)
    transient memory instead of one tuple per pool candidate. When ``limit`` is
    None the full ranked list is returned (the caller truncates).
    """
    seed_id = seed.id
    seed_bpm = seed.bpm
    seed_genres = seed.expanded_genres
    seed_label = seed.label
    seed_label_valid = seed.label_valid
    seed_release = seed.release_date
    seed_playlists = seed.playlists
    seed_sets = seed.sets
    w = CFG.BPM_PREFILTER_WINDOW

    # Reproduce ``bpm_candidates + extra_candidates`` ordering: BPM-window (or
    # null-bpm) members first, then co-occurrence-only members, both in pool
    # (natural DB scan) order.
    bpm_members: list[PooledCandidate] = []
    cooc_only: list[PooledCandidate] = []
    for cand in pool.values():
        if cand.id == seed_id:
            continue
        if restrict_ids is not None and cand.id not in restrict_ids:
            continue
        if seed_bpm is None or cand.bpm is None:
            bpm_members.append(cand)
            continue
        cb = cand.bpm
        if (
            (seed_bpm - w) <= cb <= (seed_bpm + w)
            or (seed_bpm / 2 - w) <= cb <= (seed_bpm / 2 + w)
            or (seed_bpm * 2 - w) <= cb <= (seed_bpm * 2 + w)
        ):
            bpm_members.append(cand)
        elif (seed_playlists and (cand.playlists & seed_playlists)) or (
            seed_sets and (cand.sets & seed_sets)
        ):
            cooc_only.append(cand)

    def _iter_scored():
        for cand in (*bpm_members, *cooc_only):
            # Genre (candidate genres pre-expanded once in the pool)
            gj = (
                sim_genre(seed_genres, cand.expanded_genres)
                if (seed_genres and cand.expanded_genres)
                else 0.0
            )

            # BPM factor
            if seed_bpm is not None and cand.bpm is not None:
                bf = bpm_factor(seed_bpm, cand.bpm)
            else:
                bf = CFG.BPM_FACTOR_FLOOR

            # Style
            s_style = score_style(gj, bf)

            # Context (label validity pre-checked once in the pool)
            lm = (
                sim_label(seed_label, cand.label)
                if (seed_label_valid and cand.label_valid)
                else 0.0
            )
            es = (
                sim_era(seed_release, cand.release_date)
                if (seed_release and cand.release_date)
                else 0.0
            )
            s_context = score_context(lm, es)

            # Co-occurrence
            n_pl = len(seed_playlists & cand.playlists)
            s_playlists = score_cooc(n_pl, CFG.K_PLAYLISTS, CFG.CAP_PLAYLISTS)

            n_st = len(seed_sets & cand.sets)
            s_sets = score_cooc(n_st, CFG.K_SETS, CFG.CAP_SETS)

            total_pts = s_sets + s_playlists + s_style + s_context
            score_pct = total_pts / CFG.SCORE_TOTAL_CAP

            if score_pct < score_floor:
                continue

            available: list[str] = []
            components = {
                "sets": round(s_sets, 4),
                "playlists": round(s_playlists, 4),
                "style": round(s_style, 4),
                "context": round(s_context, 4),
            }
            if n_st > 0:
                available.append("sets")
            if n_pl > 0:
                available.append("playlists")
            if gj > 0:
                available.append("style")
            if lm > 0 or es > 0:
                available.append("context")

            yield (cand.id, score_pct, components, available)

    # ``limit`` given: keep only the top ``limit`` via a bounded heap fed by the
    # lazy generator, so at most ``limit`` result tuples are ever held at once
    # instead of one per pool candidate (~175k). heapq.nlargest equals
    # ``sorted(reverse=True)[:limit]`` INCLUDING tie order (it decorates each
    # item with a descending counter, replicating the stable-sort tie-break the
    # docstring guarantees), so the ranked output is identical. This bounded
    # transient is the fix for the 2026-08-10 uvicorn-worker OOM: a cold reco
    # compute scored the full pool up to 24× and each pass built a ~175k list.
    if limit is not None:
        return heapq.nlargest(limit, _iter_scored(), key=lambda x: x[1])

    scored = list(_iter_scored())
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored


def _dedup_by_album(
    ranked: list[tuple],
    pool: dict[int, PooledCandidate],
    limit: int,
) -> list[tuple]:
    """Keep at most ONE track per album across a best-first ranked list (L4).

    ``ranked`` is any list of tuples whose first element is a catalog id, already
    sorted best-first — both the similarity winners ``(id, score, components,
    available)`` and the reco ``(id, score)`` pairs qualify. Because the list is
    best-first, the first tuple of an album is the best-scored one, so any later
    tuple sharing that ``album_id`` is skipped. Candidates with no album
    (``album_id`` None) are NEVER de-duped against one another. Stops once
    ``limit`` survivors are collected.
    """
    seen_albums: set[int] = set()
    out: list[tuple] = []
    for entry in ranked:
        cand = pool.get(entry[0])
        album_id = cand.album_id if cand is not None else None
        if album_id is not None:
            if album_id in seen_albums:
                continue
            seen_albums.add(album_id)
        out.append(entry)
        if len(out) >= limit:
            break
    return out


async def _build_result_items(
    db: AsyncSession,
    winners: list[tuple[int, float, dict[str, float], list[str]]],
    user_id: int | None,
    *,
    album_by_id: dict[int, int | None] | None = None,
) -> list[dict]:
    """Fetch full ORM data for the WINNERS only and build the response dicts.

    ``winners`` is the final ordered list of ``(cand_id, score_pct, components,
    available)``. Full ``CatalogEntry`` rows, artists and ``in_lib`` flags are
    fetched here — for the handful of ranked winners, never for the whole
    candidate pool. Produces the SAME response dict, field for field, as the
    pre-pool core built. Shared by the single-seed and reco paths.

    ``album_by_id`` (L4) carries the representative ``album_id`` already resolved
    in the pool for each winner — reused as-is (no extra query, no N+1) to expose
    ``album_id`` on the output. Absent id / None → ``album_id`` None.
    """
    album_by_id = album_by_id or {}
    from models import Artist, CatalogArtist, CatalogEntry, UserTrack
    from schemas import ArtistRef, GenreRef, SimilarityBlock, SimilarityComponents

    from services.genre_service import genre_pillar

    if not winners:
        return []

    winner_ids = [w[0] for w in winners]

    entry_rows = (
        (await db.execute(select(CatalogEntry).where(CatalogEntry.id.in_(winner_ids))))
        .scalars()
        .all()
    )
    entries_by_id = {e.id: e for e in entry_rows}

    artist_rows = (
        await db.execute(
            select(
                CatalogArtist.catalog_id,
                Artist.id,
                Artist.name,
                CatalogArtist.role,
                Artist.has_artwork,
            )
            .join(Artist, CatalogArtist.artist_id == Artist.id)
            .where(CatalogArtist.catalog_id.in_(winner_ids))
            .order_by(CatalogArtist.position)
        )
    ).all()
    artists_by_catalog: dict[int, list[ArtistRef]] = {}
    for cat_id, art_id, art_name, role, has_art in artist_rows:
        artists_by_catalog.setdefault(cat_id, []).append(
            ArtistRef(id=art_id, name=art_name, role=role, has_artwork=has_art)
        )

    in_lib_ids: set[int] = set()
    if user_id is not None:
        lib_rows = (
            await db.execute(
                select(UserTrack.catalog_id).where(
                    UserTrack.user_id == user_id,
                    UserTrack.catalog_id.in_(winner_ids),
                )
            )
        ).all()
        in_lib_ids = {r[0] for r in lib_rows}

    # C16 canonical genre names: process-cached taxonomy, no per-row join.
    from services.genre_canonical_service import genre_block, load_taxonomy

    taxonomy = await load_taxonomy(db)

    results: list[dict] = []
    for cand_id, score, components, available in winners:
        entry = entries_by_id.get(cand_id)
        if entry is None:
            continue
        entry_artists = artists_by_catalog.get(entry.id, [])
        genre_refs = []
        for g in entry.genres or []:
            p, d = genre_pillar(g)
            genre_refs.append(GenreRef(name=g, pillar=p, depth=d))

        results.append(
            {
                "id": entry.id,
                "title": entry.title,
                "artist": entry.artist,
                "isrc": entry.isrc,
                "bpm": entry.bpm,
                "key": entry.key,
                "bpm_source": entry.bpm_source,
                "key_source": entry.key_source,
                "label": entry.label,
                "deezer_id": entry.deezer_id,
                "beatport_id": entry.beatport_id,
                "duration_ms": entry.duration_ms,
                "genres": [gr.model_dump() for gr in genre_refs],
                "release_date": entry.release_date,
                "has_artwork": entry.has_artwork,
                "has_preview": entry.has_preview,
                "created_at": entry.created_at,
                "in_lib": entry.id in in_lib_ids,
                "nb_radar_playlists": 0,
                "nb_radar_sets": 0,
                "avis": None,
                "album_id": album_by_id.get(entry.id),
                "artist_id": entry_artists[0].id if entry_artists else None,
                "artists": [a.model_dump() for a in entry_artists],
                **genre_block(entry, taxonomy),
                "similarity": SimilarityBlock(
                    score=round(score, 4),
                    components=SimilarityComponents(
                        sets=components["sets"],
                        playlists=components["playlists"],
                        style=components["style"],
                        context=components["context"],
                    ),
                    available_features=available,
                ).model_dump(),
            }
        )

    return results

# Retrieval widths for the /similar QUALITY surfaces (track + set). Deliberately
# MORE generous than the reco defaults (RETRIEVAL_KNN_K_DEFAULT=200 /
# RETRIEVAL_COOC_CAP_DEFAULT=500): /similar is a focused single-seed surface (one
# track, or each track of a set), so a wider candidate net is affordable and lifts
# recall. Bounded retrieval (vs the removed full-pool scan) keeps it payable.
SIMILAR_RETRIEVAL_KNN_K = 300  # top-K audio neighbours fetched per embedded seed
SIMILAR_RETRIEVAL_COOC_CAP = 1000  # max co-occurrence candidates kept per seed


async def _similar_core(
    db: AsyncSession,
    ctx: SimilarityContext,
    seed_catalog_id: int,
    user_id: int | None,
    *,
    top_n: int,
    score_floor: float,
    in_lib: bool | None,
) -> list[dict]:
    """Score the BOUNDED retrieval candidates of one seed (no ``limit`` applied).

    Retrieval-first (C9.c/L3): loads the seed, retrieves a bounded candidate set
    (audio KNN ∪ co-occurrence), hydrates ONLY those rows, scores in memory with
    the UNCHANGED C2 barème, then fetches full ORM data for the ``top_n`` winners.
    Shared body behind :func:`similar_from_context` (in_lib=None) and
    :func:`get_similar_tracks`. Applies ``catalog_visible(user_id)`` (a retrieved
    id the viewer cannot see is dropped) and raises ``LookupError`` if the seed is
    absent/invisible. The displayed score keeps the C2 nature — only the candidate
    UNIVERSE is bounded (assumed, documented retrieval approximation): the audio
    KNN is not a scoring term here, it only widens which candidates are scored.
    """
    from models import UserTrack

    # 1. Load the seed as a PooledCandidate (visibility-scoped). An absent id ==
    #    invisible/deleted seed → LookupError (unchanged 404 semantics).
    seed_pool = await load_candidates_by_ids(db, user_id, ctx, [seed_catalog_id])
    seed = seed_pool.get(seed_catalog_id)
    if seed is None:
        raise LookupError(f"Catalog entry {seed_catalog_id} not found")

    # 2. Bounded candidate retrieval: audio KNN (PG-only; {} on SQLite) ∪
    #    co-occurrence. The seed itself is excluded (KNN excludes it; discard from
    #    the cooc side so it never re-enters the pool — the scorer drops it anyway).
    knn = await content_neighbor_ids(
        db, [seed_catalog_id], user_id, per_seed_k=SIMILAR_RETRIEVAL_KNN_K
    )
    candidate_ids: set[int] = {cid for cid, _dist in knn.get(seed_catalog_id, ())}
    candidate_ids |= cooc_candidate_ids(
        ctx, seed.sets, seed.playlists, cap=SIMILAR_RETRIEVAL_COOC_CAP
    )
    candidate_ids.discard(seed_catalog_id)

    # 3. in_lib pre-filter: restrict the SCORED candidates to the user's library.
    restrict_ids: set[int] | None = None
    if in_lib is True and user_id is not None:
        lib_ids_rows = (
            await db.execute(
                select(UserTrack.catalog_id).where(UserTrack.user_id == user_id)
            )
        ).all()
        restrict_ids = {r[0] for r in lib_ids_rows}

    # 4. Hydrate the retrieved candidates in ONE bounded pass, score, sort. Over-
    #    provision the winners so the album de-dup can still return ``top_n``
    #    distinct-album tracks (L4).
    pool = await load_candidates_by_ids(db, user_id, ctx, candidate_ids)
    overprovision = max(top_n * ALBUM_DEDUP_OVERPROVISION, top_n)
    # Off-loop: pure-CPU scoring would block the event loop past the uvicorn
    # supervisor ping window (worker SIGKILL → 502).
    scored = await asyncio.to_thread(
        _score_seed_against_pool,
        pool, seed, score_floor=score_floor, restrict_ids=restrict_ids,
        limit=overprovision,
    )
    # ≤1 track per album (keeps the best-scored of each), then truncate to top_n.
    top = _dedup_by_album(scored, pool, top_n)

    # 5. Heavy fetch (artists, in_lib, full fields) for the winners only. The
    #    album_id comes straight from the pool — no extra query.
    album_by_id = {cid: pool[cid].album_id for cid, *_ in top}
    return await _build_result_items(db, top, user_id, album_by_id=album_by_id)


async def similar_from_context(
    db: AsyncSession,
    ctx: SimilarityContext,
    seed_catalog_id: int,
    user_id: int | None = None,
    *,
    top_n: int = CFG.TOP_N,
    score_floor: float = 0.0,
) -> list[dict]:
    """Reusable primitive: score one seed against a pre-loaded context.

    Same candidate generation, scoring and return shape as
    :func:`get_similar_tracks`, but consuming ``ctx`` instead of re-reading the 4
    maps. Raises ``LookupError`` if the seed is absent/invisible.
    """
    return await _similar_core(
        db, ctx, seed_catalog_id, user_id,
        top_n=top_n, score_floor=score_floor, in_lib=None,
    )


# Result cache — every call rebuilds the whole similarity context (pool build +
# in-memory scoring, expensive on a large catalog) and the pool only changes on
# the nightly recompute, so the ranked result is cached per
# (seed, viewer, top_n, score_floor, in_lib) with no active invalidation. Unlike
# the sets cache (which varies only by limit), get_similar_tracks exposes
# top_n/score_floor/in_lib, which all change the result → they enter the key to
# keep the public contract exact. The full ranked list is stored and sliced per
# request, so one entry serves every ``limit`` — cf. _similar_sets_cache_*.
# Fail-open: an unavailable Redis just recomputes (availability > a warm cache).
_TRACK_SIMILAR_CACHE_PREFIX = "track_similar"
_TRACK_SIMILAR_CACHE_TTL = 21600  # 6h, aligned with the similarity-context TTL


def _track_similar_cache_key(
    catalog_id: int,
    user_id: int | None,
    top_n: int,
    score_floor: float,
    in_lib: bool | None,
) -> str:
    viewer = user_id if user_id is not None else "anon"
    return (
        f"{_TRACK_SIMILAR_CACHE_PREFIX}:{catalog_id}:{viewer}"
        f":{top_n}:{score_floor}:{in_lib}"
    )


async def _track_similar_cache_get(
    redis,
    catalog_id: int,
    user_id: int | None,
    top_n: int,
    score_floor: float,
    in_lib: bool | None,
) -> list[dict] | None:
    """Read the cached ranked list; None on miss / unavailable Redis / bad payload.

    The stored JSON carries date fields (``release_date``, ``created_at`` …) as
    ISO strings; validating it back through ``SimilarTrackOut`` reparses them, so
    the returned dicts match the freshly-computed shape field for field.
    """
    if redis is None:
        return None
    try:
        raw = await redis.get(
            _track_similar_cache_key(catalog_id, user_id, top_n, score_floor, in_lib)
        )
    except Exception as exc:  # fail-open: Redis down/unsupported → recompute
        logger.warning("track_similar cache read skipped (Redis unavailable): %s", exc)
        return None
    if not raw:
        return None
    try:
        from pydantic import TypeAdapter
        from schemas import SimilarTrackOut

        adapter = TypeAdapter(list[SimilarTrackOut])
        return [m.model_dump() for m in adapter.validate_json(raw)]
    except Exception:  # corrupt/legacy payload → recompute
        return None


async def _track_similar_cache_set(
    redis,
    catalog_id: int,
    user_id: int | None,
    top_n: int,
    score_floor: float,
    in_lib: bool | None,
    result: list[dict],
) -> None:
    """Serialize the ranked list to JSON via ``SimilarTrackOut`` (date → ISO). Fail-open."""
    if redis is None:
        return
    try:
        from pydantic import TypeAdapter
        from schemas import SimilarTrackOut

        adapter = TypeAdapter(list[SimilarTrackOut])
        payload = adapter.dump_json(adapter.validate_python(result)).decode()
        await redis.setex(
            _track_similar_cache_key(catalog_id, user_id, top_n, score_floor, in_lib),
            _TRACK_SIMILAR_CACHE_TTL,
            payload,
        )
    except Exception as exc:  # fail-open
        logger.warning("track_similar cache write skipped (Redis unavailable): %s", exc)


async def get_similar_tracks(
    db: AsyncSession,
    catalog_id: int,
    user_id: int | None = None,
    *,
    limit: int = 10,
    top_n: int = CFG.TOP_N,
    score_floor: float = CFG.SCORE_FLOOR,
    in_lib: bool | None = None,
    redis=None,
) -> list[dict]:
    """Similar tracks for one seed (public contract unchanged).

    Cached per (seed, viewer, top_n, score_floor, in_lib): a hit returns the
    stored ranked list sliced to ``limit``; a miss loads a fresh
    :class:`SimilarityContext`, scores via the shared core, caches the full list
    (6h, fail-open) and returns the slice. Propagates ``LookupError`` (unknown
    seed) from the compute path — a 404 is never cached.
    """
    cached = await _track_similar_cache_get(
        redis, catalog_id, user_id, top_n, score_floor, in_lib
    )
    if cached is not None:
        return cached[:limit]

    ctx = await load_similarity_context(db)
    results = await _similar_core(
        db, ctx, catalog_id, user_id,
        top_n=top_n, score_floor=score_floor, in_lib=in_lib,
    )
    await _track_similar_cache_set(
        redis, catalog_id, user_id, top_n, score_floor, in_lib, results
    )
    return results[:limit]


# ---------------------------------------------------------------------------
# Set-level similarity (C2 engine aggregated over a set's tracklist)
# ---------------------------------------------------------------------------

# A set is scored from at most this many of its identified tracks (bounds the
# per-request cost: each seed drives one bounded retrieval + one scoring pass).
# Halved 24→12 after prod measured ~21 s per uncached call, then 12→6 on
# 2026-09-21 when the FULL-POOL scan hit ~700k rows (C12 inflow) and a cold call
# blew the 60s nginx timeout (cfab3db). RESTORED 6→12 with L3 (C9.c): the seed is
# no longer scored against the whole visible catalog but against a BOUNDED
# retrieval set (audio KNN ∪ co-occurrence), so the per-seed cost collapsed and
# 12 seeds are again payable — and characterise a set more faithfully than 6.
SIMILAR_SETS_SEED_CAP = 12
# Per-seed proximity: keep the top-N most similar tracks; each contributes to the
# sets that contain it.
SIMILAR_SETS_CAND_TRUNC = 40
# Weight of proximity (fuzzy per-track similarity) relative to exact tracklist
# overlap (which contributes +1.0 per shared set per seed, the dominant signal).
SIMILAR_SETS_PROXIMITY_W = 0.5

# Result cache — the scoring is expensive (pool build + in-memory scoring, ~21 s
# cold on a large set) and a tracklist only changes on the nightly recrawl, so
# the ranked result is cached per (set_id, viewer) with no active invalidation.
# The full ranked list (up to SIMILAR_SETS_MAX_CACHED) is stored and sliced per
# request, so one entry serves every ``limit`` — cf. recommendation_service.
# Fail-open: an unavailable Redis just recomputes (availability > a warm cache).
_SIMILAR_SETS_CACHE_PREFIX = "sets_similar"
_SIMILAR_SETS_CACHE_TTL = 21600  # 6h, aligned with the similarity-context TTL
SIMILAR_SETS_MAX_CACHED = 24  # the /similar endpoint's limit ceiling (Query le=24)


def _similar_sets_cache_key(set_id: int, user_id: int | None) -> str:
    return f"{_SIMILAR_SETS_CACHE_PREFIX}:{set_id}:{user_id if user_id is not None else 'anon'}"


async def _similar_sets_cache_get(
    redis, set_id: int, user_id: int | None
) -> list[dict] | None:
    """Read the cached ranked list; None on miss / unavailable Redis / bad payload.

    The stored JSON carries ``played_date`` as an ISO string; validating it back
    through ``SimilarSetOut`` reparses it to a ``date``, so the returned dicts
    match the freshly-computed shape field for field.
    """
    if redis is None:
        return None
    try:
        raw = await redis.get(_similar_sets_cache_key(set_id, user_id))
    except Exception as exc:  # fail-open: Redis down/unsupported → recompute
        logger.warning("similar_sets cache read skipped (Redis unavailable): %s", exc)
        return None
    if not raw:
        return None
    try:
        from pydantic import TypeAdapter
        from schemas import SimilarSetOut

        adapter = TypeAdapter(list[SimilarSetOut])
        return [m.model_dump() for m in adapter.validate_json(raw)]
    except Exception:  # corrupt/legacy payload → recompute
        return None


async def _similar_sets_cache_set(
    redis, set_id: int, user_id: int | None, result: list[dict]
) -> None:
    """Serialize the ranked list to JSON via ``SimilarSetOut`` (date → ISO). Fail-open."""
    if redis is None:
        return
    try:
        from pydantic import TypeAdapter
        from schemas import SimilarSetOut

        adapter = TypeAdapter(list[SimilarSetOut])
        payload = adapter.dump_json(adapter.validate_python(result)).decode()
        await redis.setex(
            _similar_sets_cache_key(set_id, user_id), _SIMILAR_SETS_CACHE_TTL, payload
        )
    except Exception as exc:  # fail-open
        logger.warning("similar_sets cache write skipped (Redis unavailable): %s", exc)


async def similar_sets(
    db: AsyncSession,
    set_id: int,
    user_id: int | None = None,
    *,
    limit: int = 8,
    redis=None,
) -> list[dict]:
    """Sets closest to ``set_id`` — cached per (set_id, viewer), sliced to ``limit``.

    Thin cache wrapper around :func:`_compute_similar_sets`: a hit returns the
    stored ranked list sliced to ``limit``; a miss computes the full list (up to
    ``SIMILAR_SETS_MAX_CACHED``), caches it (6h, fail-open) and returns the slice.
    Propagates ``LookupError`` (unknown set) from the compute path — a 404 is
    never cached.
    """
    cached = await _similar_sets_cache_get(redis, set_id, user_id)
    if cached is not None:
        return cached[:limit]

    result = await _compute_similar_sets(db, set_id, user_id)
    await _similar_sets_cache_set(redis, set_id, user_id, result)
    return result[:limit]


async def _compute_similar_sets(
    db: AsyncSession,
    set_id: int,
    user_id: int | None = None,
) -> list[dict]:
    """Rank sets closest to ``set_id``, aggregating the C2 track engine at set level.

    A set is represented by its identified tracklist; the closest sets are those
    whose tracklists overlap or whose tracks are individually similar. Algorithm:

    1. Load the set (id + ``parent_set_id``); raise ``LookupError`` if absent.
    2. Seeds = the ``catalog_id`` of its identified tracks (``catalog_id`` set,
       ``is_id`` false), ordered by position.
    3. Load the shared context once. Hydrate the seeds' :class:`PooledCandidate`
       rows (= C3 visibility), restrict the seeds to the visible ones and cap at
       ``SIMILAR_SETS_SEED_CAP``. Retrieve a BOUNDED candidate universe (audio KNN
       ∪ co-occurrence over the retained seeds) and hydrate only those rows once
       (retrieval-first, C9.c/L3 — no full-pool scan).
    4. Accumulate a per-set score:
         * OVERLAP (dominant): each root set in ``ctx.set_map[seed]`` gets +1.0
           (uses ``ctx`` directly — INDEPENDENT of the bounded candidate pool);
         * PROXIMITY: score the seed against the retrieved candidate pool, keep the
           top ``SIMILAR_SETS_CAND_TRUNC``, and give every set containing a
           candidate ``+candidate_score * SIMILAR_SETS_PROXIMITY_W``.
    5. Exclude the current set and its ``parent_set_id`` (children are absent from
       ``set_map`` by construction — roots only — so the parent root is the only
       way this set's own tracks re-enter the map).
    6. Normalise (max -> 1.0), sort by ``(-score, set_id)`` for determinism, keep
       the top ``SIMILAR_SETS_MAX_CACHED`` (the caller slices to the request limit).
    7. Fetch the winner cards (title/source/counts + artist names ordered by
       position), same shape as the set list endpoint.

    Reuses the existing loaders/scoring untouched; awaits are sequential (an
    ``AsyncSession`` is not safe for concurrent ``execute``).
    """
    from models import Artist, DJSet, SetArtist, SetTrack

    # 1. Load the set (id + parent).
    set_row = (
        await db.execute(
            select(DJSet.id, DJSet.parent_set_id).where(DJSet.id == set_id)
        )
    ).first()
    if set_row is None:
        raise LookupError(f"Set {set_id} not found")
    parent_set_id = set_row[1]

    # 2. Seeds = identified tracks' catalog ids (position-ordered, deterministic).
    seed_rows = (
        await db.execute(
            select(SetTrack.catalog_id)
            .where(
                SetTrack.set_id == set_id,
                SetTrack.catalog_id.isnot(None),
                SetTrack.is_id.is_(False),
            )
            .order_by(SetTrack.position)
        )
    ).all()

    # 3. Shared context; hydrate the seed rows to apply C3 visibility, cap seeds.
    ctx = await load_similarity_context(db)
    seed_ids = [cid for (cid,) in seed_rows]
    seed_pool = await load_candidates_by_ids(db, user_id, ctx, seed_ids)

    seeds: list[int] = []
    seen: set[int] = set()
    for cid in seed_ids:
        if cid in seed_pool and cid not in seen:
            seen.add(cid)
            seeds.append(cid)
            if len(seeds) >= SIMILAR_SETS_SEED_CAP:
                break

    # Bounded candidate universe over the retained seeds: audio KNN (PG-only) ∪
    # co-occurrence. Hydrated ONCE, then reused across the per-seed scoring passes.
    knn = await content_neighbor_ids(
        db, seeds, user_id, per_seed_k=SIMILAR_RETRIEVAL_KNN_K
    )
    candidate_ids: set[int] = set()
    for cid in seeds:
        seed = seed_pool[cid]
        candidate_ids.update(c for c, _dist in knn.get(cid, ()))
        candidate_ids |= cooc_candidate_ids(
            ctx, seed.sets, seed.playlists, cap=SIMILAR_RETRIEVAL_COOC_CAP
        )
    cand_pool = await load_candidates_by_ids(db, user_id, ctx, candidate_ids)

    excluded = {set_id}
    if parent_set_id is not None:
        excluded.add(parent_set_id)

    # 4. Accumulate per-set scores from overlap (dominant) + proximity.
    set_scores: dict[int, float] = {}
    for cid in seeds:
        for sid in ctx.set_map.get(cid, ()):  # exact tracklist overlap
            set_scores[sid] = set_scores.get(sid, 0.0) + 1.0
        # Off-loop per seed (up to SIMILAR_SETS_SEED_CAP bounded-pool scorings per
        # call): keeps the event loop answering the uvicorn supervisor pings.
        scored = (
            await asyncio.to_thread(
                _score_seed_against_pool,
                cand_pool, seed_pool[cid], score_floor=0.0,
                limit=SIMILAR_SETS_CAND_TRUNC,
            )
        )[:SIMILAR_SETS_CAND_TRUNC]
        for cand_id, score_pct, _components, _available in scored:
            weight = score_pct * SIMILAR_SETS_PROXIMITY_W
            if weight <= 0.0:
                continue
            for sid in ctx.set_map.get(cand_id, ()):
                set_scores[sid] = set_scores.get(sid, 0.0) + weight

    # 5. Drop the current set and its parent root.
    for sid in excluded:
        set_scores.pop(sid, None)

    # Guard against zero-only accumulations so every returned score is in (0, 1].
    set_scores = {sid: sc for sid, sc in set_scores.items() if sc > 0.0}
    if not set_scores:
        return []

    # 6. Normalise to (0, 1] and rank. Keep the full ranked head (up to the cache
    #    ceiling); the wrapper slices to the request's ``limit``.
    max_score = max(set_scores.values())
    winners = sorted(
        ((sid, sc / max_score) for sid, sc in set_scores.items()),
        key=lambda x: (-x[1], x[0]),
    )[:SIMILAR_SETS_MAX_CACHED]
    winner_ids = [sid for sid, _ in winners]

    # 7. Fetch the winner cards (mirror the list endpoint's shape).
    set_rows = (
        await db.execute(
            select(
                DJSet,
                func.count(SetTrack.id).label("total_tracks"),
                func.count(
                    case(
                        (
                            and_(
                                SetTrack.is_id.is_(False),
                                SetTrack.catalog_id.isnot(None),
                            ),
                            SetTrack.id,
                        ),
                    )
                ).label("identified_tracks"),
            )
            .outerjoin(SetTrack, SetTrack.set_id == DJSet.id)
            .where(DJSet.id.in_(winner_ids))
            .group_by(DJSet.id)
        )
    ).all()
    cards_by_id = {s.id: (s, total, ident) for s, total, ident in set_rows}

    artists_by_set: dict[int, list[str]] = {}
    aq = (
        await db.execute(
            select(SetArtist.set_id, Artist.name)
            .join(Artist, Artist.id == SetArtist.artist_id)
            .where(SetArtist.set_id.in_(winner_ids))
            .order_by(SetArtist.position)
        )
    ).all()
    for sid, name in aq:
        artists_by_set.setdefault(sid, []).append(name)

    results: list[dict] = []
    for sid, score in winners:
        card = cards_by_id.get(sid)
        if card is None:
            continue
        s, total, ident = card
        results.append(
            {
                "id": s.id,
                "title": s.title,
                "source": s.source,
                "played_date": s.played_date,
                "duration_ms": s.duration_ms,
                "has_artwork": s.has_artwork,
                "total_tracks": total,
                "identified_tracks": ident,
                "coverage": s.time_hit_rate,
                "artists": artists_by_set.get(s.id, []),
                "score": round(score, 4),
            }
        )
    return results


# ---------------------------------------------------------------------------
# Content-based neighbours — "Sonne comme" (C9.b), pgvector cosine KNN
# ---------------------------------------------------------------------------

# Ranked list cached per (seed, viewer). The list is cheap to compute (one HNSW
# lookup + one batch build) but the shelf is hit on every Track Detail open, so a
# 6h cache is worth it. The full list (up to the endpoint ceiling) is stored and
# sliced per request — cf. the sets-similar cache. Fail-open: an unavailable
# Redis just recomputes.
_CONTENT_NEIGHBORS_CACHE_PREFIX = "content_neighbors"
_CONTENT_NEIGHBORS_CACHE_TTL = 21600  # 6h, aligned with the similarity-context TTL
CONTENT_NEIGHBORS_MAX_CACHED = 24  # the /content-similar endpoint's limit ceiling


def _content_neighbors_cache_key(catalog_id: int, user_id: int | None) -> str:
    return (
        f"{_CONTENT_NEIGHBORS_CACHE_PREFIX}:{catalog_id}:"
        f"{user_id if user_id is not None else 'anon'}"
    )


async def _content_neighbors_cache_get(
    redis, catalog_id: int, user_id: int | None
) -> list[dict] | None:
    """Read the cached ranked list; None on miss / unavailable Redis / bad payload."""
    if redis is None:
        return None
    try:
        raw = await redis.get(_content_neighbors_cache_key(catalog_id, user_id))
    except Exception as exc:  # fail-open: Redis down/unsupported → recompute
        logger.warning("content_neighbors cache read skipped (Redis unavailable): %s", exc)
        return None
    if not raw:
        return None
    try:
        from pydantic import TypeAdapter
        from schemas import SimilarTrackOut

        adapter = TypeAdapter(list[SimilarTrackOut])
        return [m.model_dump() for m in adapter.validate_json(raw)]
    except Exception:  # corrupt/legacy payload → recompute
        return None


async def _content_neighbors_cache_set(
    redis, catalog_id: int, user_id: int | None, result: list[dict]
) -> None:
    """Serialize the ranked list to JSON via ``SimilarTrackOut`` (date → ISO). Fail-open."""
    if redis is None:
        return
    try:
        from pydantic import TypeAdapter
        from schemas import SimilarTrackOut

        adapter = TypeAdapter(list[SimilarTrackOut])
        payload = adapter.dump_json(adapter.validate_python(result)).decode()
        await redis.setex(
            _content_neighbors_cache_key(catalog_id, user_id),
            _CONTENT_NEIGHBORS_CACHE_TTL,
            payload,
        )
    except Exception as exc:  # fail-open
        logger.warning("content_neighbors cache write skipped (Redis unavailable): %s", exc)


async def get_content_neighbors(
    db: AsyncSession,
    catalog_id: int,
    user_id: int | None = None,
    *,
    limit: int = 10,
    redis=None,
) -> list[dict]:
    """Content-based neighbours of one seed — the "Sonne comme" shelf (C9.b).

    Ranks the catalog rows whose EffNet audio embedding is closest to the seed's
    (pgvector cosine ``<=>``), scoped to ``catalog_visible`` and excluding the
    seed. Returns ``[]`` when the seed has no embedding yet — frequent while the
    backfill is still running, and the front simply hides the shelf. The result
    reuses :func:`_build_result_items`, so every row is a full ``SimilarTrackOut``
    dict; the ``similarity`` block carries the content score (0–100, ``1 - cosine
    distance``) with ``available_features=["content"]`` and zeroed co-occurrence
    components (they do not apply to a content neighbour).

    **PostgreSQL only** — the KNN relies on the pgvector HNSW ``<=>`` operator and
    is never exercised on the SQLite test path. Cached per (seed, viewer), 6h,
    fail-open.
    """
    cached = await _content_neighbors_cache_get(redis, catalog_id, user_id)
    if cached is not None:
        return cached[:limit]

    from models import MODEL_NAME, MODEL_VERSION, CatalogEntry, TrackEmbedding

    from services.catalog_service import catalog_visible

    seed = (
        await db.execute(
            select(TrackEmbedding.embedding).where(
                TrackEmbedding.catalog_id == catalog_id,
                TrackEmbedding.model_name == MODEL_NAME,
                TrackEmbedding.model_version == MODEL_VERSION,
            )
        )
    ).scalar_one_or_none()
    if seed is None:
        await _content_neighbors_cache_set(redis, catalog_id, user_id, [])
        return []

    dist = TrackEmbedding.embedding.cosine_distance(seed).label("dist")
    rows = (
        await db.execute(
            select(TrackEmbedding.catalog_id, dist)
            .join(CatalogEntry, CatalogEntry.id == TrackEmbedding.catalog_id)
            .where(
                TrackEmbedding.model_name == MODEL_NAME,
                TrackEmbedding.model_version == MODEL_VERSION,
                TrackEmbedding.catalog_id != catalog_id,
                catalog_visible(user_id),
            )
            .order_by(dist)
            .limit(CONTENT_NEIGHBORS_MAX_CACHED)
        )
    ).all()

    # cosine distance <=> ∈ [0, 2]; content score % = max(0, 1 - dist) * 100.
    winners = [
        (
            cid,
            round(max(0.0, 1.0 - float(d)) * 100, 4),
            {"sets": 0.0, "playlists": 0.0, "style": 0.0, "context": 0.0},
            ["content"],
        )
        for cid, d in rows
    ]
    results = await _build_result_items(db, winners, user_id)
    await _content_neighbors_cache_set(redis, catalog_id, user_id, results)
    return results[:limit]
