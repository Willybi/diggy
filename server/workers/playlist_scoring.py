"""Playlist-discovery decision core (C15.0 — lot L2).

Diggy discovers editorial playlists (Deezer/Tidal) automatically and decides for
each one: followed outright (``auto``), proposed to the admin (``candidate``) or
ignored (``ignore``); later it retires the ``auto`` ones that stopped publishing
fresh releases. This module holds that decision, with deterministic thresholds
only (invariant #5: no LLM here) and NO network I/O — the samples are built by
the fetch lot (L3) and fed in as plain :class:`PlaylistSample` objects.

Two signals drive a decision:

* **freshness** — among the tracks added to the playlist over the last
  ``FRESH_WINDOW_DAYS``, the share of (dated) tracks that were released at most
  ``RELEASE_MAX_AGE_DAYS`` before being added. A playlist that adds old catalog
  is not a "new releases" source.
* **relevance** — among the playlist ISRCs already known in the Diggy catalog
  AND carrying at least one genre, the share with a genre of Diggy's genre
  PROFILE (a genre-less catalog row says nothing about relevance — much of the
  catalog is not genre-enriched yet — so it is left out of the ratio). The profile is
  DEDUCED from Diggy itself (libraries + recent reliable DJ sets), never a fixed
  list (product decision).

Layout: the top of the module is PURE (dataclasses + scoring functions, no DB,
no I/O). The two DB loaders (:func:`load_genre_profile`,
:func:`load_catalog_genres_by_isrc`) live in a clearly separated section at the
bottom; they take a plain SYNC SQLAlchemy ``Session`` (like the worker tasks) so
they are unit-testable against SQLite, and they never write.

Every threshold is a module constant overridable by an env var
``PLAYLIST_DISCOVERY_<NAME>`` (read once at import).
"""

import logging
import math
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(f"PLAYLIST_DISCOVERY_{name}", default))


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(f"PLAYLIST_DISCOVERY_{name}", default))


# --- freshness ---
# Only tracks added over the last N days are looked at.
FRESH_WINDOW_DAYS = _env_int("FRESH_WINDOW_DAYS", 30)
# A track is "fresh" when released at most N days before it was added.
RELEASE_MAX_AGE_DAYS = _env_int("RELEASE_MAX_AGE_DAYS", 60)
# Fewer recent adds than this = an inactive playlist (ignore / low evaluation).
MIN_ADDS = _env_int("MIN_ADDS", 5)
# Sources WITHOUT an add date (Beatport curation playlists, C15 lot 2): a track
# is "fresh" when released at most N days before the evaluation.
RELEASE_WINDOW_DAYS = _env_int("RELEASE_WINDOW_DAYS", 60)

# Freshness modes (``PlaylistSample.freshness_mode``):
#  * ``added`` — Deezer/Tidal: tracks added over the last FRESH_WINDOW_DAYS,
#    fresh when released <= RELEASE_MAX_AGE_DAYS before their add;
#  * ``release_window`` — sources with no add date (Beatport): every track of
#    the playlist, fresh when released <= RELEASE_WINDOW_DAYS before ``now``.
FRESHNESS_MODE_ADDED = "added"
FRESHNESS_MODE_RELEASE_WINDOW = "release_window"

# --- relevance ---
# Below this many catalog-matched ISRCs the relevance is unknown (None).
MIN_MATCHED_FOR_RELEVANCE = _env_int("MIN_MATCHED_FOR_RELEVANCE", 5)

