"""Genre-classifier signals for catalog tracks (C16 L5a, sync session, READ-ONLY).

WHY — Diggy classifies the ~441k visible tracks that have no Beatport genre with a
statistical model (logistic regression — invariant #5: no LLM computes it). The model
learns on SIGNALS: for one track, the Beatport genres of the tracks LINKED to it (same
artist, same album, same label, same ISRC registrant, same sets, same DJs, same channel,
same playlists, set neighbours, audio neighbours), plus the Deezer album genre and a few
raw values. The SAME code must compute them at training time (Beatport tracks, in
leave-one-out), for the stock catch-up and every night — this module is that code. It
only COLLECTS: no model, no decision, no write.

Reference: the C16 benchmark (``docs/c16-benchmark/build_signals.py`` /
``add_signals.py`` / ``eval_signals.group_signal``), reproduced here in SQL.

LABELS — a track is "labeled" when ``genre_source = 'beatport'`` AND ``genre_id`` is
set (L3). Only LABELED AND VISIBLE (``hidden_reason IS NULL``) tracks are ever counted
as linked tracks. A masked track passed as input is still returned (filtering the
population is the caller's job), but it never counts for anybody.

LEAVE-ONE-OUT — a key's counts are aggregated ONCE per key (per artist, album, set…)
for the whole batch, then distributed to the tracks; the track's OWN label is then
subtracted as many times as the key counted it. A track that does not count (unlabeled
or masked) is not in the key counts, so the subtraction is a no-op — the result is
therefore exactly the same whether or not the track itself carries a label (tested).

GROUPS — each value is ``{genre_id: count}`` (only positive entries):

* ``artist``        all credited artists (``catalog_artists``) → their other tracks.
* ``artist_main``   artists at ``position = 0`` → tracks where they are at position 0.
* ``artist_feat``   artists at ``position > 0`` → tracks where they are at position > 0
                    (same as the benchmark: both sides of the key use the same filter).
* ``album``         ``catalog_albums`` siblings.
* ``album_label``   the Deezer ALBUM's label, normalised like the benchmark's
                    ``norm_label`` — NEVER ``catalog.label``, which is Beatport-sourced
                    on labeled rows (leak).
* ``isrc_reg``      first 5 characters of the ISRC, upper-cased (country + registrant).
* ``set``           the other tracks of the same sets.
* ``set_dj``        the tracks of every set of the DJs (``set_artists``) of the track's sets.
* ``set_channel``   ``sets.channel_canonical`` of the track's sets.
* ``playlist``      ``radar_tracks.watched_entity_id``.
* ``artist_as_dj``  what the track's artists play when they are a set's DJ.
* ``artist_mates``  every track played in the sets that contain a track of the
                    track's artists (summed over sets, like the benchmark's sparse
                    product: a track in 3 such sets counts 3 times).
* ``set_neighbours`` ``{genre_id: weight}``: ``1/d`` for each labeled track at ±1, ±2,
                    ±3 RANKS in the same set (ranks over the set's linked lines ordered
                    by ``position``; never across two sets; the track's own other
                    occurrences excluded).

Retained sets (every set-based group, ``n_sets``): ``source <> 'virtual'`` and reliable
(``set_reliable_sql``), like the benchmark — children are NOT folded into roots.

Deviations from the benchmark (documented choices, measured impact negligible):

* every (track, key) pair and every key count is DISTINCT (a track credited twice to
  the same artist under two roles counts once);
* ISRC: empty strings are ignored (the benchmark would group every ``''`` together);
* ``set_channel``: an empty ``channel_canonical`` is ignored too;
* ``album_label``: the normalisation runs in SQL (``lower``/``trim``/suffix strip) —
  ``trim`` removes spaces only (Python's ``strip`` removes every whitespace) and
  SQLite's ``lower`` is ASCII-only; both sides of the key use the same expression, so
  the signal stays self-consistent;
* the set-neighbour ranks are computed over every linked line of the set (masked or
  unlabeled tracks still occupy a rank but never count), with ``position`` then the
  row id as order — the benchmark's dump order.

Other fields of a record: ``knn`` (opt-in, PG only), ``deezer_album_genres``,
``n_sets``, ``raw`` (untransformed values) and ``label``.

All statements run SEQUENTIALLY on the one session (never concurrently). Ids are
processed in chunks of ``CHUNK_SIZE``.
"""

