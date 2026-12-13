"""C16 L6 — shared chain signals → decision → write (workers/genre_classify).

A small hand-written model (calque of test_genre_classifier) drives the decision
through the audio votes: A = identity on the ``knn:<id>`` counts, B = sigmoid(10 *
p_open - 5). On SQLite ``collect_signals`` never runs the KNN, so the votes come from
``knn_by_id``:

* 20 × class 10           → electronic, fine genre 10 (house);
* 20 × class 13 (Open)    → « Autre »;
* 10 × 10 + 10 × 13       → unclassified (p_other ≈ 0.5);
* no vote (None)          → electronic, family only (house: 2/3 of the electronic mass).
"""

import itertools
import os
import sys
from datetime import datetime, timezone

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from models import Album, CatalogAlbum, CatalogEntry  # noqa: E402
from workers import genre_classifier as gc  # noqa: E402
from workers.genre_classify import classify_tracks, merge_stats, new_stats  # noqa: E402

NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
CLASSES = [10, 11, 12, 13]
FINE = [10] * 20
OPEN = [13] * 20
MIXED = [10] * 10 + [13] * 10
_seq = itertools.count(1)


def make_model():
    spec = gc.build_spec(
        [
            {"taxonomy_id": 10, "beatport_id": 5, "family": "house"},
            {"taxonomy_id": 11, "beatport_id": 12, "family": "house"},
            {"taxonomy_id": 12, "beatport_id": 6, "family": "techno"},
            {"taxonomy_id": 13, "beatport_id": 107, "family": "other"},
        ],
        [0.4, 0.2, 0.3, 0.1],
    )
    return {
        "format": gc.MODEL_FORMAT,
        "version": gc.MODEL_VERSION,
        "featurize": spec,
        "model_a": {
            "features": [f"knn:{g}" for g in CLASSES],
            "mean": [0.0] * 4,
            "scale": [1.0] * 4,
            "coef": [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)],
            "intercept": [0.0] * 4,
        },
        "model_b": {
            "features": ["model_p_open"],
            "mean": [0.0],
            "scale": [1.0],
            "coef": [10.0],
            "intercept": -5.0,
        },
        "thresholds": {"binary_min": 0.8, "fine_min": 0.6, "family_min": 0.6},
    }


@pytest.fixture(autouse=True)
def _no_threshold_env(monkeypatch):
    for env in ("GENRE_MODEL_BINARY_MIN", "GENRE_MODEL_FINE_MIN", "GENRE_MODEL_FAMILY_MIN"):
        monkeypatch.delenv(env, raising=False)


def track(s, **kw):
    n = next(_seq)
    c = CatalogEntry(title=f"gc{n}", artist=f"ga{n}", normalized_key=f"gc-{n}", **kw)
    s.add(c)
    s.flush()
    return c


def genre_block(c):
    return (c.genre_id, c.sub_genre_id, c.genre_family, c.genre_detail,
            c.genre_source, c.genre_confidence, bool(c.genre_forced))


def test_three_outcomes_written(sync_session):
    s = sync_session
    fine, other, unc, fam = (track(s) for _ in range(4))
    al = Album(title="al", deezer_genres=["Dance", "Jazz"])
    s.add(al)
    s.flush()
    s.add(CatalogAlbum(catalog_id=other.id, album_id=al.id))
    s.flush()
    knn = {fine.id: FINE, other.id: OPEN, unc.id: MIXED}

    stats, decisions = classify_tracks(
        s, [fine.id, other.id, unc.id, fam.id], make_model(), knn_by_id=knn, now=NOW
    )

    assert genre_block(fine)[:5] == (10, None, "house", None, "model")
    assert 0.9 < fine.genre_confidence <= 1.0
    assert fine.genre_set_at == NOW
    assert genre_block(other)[:5] == (None, None, "other", "Jazz", "model")
    assert genre_block(unc) == (None, None, None, None, None, None, False)
    assert genre_block(fam)[:5] == (None, None, "house", None, "model")
    assert decisions[unc.id].kind == gc.KIND_UNCLASSIFIED
    assert stats["seen"] == 4 and stats["written"] == 3
    assert stats["electronic"] == 2 and stats["electronic_fine"] == 1
    assert stats["electronic_family_only"] == 1
    assert stats["electronic_by_family"] == {"house": 2}
    assert stats["other"] == 1 and stats["other_with_detail"] == 1
    assert stats["unclassified"] == 1 and stats["unchanged"] == 1
    assert stats["cleared"] == 0 and stats["last_id"] == max(fine.id, fam.id, unc.id, other.id)


def test_confidence_rounded(sync_session):
    c = track(sync_session)
    classify_tracks(sync_session, [c.id], make_model(), knn_by_id={c.id: FINE}, now=NOW)
    assert c.genre_confidence == round(c.genre_confidence, 4)


def test_never_above_beatport_admin_or_forced(sync_session):
    s = sync_session
    bp = track(s, genre_id=12, genre_family="techno", genre_source="beatport")
    adm = track(s, genre_id=11, genre_family="house", genre_source="admin")
    forced = track(s, genre_id=11, genre_family="house", genre_source="admin",
                   genre_forced=True)
    before = {c.id: genre_block(c) for c in (bp, adm, forced)}
    knn = {c.id: OPEN for c in (bp, adm, forced)}

    stats, decisions = classify_tracks(s, list(before), make_model(), knn_by_id=knn, now=NOW)

    assert {c.id: genre_block(c) for c in (bp, adm, forced)} == before
    assert stats["skipped_authority"] == 3 and stats["written"] == 0
    assert decisions == {}