# --- decision thresholds ---
AUTO_MIN_FRESHNESS = _env_float("AUTO_MIN_FRESHNESS", 0.8)
AUTO_MIN_RELEVANCE = _env_float("AUTO_MIN_RELEVANCE", 0.5)
AUTO_MIN_MATCHED = _env_int("AUTO_MIN_MATCHED", 10)
CANDIDATE_MIN_FRESHNESS = _env_float("CANDIDATE_MIN_FRESHNESS", 0.5)
CANDIDATE_MIN_RELEVANCE = _env_float("CANDIDATE_MIN_RELEVANCE", 0.25)
# A candidate's relevance must rest on at least this many genre-bearing catalog
# matches: below it the ratio is noise (first admin triage, 2026-12-06: every
# kept playlist had >= 12, two thirds of the dismissed ones had < 10 — seasonal
# or off-profile playlists scoring 1.00 on 5 tracks). Unknown relevance is
# never proposed either.
CANDIDATE_MIN_WITH_GENRES = _env_int("CANDIDATE_MIN_WITH_GENRES", 10)

# --- candidate ranking score ---
# Relevance factor used when the relevance is unknown (too few matches): a
# neutral middle, so an unknown playlist is neither boosted nor buried.
UNKNOWN_RELEVANCE_FACTOR = _env_float("UNKNOWN_RELEVANCE_FACTOR", 0.5)
# Maximum additive bonus from the playlist audience (fans/followers).
FANS_BONUS_MAX = _env_float("FANS_BONUS_MAX", 0.1)
# log10(1 + fans) reaching this value earns the full bonus (6 → 1M fans).
FANS_LOG_CAP = _env_float("FANS_LOG_CAP", 6.0)

# --- retirement ---
# An ``auto`` playlist is retired after N consecutive low weekly evaluations.
RETIRE_AFTER_LOW_WEEKS = _env_int("RETIRE_AFTER_LOW_WEEKS", 4)

# --- genre profile ---
# Recency window of the DJ-set side of the profile (12 months).
PROFILE_SETS_WINDOW_DAYS = _env_int("PROFILE_SETS_WINDOW_DAYS", 365)
# A genre must weigh at least this share of the profile total to be kept.
PROFILE_MIN_SHARE = _env_float("PROFILE_MIN_SHARE", 0.01)
# ISRC lookups are chunked (bounded IN lists, SQLite-safe).
ISRC_CHUNK_SIZE = _env_int("ISRC_CHUNK_SIZE", 500)

DECISIONS = ("auto", "candidate", "ignore")


# ── Pure core ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SampleTrack:
    """One track of a playlist sample, as normalised by the fetch lot (L3)."""

    isrc: str | None
    added_at: datetime | None  # UTC; a naive value is read as UTC
    release_date: date | None


@dataclass(frozen=True)
class PlaylistSample:
    """A normalised snapshot of a source playlist, input of the scoring."""

    source: str  # 'deezer' | 'tidal' | 'beatport'
    external_id: str
    title: str
    owner: str | None
    track_count: int | None
    fans: int | None
    tracks: list[SampleTrack] = field(default_factory=list)
    # How compute_freshness reads the sample (see the FRESHNESS_MODE_* constants).
    freshness_mode: str = FRESHNESS_MODE_ADDED


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def compute_freshness(sample: PlaylistSample, now: datetime) -> dict:
    """Freshness signal of a playlist sample.

    Dispatches on ``sample.freshness_mode``: a ``release_window`` sample (no add
    date, e.g. Beatport) goes to :func:`_compute_release_window_freshness`; the
    default ``added`` mode (Deezer/Tidal) is described below.

    Returns ``{adds_window, dated_in_window, fresh, freshness}``:

    * ``adds_window`` — tracks whose ``added_at`` falls within the last
      ``FRESH_WINDOW_DAYS`` (an undated add never counts);
    * ``dated_in_window`` — those of them carrying a ``release_date``;
    * ``fresh`` — dated ones released at most ``RELEASE_MAX_AGE_DAYS`` before
      their ``added_at`` (a release dated after the add — pre-release — is fresh);
    * ``freshness`` — ``fresh / dated_in_window`` in [0, 1], ``None`` when no
      track of the window is dated.
    """
    if sample.freshness_mode == FRESHNESS_MODE_RELEASE_WINDOW:
        return _compute_release_window_freshness(sample, now)
    now = _as_utc(now)
    cutoff = now - timedelta(days=FRESH_WINDOW_DAYS)
    adds_window = 0
    dated = 0
    fresh = 0
    for t in sample.tracks:
        if t.added_at is None:
            continue
        added = _as_utc(t.added_at)
        if added < cutoff:
            continue
        adds_window += 1
        if t.release_date is None:
            continue
        dated += 1
        if (added.date() - t.release_date).days <= RELEASE_MAX_AGE_DAYS:
            fresh += 1
    return {
        "adds_window": adds_window,
        "dated_in_window": dated,
        "fresh": fresh,
        "freshness": (fresh / dated) if dated else None,
    }