from collections import defaultdict

from sqlalchemy import bindparam, select, text

# Ids per round of queries (bounded IN lists, both dialects).
CHUNK_SIZE = 1000

# The KNN fetches this many times ``knn_k`` raw neighbours, then keeps the first
# ``knn_k`` labeled + visible ones (an HNSW scan filtered in SQL returns fewer rows).
KNN_OVERFETCH = 3

# pgvector's default ``hnsw.ef_search`` (40) caps what an HNSW index scan returns:
# with ``LIMIT k × KNN_OVERFETCH`` above it the query silently gets ≤40 rows. The KNN
# raises it for its own transaction (``SET LOCAL``) to at least the rows it asks for.
HNSW_EF_SEARCH_DEFAULT = 40


def _raise_ef_search(session, wanted):
    """``SET LOCAL hnsw.ef_search`` ≥ ``wanted`` on PostgreSQL (no-op elsewhere).

    ``SET LOCAL`` only lasts until the end of the current transaction, so it is
    re-issued at every KNN call (a caller committing between batches resets it)."""
    if session.get_bind().dialect.name != "postgresql":
        return
    value = max(int(wanted), HNSW_EF_SEARCH_DEFAULT)
    # Integer interpolated (SET takes no bind parameter), never user input.
    session.execute(text(f"SET LOCAL hnsw.ef_search = {value}"))


# Set-neighbour window (ranks on each side).
NEIGHBOUR_SPAN = 3

GROUP_NAMES = (
    "artist",
    "artist_main",
    "artist_feat",
    "album",
    "album_label",
    "isrc_reg",
    "set",
    "set_dj",
    "set_channel",
    "playlist",
    "artist_as_dj",
    "artist_mates",
    "set_neighbours",
)

# Album-label suffixes stripped by the benchmark's norm_label (one, optional dot).
_LABEL_SUFFIXES = ("records", "recordings", "music", "ltd", "limited", "inc", "digital")


def _labeled(alias="c"):
    """Raw-SQL predicate: a counted linked track (labeled Beatport AND visible)."""
    return (
        f"{alias}.genre_source = 'beatport' AND {alias}.genre_id IS NOT NULL "
        f"AND {alias}.hidden_reason IS NULL"
    )


def _good_set(alias="s"):
    """Raw-SQL predicate: a retained set (real, reliable)."""
    from trackid.reliability import set_reliable_sql

    return f"{alias}.source <> 'virtual' AND {set_reliable_sql(alias)}"


def _norm_label_sql(col):
    """SQL twin of the benchmark's ``norm_label`` (dialect-neutral).

    ``lower(trim(label))`` minus ONE trailing `` <suffix>`` / `` <suffix>.``, then
    right-trimmed; an empty result is NULL.
    """
    x = f"lower(trim({col}))"
    whens = []
    for suf in _LABEL_SUFFIXES:
        for tail in (suf + ".", suf):
            n = len(tail) + 1  # the leading space
            whens.append(
                f"WHEN {x} LIKE '% {tail}' THEN rtrim(substr({x}, 1, length({x}) - {n}))"
            )
    return f"NULLIF(CASE {' '.join(whens)} ELSE {x} END, '')"


def norm_label(value):
    """Python mirror of :func:`_norm_label_sql` (tests, diagnostics)."""
    if not isinstance(value, str):
        return None
    x = value.strip(" ").lower()
    for suf in _LABEL_SUFFIXES:
        for tail in (suf + ".", suf):
            if x.endswith(" " + tail):
                x = x[: -(len(tail) + 1)].rstrip(" ")
                return x or None
    return x or None


def _isrc_reg_sql(alias="c"):
    return f"upper(substr({alias}.isrc, 1, 5))"


