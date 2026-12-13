"""C16 L5b — local trainer worker/genre_classifier/train.py.

Gold-set mapping and gap simulation are tested without scikit-learn; training tests
``importorskip`` numpy/scikit-learn (not in requirements-test.txt). Data is
SYNTHETIC (signals correlated with the genre). Each test writes in its own tmp_path
→ parallel-safe.
"""

import json
import os
import random
import sys

import pytest

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "../../")
_SERVER_PATH = os.path.join(_REPO_ROOT, "server")
for _path in (_REPO_ROOT, _SERVER_PATH):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from workers import genre_classifier as gc  # noqa: E402

from worker.genre_classifier import train  # noqa: E402

TAXONOMY = [
    {"id": 10, "beatport_id": 5, "kind": "genre", "name": "House", "family": "house",
     "category": "electronic"},
    {"id": 11, "beatport_id": 6, "kind": "genre", "name": "Techno (Peak Time / Driving)",
     "family": "techno", "category": "electronic"},
    {"id": 12, "beatport_id": 1, "kind": "genre", "name": "Drum & Bass", "family": "bass",
     "category": "electronic"},
    {"id": 13, "beatport_id": 107, "kind": "genre", "name": "Pop", "family": "other",
     "category": "open_format"},
    {"id": 14, "beatport_id": 105, "kind": "genre", "name": "Hip-Hop", "family": None,
     "category": "open_format"},  # family filled from genre_families
    {"id": 50, "beatport_id": 7, "kind": "sub_genre", "name": "House", "family": "house",
     "category": "electronic"},
]
BPM = {10: 124, 11: 132, 12: 174, 13: 110, 14: 90}
OPEN = {13, 14}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for env in ("GENRE_MODEL_BINARY_MIN", "GENRE_MODEL_FINE_MIN", "GENRE_MODEL_FAMILY_MIN",
                "GENRE_MODEL_PATH"):
        monkeypatch.delenv(env, raising=False)
    gc.clear_model_cache()
    yield
    gc.clear_model_cache()


# ── gold mapping (no sklearn) ─────────────────────────────────────────────────


def test_taxonomy_genres_skips_sub_genres_and_fills_family():
    genres = train.taxonomy_genres(TAXONOMY)
    assert set(genres) == {10, 11, 12, 13, 14}
    assert genres[14]["family"] == "other"


def test_map_gold():
    genres = train.taxonomy_genres(TAXONOMY)
    answers = [
        {"catalog_id": 1, "lot": 1, "choice": "not_electronic", "genre": None},
        {"catalog_id": 2, "lot": 1, "choice": "model", "genre": "house"},
        {"catalog_id": 3, "lot": 2, "choice": "other_genre", "genre": "Hip-Hop "},
        {"catalog_id": 4, "lot": 2, "choice": "unsure", "genre": None},
        {"catalog_id": 5, "lot": 2, "choice": "other_genre", "genre": "Polka"},
        {"catalog_id": 6, "lot": 1, "choice": "model", "genre": None},
    ]
    items, stats = train.map_gold(answers, genres)
    assert items[1] == {"lot": 1, "other": True, "genre_id": None}
    assert items[2] == {"lot": 1, "other": False, "genre_id": 10}  # genre, not sub-genre 50
    assert items[3] == {"lot": 2, "other": True, "genre_id": 14}
    assert set(items) == {1, 2, 3}
    assert stats["unsure"] == 1
    assert stats["unknown_name"] == 2 and stats["unknown_names"] == ["Polka", None]
    assert (stats["not_electronic"], stats["open_format"], stats["electronic"]) == (1, 1, 1)


def test_load_taxonomy_rejects_api_payload(tmp_path):
    p = tmp_path / "tax.json"
    p.write_text(json.dumps({"genres": [{"id": 5, "name": "House"}]}), encoding="utf-8")
    with pytest.raises(SystemExit):
        train.load_taxonomy(str(p))
    p.write_text(json.dumps({"rows": TAXONOMY}), encoding="utf-8")
    assert len(train.load_taxonomy(str(p))) == len(TAXONOMY)


def test_blank_probabilities_and_simulation():
    probs = train.blank_probabilities({"bpm": 0.0, "year": 0.5}, {"bpm": 0.47, "year": 0.25})
    assert probs == {"bpm": pytest.approx(0.47), "year": 0.0}
    rec = {"raw": {"bpm": 120, "release_date": "2020-01-01", "has_embedding": True},
           "knn": [10], "deezer_album_genres": ["Dance"]}
    out = train.simulate_gaps(rec, {"bpm": 1, "year": 1, "knn": 1, "deezer": 1},
                              random.Random(0))
    assert out["raw"]["bpm"] is None and out["raw"]["release_date"] is None
    assert out["knn"] is None and out["raw"]["has_embedding"] is False
    assert out["deezer_album_genres"] is None
    assert rec["raw"]["bpm"] == 120  # the input is never mutated
    rates = train.missing_rates([rec, out])
    assert rates == {"bpm": 0.5, "year": 0.5, "knn": 0.5, "deezer": 0.5}


# ── synthetic data ───────────────────────────────────────────────────────────