def _compute_release_window_freshness(sample: PlaylistSample, now: datetime) -> dict:
    """Freshness of a sample WITHOUT add dates (``release_window`` mode).

    Same keys as the ``added`` mode, so ``decide`` / ``is_low_evaluation`` read
    it unchanged:

    * ``adds_window`` — every track of the playlist (its current content: a
      source with no add date cannot tell a recent add from an old one);
    * ``dated_in_window`` — those carrying a ``release_date``;
    * ``fresh`` — dated ones released at most ``RELEASE_WINDOW_DAYS`` before
      ``now`` (a future release — pre-order — is fresh);
    * ``freshness`` — ``fresh / dated_in_window``, ``None`` when none is dated.

    A past month's "Best New …" or an "Essentials" playlist thus reads stale.
    """
    today = _as_utc(now).date()
    dated = 0
    fresh = 0
    for t in sample.tracks:
        if t.release_date is None:
            continue
        dated += 1
        if (today - t.release_date).days <= RELEASE_WINDOW_DAYS:
            fresh += 1
    return {
        "adds_window": len(sample.tracks),
        "dated_in_window": dated,
        "fresh": fresh,
        "freshness": (fresh / dated) if dated else None,
    }


def normalize_isrc(isrc: str | None) -> str | None:
    """Upper-cased, stripped ISRC, or ``None`` for an empty value."""
    if not isrc:
        return None
    value = isrc.strip().upper()
    return value or None


def compute_relevance(isrcs, catalog_genres_by_isrc: dict, profile: set) -> dict:
    """Relevance signal: share of catalog-matched ISRCs hitting the profile.

    ``isrcs`` are the playlist ISRCs (normalised + de-duplicated here);
    ``catalog_genres_by_isrc`` maps an UPPER-CASE ISRC to its catalog genres (see
    :func:`load_catalog_genres_by_isrc`); ``profile`` is the set of raw genre
    names of :func:`load_genre_profile`.

    Returns ``{matched, with_genres, relevant, relevance}``:

    * ``matched`` — distinct ISRCs found in the catalog (information only);
    * ``with_genres`` — those of them carrying at least one non-empty genre;
    * ``relevant`` — those of ``with_genres`` with at least one genre in the
      profile;
    * ``relevance`` — ``relevant / with_genres``, ``None`` when ``with_genres``
      is below ``MIN_MATCHED_FOR_RELEVANCE`` (too thin to judge).

    A genre-less catalog row is excluded from the denominator: it carries no
    relevance information, and counting it would drag a relevant playlist down
    while the catalog genre enrichment is still in progress.
    """
    unique = {n for n in (normalize_isrc(i) for i in isrcs) if n}
    matched = 0
    with_genres = 0
    relevant = 0
    for isrc in unique:
        if isrc not in catalog_genres_by_isrc:
            continue
        matched += 1
        genres = [g for g in (catalog_genres_by_isrc[isrc] or ()) if g]
        if not genres:
            continue
        with_genres += 1
        if any(g in profile for g in genres):
            relevant += 1
    return {
        "matched": matched,
        "with_genres": with_genres,
        "relevant": relevant,
        "relevance": (
            relevant / with_genres
            if with_genres >= MIN_MATCHED_FOR_RELEVANCE
            else None
        ),
    }