# ── per-group SQL: (pairs, counts) ─────────────────────────────────────────────
# ``pairs``  → rows (catalog_id, key) for the batch ids (:ids).
# ``counts`` → rows (key, genre_id, n) over counted members, for the batch's keys.


def _artist_sql(pos_filter):
    pairs = (
        "SELECT DISTINCT ca.catalog_id, ca.artist_id FROM catalog_artists ca "
        f"WHERE ca.catalog_id IN :ids{pos_filter.format(a='ca')}"
    )
    counts = (
        "SELECT ca.artist_id, c.genre_id, COUNT(DISTINCT c.id) "
        "FROM catalog_artists ca JOIN catalog c ON c.id = ca.catalog_id "
        "WHERE ca.artist_id IN (SELECT ca0.artist_id FROM catalog_artists ca0 "
        f"WHERE ca0.catalog_id IN :ids{pos_filter.format(a='ca0')})"
        f"{pos_filter.format(a='ca')} AND {_labeled()} "
        "GROUP BY ca.artist_id, c.genre_id"
    )
    return pairs, counts


def _album_sql():
    pairs = (
        "SELECT DISTINCT cal.catalog_id, cal.album_id FROM catalog_albums cal "
        "WHERE cal.catalog_id IN :ids"
    )
    counts = (
        "SELECT cal.album_id, c.genre_id, COUNT(DISTINCT c.id) "
        "FROM catalog_albums cal JOIN catalog c ON c.id = cal.catalog_id "
        "WHERE cal.album_id IN (SELECT cal0.album_id FROM catalog_albums cal0 "
        f"WHERE cal0.catalog_id IN :ids) AND {_labeled()} "
        "GROUP BY cal.album_id, c.genre_id"
    )
    return pairs, counts


def _album_label_sql():
    norm_a = _norm_label_sql("a.label")
    norm_a0 = _norm_label_sql("a0.label")
    pairs = (
        f"SELECT DISTINCT cal.catalog_id, {norm_a} AS k FROM catalog_albums cal "
        "JOIN albums a ON a.id = cal.album_id "
        f"WHERE cal.catalog_id IN :ids AND {norm_a} IS NOT NULL"
    )
    counts = (
        "SELECT la.k, c.genre_id, COUNT(DISTINCT c.id) FROM "
        f"(SELECT a.id AS album_id, {norm_a} AS k FROM albums a "
        "WHERE a.label IS NOT NULL) la "
        "JOIN catalog_albums cal ON cal.album_id = la.album_id "
        "JOIN catalog c ON c.id = cal.catalog_id "
        f"WHERE la.k IN (SELECT {norm_a0} FROM catalog_albums cal0 "
        "JOIN albums a0 ON a0.id = cal0.album_id WHERE cal0.catalog_id IN :ids) "
        f"AND {_labeled()} GROUP BY la.k, c.genre_id"
    )
    return pairs, counts


def _isrc_sql():
    pairs = (
        f"SELECT c.id, {_isrc_reg_sql('c')} FROM catalog c "
        "WHERE c.id IN :ids AND c.isrc IS NOT NULL AND c.isrc <> ''"
    )
    counts = (
        f"SELECT {_isrc_reg_sql('c')} AS k, c.genre_id, COUNT(*) FROM catalog c "
        f"WHERE {_labeled()} AND c.isrc IS NOT NULL AND c.isrc <> '' "
        f"AND {_isrc_reg_sql('c')} IN (SELECT {_isrc_reg_sql('c0')} FROM catalog c0 "
        "WHERE c0.id IN :ids AND c0.isrc IS NOT NULL AND c0.isrc <> '') "
        f"GROUP BY {_isrc_reg_sql('c')}, c.genre_id"
    )
    return pairs, counts


def _track_sets_subquery(col):
    """``SELECT <col>`` over the retained sets containing a batch track."""
    return (
        f"SELECT {col} FROM set_tracks st0 JOIN sets s0 ON s0.id = st0.set_id "
        f"WHERE st0.catalog_id IN :ids AND {_good_set('s0')}"
    )