def _signals(rng, genre, cid, label):
    noise = rng.choice([10, 11, 12, 13, 14])
    other_dz = ["Pop"] if genre in OPEN else ["Dance"]
    return {
        "catalog_id": cid,
        "groups": {
            "artist": {str(genre): rng.randint(2, 6), str(noise): 1},
            "album": {str(genre): rng.randint(1, 4)},
            "set": {str(genre): rng.randint(0, 3)} if genre not in OPEN else {},
        },
        "knn": [genre] * 14 + [noise] * 6,
        "deezer_album_genres": other_dz if rng.random() < 0.8 else None,
        "n_sets": 0 if genre in OPEN else rng.randint(1, 5),
        "raw": {"bpm": BPM[genre] + rng.uniform(-3, 3) if rng.random() < 0.9 else None,
                "duration_ms": rng.randint(150000, 420000),
                "release_date": f"20{rng.randint(10, 24)}-01-01", "title": "t",
                "has_deezer": True, "has_embedding": True},
        "label": {"genre_id": genre, "sub_genre_id": None} if label else None,
    }


def _write_ndjson(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return str(path)


def _dataset(tmp_path):
    rng = random.Random(42)
    train_recs = [_signals(rng, rng.choice(list(BPM)), i, True) for i in range(1, 401)]
    train_recs.append({**_signals(rng, 10, 9999, True), "label": {"genre_id": 777}})
    gold, answers = [], []
    names = {10: "House", 11: "Techno (Peak Time / Driving)", 12: "Drum & Bass",
             13: "Pop", 14: "Hip-Hop"}
    for i in range(120):
        cid = 100000 + i
        genre = rng.choice(list(BPM))
        gold.append(_signals(rng, genre, cid, False))
        lot = 1 if i < 70 else 2
        if genre in OPEN and i % 3 == 0:
            answers.append({"catalog_id": cid, "lot": lot, "choice": "not_electronic",
                            "genre": None, "rank": None})
        else:
            answers.append({"catalog_id": cid, "lot": lot, "choice": "model",
                            "genre": names[genre], "rank": 1})
    answers.append({"catalog_id": 1, "lot": 1, "choice": "unsure", "genre": None})
    tax = tmp_path / "taxonomy.json"
    tax.write_text(json.dumps(TAXONOMY), encoding="utf-8")
    ans = tmp_path / "answers.json"
    ans.write_text(json.dumps({"answers": answers}), encoding="utf-8")
    return {
        "train": _write_ndjson(tmp_path / "train.ndjson", train_recs),
        "gold": _write_ndjson(tmp_path / "gold.ndjson", gold),
        "answers": str(ans),
        "taxonomy": str(tax),
        "records": train_recs,
        "gold_records": gold,
    }


# ── training (numpy + scikit-learn) ───────────────────────────────────────────


def test_pure_inference_matches_sklearn(tmp_path):
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    import numpy as np

    data = _dataset(tmp_path)
    genres = train.taxonomy_genres(TAXONOMY)
    entries, counts, skipped = train.build_classes(data["records"], genres)
    assert skipped == 1  # label 777 is not in the taxonomy
    spec, block, pipe, metrics = train.train_genre_model(
        data["records"], entries, counts, {}, holdout=False
    )
    names = gc.genre_feature_names(spec)
    feats = [gc.featurize(r, spec) for r in data["gold_records"][:25]]
    expected = pipe.predict_proba(train._matrix(feats, names))
    got = np.array([gc.softmax_predict(f, block) for f in feats])
    assert np.allclose(got, expected, atol=1e-9)

    # binary block (B) too
    rng = np.random.default_rng(0)
    X = rng.normal(size=(60, len(gc.BINARY_FEATURES)))
    y = (X[:, 0] + 0.3 * rng.normal(size=60) > 0).astype(int)
    pb = train.fit_logistic(X, y, train.C_BINARY, 1000)
    bb = train.export_sigmoid(pb, list(gc.BINARY_FEATURES))
    rows = [dict(zip(gc.BINARY_FEATURES, x)) for x in X[:10]]
    got_b = [gc.sigmoid_predict(r, bb) for r in rows]
    assert np.allclose(got_b, pb.predict_proba(X[:10])[:, 1], atol=1e-9)


def test_end_to_end_synthetic(tmp_path):
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    data = _dataset(tmp_path)
    out = tmp_path / "model.json"
    model = train.main([
        "--train", data["train"], "--gold", data["gold"], "--answers", data["answers"],
        "--taxonomy", data["taxonomy"], "--out", str(out),
    ])
    report = (tmp_path / "model.report.txt").read_text(encoding="utf-8")
    assert "lot 1 → lot 2" in report and "lot 2 → lot 1" in report
    assert "Seuils proposés" in report

    loaded = gc.load_model(str(out))
    assert loaded is not None
    assert loaded["featurize"]["classes"] == [10, 11, 12, 13, 14]
    assert sorted(loaded["featurize"]["open_classes"]) == [13, 14]
    assert {c["taxonomy_id"]: c["beatport_id"] for c in loaded["classes"]}[12] == 1
    assert set(loaded["thresholds"]) == {"binary_min", "fine_min", "family_min"}
    assert set(model["metrics"]["targets_met"]) == set(loaded["thresholds"])
    assert loaded["metrics"]["gold"]["unsure"] == 1
    assert loaded["metrics"]["genre_model"]["holdout"]["genre_acc"] > 0.8

    # decide uses the reloaded model: clear-cut records are classified correctly
    rng = random.Random(7)
    techno = gc.decide(_signals(rng, 11, 1, False), loaded)
    pop = gc.decide({**_signals(rng, 13, 2, False), "deezer_album_genres": ["Pop"]}, loaded)
    assert techno.kind == gc.KIND_ELECTRONIC and techno.family == "techno"
    assert techno.genre_id in (11, None)
    assert pop.kind == gc.KIND_OTHER and pop.detail == "Pop"