def test_unclassified_on_higher_source_never_cleared(sync_session):
    s = sync_session
    bp = track(s, genre_id=12, genre_family="techno", genre_source="beatport")
    stats, _ = classify_tracks(s, [bp.id], make_model(), knn_by_id={bp.id: MIXED}, now=NOW)
    assert bp.genre_source == "beatport" and bp.genre_id == 12
    assert stats["cleared"] == 0


def test_masked_tracks_ignored(sync_session):
    c = track(sync_session, hidden_reason="farm_fort")
    stats, decisions = classify_tracks(
        sync_session, [c.id], make_model(), knn_by_id={c.id: FINE}, now=NOW
    )
    assert c.genre_source is None and decisions == {}
    assert stats["skipped_hidden"] == 1 and stats["written"] == 0


def test_unknown_id_counted_missing(sync_session):
    stats, _ = classify_tracks(sync_session, [987654], make_model(), knn_by_id={}, now=NOW)
    assert stats["skipped_missing"] == 1 and stats["seen"] == 1


def test_unclassified_clears_previous_model_genre_only(sync_session):
    s = sync_session
    old = track(s, genre_id=10, genre_family="house", genre_source="model",
                genre_confidence=0.7, genre_set_at=NOW)
    empty = track(s)
    stats, _ = classify_tracks(
        s, [old.id, empty.id], make_model(),
        knn_by_id={old.id: MIXED, empty.id: MIXED}, now=NOW,
    )
    assert genre_block(old) == (None, None, None, None, None, None, False)
    assert old.genre_set_at is None
    assert genre_block(empty) == (None, None, None, None, None, None, False)
    assert stats["cleared"] == 1 and stats["unchanged"] == 1


def test_model_rewrites_its_own_opinion(sync_session):
    c = track(sync_session, genre_id=12, genre_family="techno", genre_source="model",
              genre_confidence=0.9)
    classify_tracks(sync_session, [c.id], make_model(), knn_by_id={c.id: FINE}, now=NOW)
    assert (c.genre_id, c.genre_family) == (10, "house")


def test_knn_injected_and_absent_is_none(sync_session, monkeypatch):
    s = sync_session
    a, b = track(s), track(s)
    seen = {}
    real_decide = gc.decide

    def spy(record, model):
        seen[record["raw"]["title"]] = record["knn"]
        return real_decide(record, model)

    monkeypatch.setattr("workers.genre_classify.decide", spy)
    classify_tracks(s, [a.id, b.id], make_model(), knn_by_id={a.id: FINE}, now=NOW)
    assert seen[a.title] == FINE and seen[b.title] is None
    assert a.genre_id == 10 and b.genre_id is None and b.genre_family == "house"


def test_knn_by_id_disables_pgvector(sync_session, monkeypatch):
    calls = {}

    def fake_collect(session, ids, *, with_knn=False, knn_k=20):
        calls["with_knn"] = with_knn
        return {}

    monkeypatch.setattr("workers.genre_classify.collect_signals", fake_collect)
    c = track(sync_session)
    classify_tracks(sync_session, [c.id], make_model(), knn_by_id={}, with_knn=True)
    assert calls["with_knn"] is False
    classify_tracks(sync_session, [c.id], make_model(), with_knn=True)
    assert calls["with_knn"] is True


def test_knn_missing_embedded_counter(sync_session, monkeypatch):
    c = track(sync_session)
    from workers import genre_classify

    real = genre_classify.collect_signals

    def with_emb(session, ids, **kw):
        out = real(session, ids, **kw)
        for rec in out.values():
            rec["raw"]["has_embedding"] = True
        return out

    monkeypatch.setattr("workers.genre_classify.collect_signals", with_emb)
    stats, _ = classify_tracks(sync_session, [c.id], make_model(), knn_by_id={}, now=NOW)
    assert stats["knn_missing_embedded"] == 1


def test_no_write_when_unchanged(sync_session):
    s = sync_session
    c = track(s)
    classify_tracks(s, [c.id], make_model(), knn_by_id={c.id: FINE}, now=NOW)
    s.commit()
    later = datetime(2027, 1, 1, tzinfo=timezone.utc)
    stats, _ = classify_tracks(s, [c.id], make_model(), knn_by_id={c.id: FINE}, now=later)
    assert stats["written"] == 0 and stats["unchanged"] == 1
    assert c.genre_set_at.replace(tzinfo=timezone.utc) == NOW
    assert not s.dirty


def test_does_not_commit(sync_session):
    s = sync_session
    c = track(s)
    s.commit()
    cid = c.id
    classify_tracks(s, [cid], make_model(), knn_by_id={cid: FINE}, now=NOW)
    s.rollback()
    s.expire_all()
    assert s.get(CatalogEntry, cid).genre_source is None


def test_max_writes_defers_rest(sync_session):
    s = sync_session
    tracks = [track(s) for _ in range(5)]
    ids = [t.id for t in tracks]
    stats, decisions = classify_tracks(
        s, ids, make_model(), knn_by_id={i: FINE for i in ids}, now=NOW, max_writes=2
    )
    assert stats["written"] == 2 and stats["deferred"] == 3
    assert stats["last_id"] == ids[1] and set(decisions) == set(ids[:2])
    assert [t.genre_source for t in tracks] == ["model", "model", None, None, None]


def test_merge_stats():
    a, b = new_stats(), new_stats()
    a["written"], a["last_id"] = 2, 10
    a["electronic_by_family"]["house"] = 1
    b["written"], b["last_id"] = 3, 20
    b["electronic_by_family"]["house"] = 2
    merge_stats(a, b)
    assert a["written"] == 5 and a["last_id"] == 20
    assert a["electronic_by_family"] == {"house": 3}