def decide(freshness_info: dict, relevance_info: dict, fans: int | None) -> str:
    """Decision for a playlist: ``'auto'``, ``'candidate'`` or ``'ignore'``.

    * ``ignore`` when fewer than ``MIN_ADDS`` recent adds or freshness unknown;
    * ``auto`` when freshness >= ``AUTO_MIN_FRESHNESS`` AND relevance >=
      ``AUTO_MIN_RELEVANCE`` AND with_genres >= ``AUTO_MIN_MATCHED`` (the
      genre-bearing matches the relevance was actually computed on, not the raw
      ``matched`` count);
    * ``candidate`` when freshness >= ``CANDIDATE_MIN_FRESHNESS`` AND relevance
      is known AND relevance >= ``CANDIDATE_MIN_RELEVANCE`` AND with_genres >=
      ``CANDIDATE_MIN_WITH_GENRES``;
    * ``ignore`` otherwise — including an unknown relevance (too few matches to
      judge the playlist against the Diggy profile).

    ``fans`` does not gate the decision (it only ranks candidates, see
    :func:`score`); it is part of the signature so a later gate stays local.
    """
    freshness = freshness_info.get("freshness")
    if freshness_info.get("adds_window", 0) < MIN_ADDS or freshness is None:
        return "ignore"
    relevance = relevance_info.get("relevance")
    with_genres = relevance_info.get("with_genres", 0)
    if (
        freshness >= AUTO_MIN_FRESHNESS
        and relevance is not None
        and relevance >= AUTO_MIN_RELEVANCE
        and with_genres >= AUTO_MIN_MATCHED
    ):
        return "auto"
    if (
        freshness >= CANDIDATE_MIN_FRESHNESS
        and relevance is not None
        and relevance >= CANDIDATE_MIN_RELEVANCE
        and with_genres >= CANDIDATE_MIN_WITH_GENRES
    ):
        return "candidate"
    return "ignore"


def score(freshness_info: dict, relevance_info: dict, fans: int | None) -> float:
    """Deterministic ranking score of a candidate, roughly in [0, 1.1].

    ``score = freshness × relevance_factor + fans_bonus`` where:

    * ``freshness`` is 0 when unknown;
    * ``relevance_factor`` is the relevance, or ``UNKNOWN_RELEVANCE_FACTOR``
      (neutral 0.5) when unknown;
    * ``fans_bonus = FANS_BONUS_MAX × min(1, log10(1 + fans) / FANS_LOG_CAP)`` —
      a bounded tie-breaker so audience never outweighs content.

    Rounded to 6 decimals so equal inputs always give equal, comparable scores.
    """
    freshness = freshness_info.get("freshness") or 0.0
    relevance = relevance_info.get("relevance")
    rel_factor = UNKNOWN_RELEVANCE_FACTOR if relevance is None else relevance
    n_fans = max(int(fans or 0), 0)
    fans_bonus = FANS_BONUS_MAX * min(1.0, math.log10(1 + n_fans) / FANS_LOG_CAP)
    return round(freshness * rel_factor + fans_bonus, 6)


def is_low_evaluation(freshness_info: dict) -> bool:
    """A weekly evaluation is "low" when the playlist did not publish fresh
    releases: too few recent adds, unknown freshness, or freshness below the
    candidate floor."""
    freshness = freshness_info.get("freshness")
    return (
        freshness_info.get("adds_window", 0) < MIN_ADDS
        or freshness is None
        or freshness < CANDIDATE_MIN_FRESHNESS
    )


def next_low_streak(previous_streak: int | None, freshness_info: dict) -> int:
    """Consecutive low-evaluation count after this evaluation (low → +1, else 0)."""
    if is_low_evaluation(freshness_info):
        return int(previous_streak or 0) + 1
    return 0


def should_retire(streak: int | None) -> bool:
    """True once an ``auto`` playlist hit ``RETIRE_AFTER_LOW_WEEKS`` low weeks."""
    return int(streak or 0) >= RETIRE_AFTER_LOW_WEEKS


# ── DB loaders (sync Session, read-only) ─────────────────────────────────────