def _set_sql():
    pairs = (
        "SELECT DISTINCT st.catalog_id, st.set_id FROM set_tracks st "
        f"JOIN sets s ON s.id = st.set_id WHERE st.catalog_id IN :ids AND {_good_set()}"
    )
    counts = (
        "SELECT st.set_id, c.genre_id, COUNT(DISTINCT c.id) FROM set_tracks st "
        "JOIN catalog c ON c.id = st.catalog_id "
        f"WHERE st.set_id IN ({_track_sets_subquery('st0.set_id')}) AND {_labeled()} "
        "GROUP BY st.set_id, c.genre_id"
    )
    return pairs, counts


def _dj_counts_sql(keys_subquery):
    """Per DJ artist: distinct counted tracks played in the retained sets they DJ."""
    return (
        "SELECT sa.artist_id, c.genre_id, COUNT(DISTINCT c.id) FROM set_artists sa "
        "JOIN sets s ON s.id = sa.set_id JOIN set_tracks st ON st.set_id = sa.set_id "
        "JOIN catalog c ON c.id = st.catalog_id "
        f"WHERE sa.artist_id IN ({keys_subquery}) AND {_good_set()} AND {_labeled()} "
        "GROUP BY sa.artist_id, c.genre_id"
    )


def _set_dj_sql():
    pairs = (
        "SELECT DISTINCT st.catalog_id, sa.artist_id FROM set_tracks st "
        "JOIN sets s ON s.id = st.set_id JOIN set_artists sa ON sa.set_id = st.set_id "
        f"WHERE st.catalog_id IN :ids AND {_good_set()}"
    )
    keys = (
        "SELECT sa0.artist_id FROM set_tracks st0 JOIN sets s0 ON s0.id = st0.set_id "
        "JOIN set_artists sa0 ON sa0.set_id = st0.set_id "
        f"WHERE st0.catalog_id IN :ids AND {_good_set('s0')}"
    )
    return pairs, _dj_counts_sql(keys)


def _set_channel_sql():
    pairs = (
        "SELECT DISTINCT st.catalog_id, s.channel_canonical FROM set_tracks st "
        "JOIN sets s ON s.id = st.set_id WHERE st.catalog_id IN :ids "
        f"AND {_good_set()} AND s.channel_canonical IS NOT NULL "
        "AND s.channel_canonical <> ''"
    )
    counts = (
        "SELECT s.channel_canonical, c.genre_id, COUNT(DISTINCT c.id) FROM sets s "
        "JOIN set_tracks st ON st.set_id = s.id JOIN catalog c ON c.id = st.catalog_id "
        f"WHERE s.channel_canonical IN ({_track_sets_subquery('s0.channel_canonical')}) "
        f"AND {_good_set()} AND {_labeled()} "
        "GROUP BY s.channel_canonical, c.genre_id"
    )
    return pairs, counts


def _playlist_sql():
    pairs = (
        "SELECT DISTINCT rt.catalog_id, rt.watched_entity_id FROM radar_tracks rt "
        "WHERE rt.catalog_id IN :ids"
    )
    counts = (
        "SELECT rt.watched_entity_id, c.genre_id, COUNT(DISTINCT c.id) "
        "FROM radar_tracks rt JOIN catalog c ON c.id = rt.catalog_id "
        "WHERE rt.watched_entity_id IN (SELECT rt0.watched_entity_id "
        f"FROM radar_tracks rt0 WHERE rt0.catalog_id IN :ids) AND {_labeled()} "
        "GROUP BY rt.watched_entity_id, c.genre_id"
    )
    return pairs, counts


def _artist_as_dj_counts_sql():
    return _dj_counts_sql(
        "SELECT ca0.artist_id FROM catalog_artists ca0 WHERE ca0.catalog_id IN :ids"
    )


