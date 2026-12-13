"""Dominant genre family of sets and artists (C16 L8) — sync session.

WHY — every track now carries a canonical family (``catalog.genre_family``, set by
Beatport, the admin or the C16 model; NULL = unclassified). The product filters sets
and artists by family and hides the « mostly Autre » ones by default, so each set and
artist gets ONE dominant family in ``sets.genre_family`` / ``artists.genre_family``
(columns created empty by L1, filled here).

Rule (one threshold): among the CLASSIFIED tracks (family not NULL) of a set or an
artist, the most frequent family wins when its share is ``>= GENRE_FAMILY_MIN_SHARE``
(default 0.5) AND there are at least ``GENRE_FAMILY_MIN_TRACKS`` (default 3) classified
tracks; otherwise NULL (mixed, or too little information → never hidden). With 0.5,
``genre_family = 'other'`` ⇔ « mostly Autre ».

Tie-break (deterministic): among the families sharing the top count, the first in
:data:`workers.genre_families.FAMILY_ORDER` wins — ``other`` is LAST there, so a tie
never hides a set/artist; a family unknown to that order (a value written before a
taxonomy change) ranks after every known one, alphabetically.

Counted tracks: VISIBLE (``catalog.hidden_reason IS NULL`` — same convention as the
rest of the chantier: genre metrics, genre signals) and classified; a track is counted
once per set / per artist (``COUNT(DISTINCT catalog.id)``).

Sets: EVERY set (roots, children, virtual parents) is computed from its OWN
``set_tracks`` — a virtual parent carries its own rebuilt tracklist
(``set_dedup_service.materialize_parent`` deletes then re-copies the children's lines
onto the parent), so no folding is needed. A YouTube set without a tracklist, or a set
whose tracks are all unclassified/masked, gets NULL.

Artists: their own visible classified tracks through ``catalog_artists``; when they
have FEWER than ``min_tracks`` of those, fall back on the tracks played in the sets
they DJ (``set_artists.role = 'dj'``), ROOTS ONLY (``parent_set_id IS NULL`` — a
virtual parent is a root and copies its children's DJ links, so roots-only never
counts a performance twice) and RELIABLE (``set_reliable_sql``), each track counted
once per artist. The fallback REPLACES the own counts (it never sums them). Masked
artists (``artists.hidden_reason``) are computed like the others — the column stays
right, display already filters them.

Writes: one grouped SQL pass per source, the decision in Python, then UPDATE of the
rows whose value CHANGES only (including a move to NULL), grouped by target value and
chunked — an unchanged row is never rewritten (autovacuum churn, AV10). Only the rows
currently non-NULL are loaded to detect a move to NULL. Never commits (the caller owns
the transaction).
"""

import os
from collections import Counter

from sqlalchemy import bindparam, text
from workers.genre_families import FAMILY_ORDER

DEFAULT_MIN_SHARE = 0.5
DEFAULT_MIN_TRACKS = 3
UPDATE_CHUNK = 1000

_ORDER_RANK = {family: i for i, family in enumerate(FAMILY_ORDER)}


def read_thresholds():
    """``(min_share, min_tracks)`` read from the env at each call.

    An unreadable or out-of-range value falls back to the default: a share must be in
    ``(0, 1]``, a track minimum ``>= 1``.
    """
    try:
        min_share = float(os.environ.get("GENRE_FAMILY_MIN_SHARE", DEFAULT_MIN_SHARE))
    except ValueError:
        min_share = DEFAULT_MIN_SHARE
    if not 0 < min_share <= 1:
        min_share = DEFAULT_MIN_SHARE
    try:
        min_tracks = int(os.environ.get("GENRE_FAMILY_MIN_TRACKS", DEFAULT_MIN_TRACKS))
    except ValueError:
        min_tracks = DEFAULT_MIN_TRACKS
    if min_tracks < 1:
        min_tracks = DEFAULT_MIN_TRACKS
    return min_share, min_tracks


def _tie_key(family):
    return (_ORDER_RANK.get(family, len(_ORDER_RANK)), family)


def dominant_family(counts, *, min_share, min_tracks):
    """Dominant family of ``{family: n_classified_tracks}``, or None. PURE.

    None when there are fewer than ``min_tracks`` classified tracks or when the top
    family's share is below ``min_share``. Ties → :data:`FAMILY_ORDER` order
    (``other`` last). Zero/negative counts and a None key are ignored.
    """
    clean = {f: int(n) for f, n in (counts or {}).items() if f and n and n > 0}
    total = sum(clean.values())
    if total == 0 or total < min_tracks:
        return None
    top = max(clean.values())
    winner = min((f for f, n in clean.items() if n == top), key=_tie_key)
    if top / total < min_share:
        return None
    return winner


def _visible_classified(alias="c"):
    return f"{alias}.genre_family IS NOT NULL AND {alias}.hidden_reason IS NULL"