def load_genre_profile(session, *, now: datetime | None = None) -> set[str]:
    """Diggy's genre profile, deduced from the data (no fixed list): the genre
    names of :func:`load_genre_weights`."""
    return set(load_genre_weights(session, now=now))


def load_genre_weights(session, *, now: datetime | None = None) -> dict[str, int]:
    """Diggy's genre profile with each genre's weight (``{genre: weight}``).

    Source tracks = (a) every track in ANY user's library (``user_tracks``) ∪
    (b) every track of a ROOT (``parent_set_id IS NULL``), reliable
    (``set_reliable()``) DJ set dated within ``PROFILE_SETS_WINDOW_DAYS``
    (date = ``coalesce(event_date, played_date)``; an undated set is out).
    Masked tracks (``hidden_reason`` set) are excluded on both sides: a farm
    track must not shape the taste profile.

    Each raw genre (``catalog.genres``) weighs the number of DISTINCT source
    tracks carrying it; a genre is kept when its weight is at least
    ``PROFILE_MIN_SHARE`` of the sum of all genre weights. Counting is done in
    Python so it stays dialect-neutral (``StringArray`` is TEXT[] on PG, JSON on
    SQLite). The weights let a caller rank the profile (C15 lot 2: the Beatport
    genres read first are the heaviest ones).
    """
    from models import CatalogEntry, DJSet, SetTrack, UserTrack
    from sqlalchemy import func, select, union
    from trackid.reliability import set_reliable

    if now is None:
        now = datetime.now(timezone.utc)
    cutoff = (_as_utc(now) - timedelta(days=PROFILE_SETS_WINDOW_DAYS)).date()

    lib_ids = select(UserTrack.catalog_id.label("cid"))
    set_ids = (
        select(SetTrack.catalog_id.label("cid"))
        .join(DJSet, DJSet.id == SetTrack.set_id)
        .where(
            SetTrack.catalog_id.is_not(None),
            DJSet.parent_set_id.is_(None),
            set_reliable(),
            func.coalesce(DJSet.event_date, DJSet.played_date) >= cutoff,
        )
    )
    source_ids = union(lib_ids, set_ids).subquery()

    weights: dict[str, int] = {}
    rows = session.execute(
        select(CatalogEntry.genres).where(
            CatalogEntry.id.in_(select(source_ids.c.cid)),
            CatalogEntry.hidden_reason.is_(None),
        )
    ).scalars()
    for genres in rows:
        for g in set(genres or ()):
            if g:
                weights[g] = weights.get(g, 0) + 1

    total = sum(weights.values())
    if not total:
        return {}
    return {g: w for g, w in weights.items() if w / total >= PROFILE_MIN_SHARE}


def load_catalog_genres_by_isrc(session, isrcs) -> dict[str, list[str]]:
    """Catalog genres of the given ISRCs, keyed by UPPER-CASE ISRC.

    Inputs are normalised (strip + upper) and de-duplicated, then looked up by
    chunks of ``ISRC_CHUNK_SIZE`` with a plain ``Catalog.isrc IN (...)`` — never
    ``upper(isrc)``, which would defeat the unique index ``catalog_isrc_key``.
    Masked rows (``hidden_reason`` set) are skipped. An ISRC absent from the
    result is unknown to the catalog; a matched row without genres maps to [].
    """
    from models import CatalogEntry
    from sqlalchemy import select

    wanted = sorted({n for n in (normalize_isrc(i) for i in isrcs) if n})
    result: dict[str, list[str]] = {}
    for start in range(0, len(wanted), ISRC_CHUNK_SIZE):
        chunk = wanted[start : start + ISRC_CHUNK_SIZE]
        for isrc, genres in session.execute(
            select(CatalogEntry.isrc, CatalogEntry.genres).where(
                CatalogEntry.isrc.in_(chunk),
                CatalogEntry.hidden_reason.is_(None),
            )
        ).all():
            result[isrc.upper()] = list(genres or [])
    return result