def _artist_mates_counts_sql():
    """Per artist of the batch: sum over the retained sets containing one of its
    VISIBLE tracks of that set's distinct counted tracks (benchmark ``A @ set_counts``)."""
    return (
        "SELECT asets.artist_id, sc.genre_id, SUM(sc.n) FROM "
        "(SELECT DISTINCT ca.artist_id, st.set_id FROM catalog_artists ca "
        "JOIN catalog c0 ON c0.id = ca.catalog_id AND c0.hidden_reason IS NULL "
        "JOIN set_tracks st ON st.catalog_id = ca.catalog_id "
        "JOIN sets s ON s.id = st.set_id "
        "WHERE ca.artist_id IN (SELECT ca1.artist_id FROM catalog_artists ca1 "
        f"WHERE ca1.catalog_id IN :ids) AND {_good_set()}) asets "
        "JOIN (SELECT st2.set_id, c.genre_id, COUNT(DISTINCT c.id) AS n "
        "FROM set_tracks st2 JOIN catalog c ON c.id = st2.catalog_id "
        f"WHERE {_labeled()} AND st2.set_id IN "
        "(SELECT st3.set_id FROM catalog_artists ca3 "
        "JOIN catalog c3 ON c3.id = ca3.catalog_id AND c3.hidden_reason IS NULL "
        "JOIN set_tracks st3 ON st3.catalog_id = ca3.catalog_id "
        "WHERE ca3.artist_id IN (SELECT ca4.artist_id FROM catalog_artists ca4 "
        "WHERE ca4.catalog_id IN :ids)) "
        "GROUP BY st2.set_id, c.genre_id) sc ON sc.set_id = asets.set_id "
        "GROUP BY asets.artist_id, sc.genre_id"
    )


def _neighbours_sql():
    return (
        "WITH ts AS (SELECT DISTINCT st0.set_id FROM set_tracks st0 "
        "JOIN sets s0 ON s0.id = st0.set_id "
        f"WHERE st0.catalog_id IN :ids AND {_good_set('s0')}), "
        "r AS (SELECT st.set_id, st.catalog_id, ROW_NUMBER() OVER "
        "(PARTITION BY st.set_id ORDER BY st.position, st.id) AS rn "
        "FROM set_tracks st WHERE st.catalog_id IS NOT NULL "
        "AND st.set_id IN (SELECT set_id FROM ts)) "
        "SELECT ra.catalog_id, c.genre_id, ABS(ra.rn - rb.rn) AS d "
        "FROM r ra JOIN r rb ON rb.set_id = ra.set_id "
        f"AND rb.rn BETWEEN ra.rn - {NEIGHBOUR_SPAN} AND ra.rn + {NEIGHBOUR_SPAN} "
        "AND rb.rn <> ra.rn "
        "JOIN catalog c ON c.id = rb.catalog_id "
        f"WHERE ra.catalog_id IN :ids AND rb.catalog_id <> ra.catalog_id AND {_labeled()}"
    )


def _run(session, sql, ids):
    stmt = text(sql).bindparams(bindparam("ids", expanding=True))
    return session.execute(stmt, {"ids": list(ids)}).all()


def _pairs(session, sql, ids):
    out = defaultdict(set)
    for cid, key in _run(session, sql, ids):
        if key is not None:
            out[cid].add(key)
    return out


def _counts(session, sql, ids):
    out = defaultdict(dict)
    for key, genre_id, n in _run(session, sql, ids):
        if key is not None and genre_id is not None:
            out[key][genre_id] = out[key].get(genre_id, 0) + int(n)
    return out


def _distribute(pairs, counts, self_genre, self_weight=None):
    """``{cid: {genre: n}}`` = sum of the key counts minus the track's own label.

    ``self_genre[cid]`` is the track's genre when it COUNTS (labeled + visible), else
    absent. ``self_weight(cid, key)`` = how many times the key counted the track
    (default 1: the track is a member of its own key by construction).
    """
    out = {}
    for cid, keys in pairs.items():
        acc = defaultdict(int)
        own = self_genre.get(cid)
        for key in keys:
            for g, n in counts.get(key, {}).items():
                acc[g] += n
            if own is not None:
                acc[own] -= 1 if self_weight is None else self_weight(cid, key)
        out[cid] = {g: n for g, n in acc.items() if n > 0}
    return out