def _grouped_counts(session, sql):
    """``{entity_id: {family: n}}`` from rows ``(entity_id, family, n)``."""
    out = {}
    for entity_id, family, n in session.execute(text(sql)).all():
        out.setdefault(int(entity_id), {})[family] = int(n)
    return out


def _apply_changes(session, table, decisions, current):
    """UPDATE ``table.genre_family`` for the rows whose value changes; return the count.

    ``decisions`` = ``{id: family|None}`` for the evaluated rows, ``current`` =
    ``{id: family}`` for the rows currently non-NULL. A currently non-NULL row absent
    from ``decisions`` moves to NULL.
    """
    by_target = {}
    for entity_id, family in decisions.items():
        if current.get(entity_id) != family:
            by_target.setdefault(family, []).append(entity_id)
    for entity_id in current:
        if entity_id not in decisions:
            by_target.setdefault(None, []).append(entity_id)

    set_stmt = text(
        f"UPDATE {table} SET genre_family = :family WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    null_stmt = text(
        f"UPDATE {table} SET genre_family = NULL WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    changed = 0
    for family, ids in by_target.items():
        ids.sort()
        for i in range(0, len(ids), UPDATE_CHUNK):
            chunk = ids[i : i + UPDATE_CHUNK]
            if family is None:
                session.execute(null_stmt, {"ids": chunk})
            else:
                session.execute(set_stmt, {"family": family, "ids": chunk})
            changed += len(chunk)
    return changed


def _current_non_null(session, table):
    rows = session.execute(
        text(f"SELECT id, genre_family FROM {table} WHERE genre_family IS NOT NULL")
    ).all()
    return {int(i): f for i, f in rows}


def _new_stats():
    return {"evaluated": 0, "by_family": {}, "null": 0, "changed": 0}


def _tally(stats, decisions):
    stats["evaluated"] = len(decisions)
    by_family = Counter(f for f in decisions.values() if f is not None)
    stats["by_family"] = {f: by_family[f] for f in sorted(by_family, key=_tie_key)}
    stats["null"] = sum(1 for f in decisions.values() if f is None)


def recompute_set_families(session):
    """Recompute ``sets.genre_family`` for every set; return stats. Never commits.

    ``evaluated`` = sets with at least one visible classified track; ``null`` = those
    left NULL by the rule (sets without any such track are NULL too, and only show up
    in ``changed`` when they lose a former value).
    """
    min_share, min_tracks = read_thresholds()
    counts = _grouped_counts(
        session,
        "SELECT st.set_id, c.genre_family, COUNT(DISTINCT c.id) "
        "FROM set_tracks st JOIN catalog c ON c.id = st.catalog_id "
        f"WHERE {_visible_classified()} "
        "GROUP BY st.set_id, c.genre_family",
    )
    decisions = {
        set_id: dominant_family(fam, min_share=min_share, min_tracks=min_tracks)
        for set_id, fam in counts.items()
    }
    stats = _new_stats()
    _tally(stats, decisions)
    stats["changed"] = _apply_changes(
        session, "sets", decisions, _current_non_null(session, "sets")
    )
    return stats


def recompute_artist_families(session):
    """Recompute ``artists.genre_family`` for every artist; return stats. Never commits.

    Own visible classified tracks first; under ``min_tracks`` of them, the DJ fallback
    (roots-only reliable sets) replaces them. ``fallback_dj`` counts the artists
    decided on their DJ sets.
    """
    from trackid.reliability import set_reliable_sql

    min_share, min_tracks = read_thresholds()
    own = _grouped_counts(
        session,
        "SELECT ca.artist_id, c.genre_family, COUNT(DISTINCT c.id) "
        "FROM catalog_artists ca JOIN catalog c ON c.id = ca.catalog_id "
        f"WHERE {_visible_classified()} "
        "GROUP BY ca.artist_id, c.genre_family",
    )
    dj = _grouped_counts(
        session,
        "SELECT sa.artist_id, c.genre_family, COUNT(DISTINCT c.id) "
        "FROM set_artists sa "
        "JOIN sets s ON s.id = sa.set_id "
        "JOIN set_tracks st ON st.set_id = s.id "
        "JOIN catalog c ON c.id = st.catalog_id "
        "WHERE sa.role = 'dj' AND s.parent_set_id IS NULL "
        f"AND {set_reliable_sql('s')} AND {_visible_classified()} "
        "GROUP BY sa.artist_id, c.genre_family",
    )
    decisions = {}
    fallback = 0
    for artist_id in set(own) | set(dj):
        counts = own.get(artist_id, {})
        if sum(counts.values()) < min_tracks and artist_id in dj:
            counts = dj[artist_id]
            fallback += 1
        decisions[artist_id] = dominant_family(
            counts, min_share=min_share, min_tracks=min_tracks
        )
    stats = _new_stats()
    _tally(stats, decisions)
    stats["fallback_dj"] = fallback
    stats["changed"] = _apply_changes(
        session, "artists", decisions, _current_non_null(session, "artists")
    )
    return stats