def _load_rows(session, ids):
    from models import CatalogEntry

    rows = session.execute(
        select(
            CatalogEntry.id,
            CatalogEntry.title,
            CatalogEntry.bpm,
            CatalogEntry.bpm_source,
            CatalogEntry.duration_ms,
            CatalogEntry.release_date,
            CatalogEntry.deezer_id,
            CatalogEntry.genre_source,
            CatalogEntry.genre_id,
            CatalogEntry.sub_genre_id,
            CatalogEntry.hidden_reason,
        ).where(CatalogEntry.id.in_(list(ids)))
    ).all()
    return {r.id: r for r in rows}


def _embedded_ids(session, ids):
    from models import MODEL_NAME, MODEL_VERSION, TrackEmbedding

    return set(
        session.execute(
            select(TrackEmbedding.catalog_id).where(
                TrackEmbedding.catalog_id.in_(list(ids)),
                TrackEmbedding.model_name == MODEL_NAME,
                TrackEmbedding.model_version == MODEL_VERSION,
            )
        ).scalars()
    )


def _album_genres(session, ids):
    """``{cid: [genres]}`` ordered union, ``None`` when no album was read."""
    from models import Album, CatalogAlbum

    rows = session.execute(
        select(CatalogAlbum.catalog_id, Album.deezer_genres)
        .join(Album, Album.id == CatalogAlbum.album_id)
        .where(CatalogAlbum.catalog_id.in_(list(ids)))
        .order_by(CatalogAlbum.catalog_id, Album.id)
    ).all()
    out = {}
    for cid, genres in rows:
        if genres is None:
            out.setdefault(cid, None)
            continue
        cur = out.get(cid) or []
        for g in genres:
            if g not in cur:
                cur.append(g)
        out[cid] = cur
    return out


def _knn(session, embedded, k):
    """``{cid: [genre_id, …]}`` — first ``k`` labeled + visible audio neighbours."""
    from models import MODEL_NAME, MODEL_VERSION, CatalogEntry, TrackEmbedding

    out = {}
    if not embedded:
        return out
    _raise_ef_search(session, k * KNN_OVERFETCH)
    for cid in sorted(embedded):
        seed = session.execute(
            select(TrackEmbedding.embedding).where(
                TrackEmbedding.catalog_id == cid,
                TrackEmbedding.model_name == MODEL_NAME,
                TrackEmbedding.model_version == MODEL_VERSION,
            )
        ).scalar_one_or_none()
        if seed is None:
            continue
        dist = TrackEmbedding.embedding.cosine_distance(seed)
        rows = session.execute(
            select(
                CatalogEntry.genre_source,
                CatalogEntry.genre_id,
                CatalogEntry.hidden_reason,
            )
            .select_from(TrackEmbedding)
            .join(CatalogEntry, CatalogEntry.id == TrackEmbedding.catalog_id)
            .where(
                TrackEmbedding.model_name == MODEL_NAME,
                TrackEmbedding.model_version == MODEL_VERSION,
                TrackEmbedding.catalog_id != cid,
            )
            .order_by(dist)
            .limit(k * KNN_OVERFETCH)
        ).all()
        out[cid] = [
            r.genre_id
            for r in rows
            if r.genre_source == "beatport"
            and r.genre_id is not None
            and r.hidden_reason is None
        ][:k]
    return out


def _counts_self(row):
    """The track's genre when it counts as a linked track, else None."""
    if (
        row.genre_source == "beatport"
        and row.genre_id is not None
        and row.hidden_reason is None
    ):
        return row.genre_id
    return None


def _collect_chunk(session, ids, *, with_knn, knn_k, use_knn):
    rows = _load_rows(session, ids)
    ids = [i for i in ids if i in rows]
    if not ids:
        return {}
    self_genre = {cid: g for cid, r in rows.items() if (g := _counts_self(r)) is not None}

    groups = {}
    for name, pos in (("artist", ""), ("artist_main", " AND {a}.position = 0"),
                      ("artist_feat", " AND {a}.position > 0")):
        p_sql, c_sql = _artist_sql(pos)
        pairs = _pairs(session, p_sql, ids)
        groups[name] = _distribute(pairs, _counts(session, c_sql, ids), self_genre)
        if name == "artist":
            artist_pairs = pairs

    for name, builder in (
        ("album", _album_sql),
        ("album_label", _album_label_sql),
        ("isrc_reg", _isrc_sql),
        ("set", _set_sql),
        ("set_dj", _set_dj_sql),
        ("set_channel", _set_channel_sql),
        ("playlist", _playlist_sql),
    ):
        p_sql, c_sql = builder()
        pairs = _pairs(session, p_sql, ids)
        if name == "set":
            set_pairs = pairs
        elif name == "set_dj":
            dj_pairs = pairs
        groups[name] = _distribute(pairs, _counts(session, c_sql, ids), self_genre)

    # artist_as_dj: the key counted the track only if the track was played in a
    # retained set where that artist is DJ.
    groups["artist_as_dj"] = _distribute(
        artist_pairs,
        _counts(session, _artist_as_dj_counts_sql(), ids),
        self_genre,
        lambda cid, key: 1 if key in dj_pairs.get(cid, ()) else 0,
    )
    # artist_mates: the key counted the track once per retained set containing it.
    groups["artist_mates"] = _distribute(
        artist_pairs,
        _counts(session, _artist_mates_counts_sql(), ids),
        self_genre,
        lambda cid, key: len(set_pairs.get(cid, ())),
    )

    neighbours = defaultdict(lambda: defaultdict(float))
    for cid, genre_id, d in _run(session, _neighbours_sql(), ids):
        neighbours[cid][genre_id] += 1.0 / int(d)

    embedded = _embedded_ids(session, ids)
    album_genres = _album_genres(session, ids)
    knn = _knn(session, embedded, knn_k) if (with_knn and use_knn) else {}

    out = {}
    for cid in ids:
        r = rows[cid]
        rec_groups = {name: groups[name].get(cid, {}) for name in GROUP_NAMES[:-1]}
        rec_groups["set_neighbours"] = dict(neighbours.get(cid, {}))
        has_emb = cid in embedded
        out[cid] = {
            "groups": rec_groups,
            "knn": (knn.get(cid) if has_emb else None) if (with_knn and use_knn) else None,
            "deezer_album_genres": album_genres.get(cid),
            "n_sets": len(set_pairs.get(cid, ())),
            "raw": {
                "bpm": r.bpm,
                "bpm_source": r.bpm_source,
                "duration_ms": r.duration_ms,
                "release_date": r.release_date.isoformat() if r.release_date else None,
                "title": r.title,
                "has_deezer": bool(r.deezer_id and str(r.deezer_id).isdigit()),
                "has_embedding": has_emb,
            },
            "label": (
                {"genre_id": r.genre_id, "sub_genre_id": r.sub_genre_id}
                if r.genre_source == "beatport" and r.genre_id is not None
                else None
            ),
        }
    return out


def collect_signals(session, catalog_ids, *, with_knn=False, knn_k=20):
    """Raw classifier signals of ``catalog_ids`` → ``{catalog_id: record}``.

    Unknown ids are absent from the result; masked ids are returned (they just never
    count as linked tracks). ``with_knn`` turns on the audio KNN (one pgvector query
    per embedded track, ~0.6 s each — opt-in); it is ``None`` on any non-PostgreSQL
    dialect, for a track without embedding, or when ``with_knn`` is False.
    READ-ONLY: never writes, flushes nor commits.
    """
    ids = sorted({int(i) for i in catalog_ids})
    use_knn = session.get_bind().dialect.name == "postgresql"
    out = {}
    for start in range(0, len(ids), CHUNK_SIZE):
        chunk = ids[start : start + CHUNK_SIZE]
        out.update(
            _collect_chunk(session, chunk, with_knn=with_knn, knn_k=knn_k, use_knn=use_knn)
        )
    return out
