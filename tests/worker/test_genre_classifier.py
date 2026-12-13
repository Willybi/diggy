"""C16 L5b — pure genre classifier (workers/genre_classifier): featurize, decide,
load_model. A small hand-written model drives the decision through the audio votes:
A = identity on the ``knn:<id>`` counts, B = sigmoid(10 * p_open - 5)."""

import json
import math
import os
import sys

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from workers import genre_classifier as gc  # noqa: E402

# taxonomy PK -> family; 13 is Open Format (« Autre »).
CLASSES = [10, 11, 12, 13]
FAMILIES = {"10": "house", "11": "house", "12": "techno", "13": "other"}


def _spec():
    spec = gc.build_spec(
        [
            {"taxonomy_id": 10, "beatport_id": 5, "family": "house"},
            {"taxonomy_id": 11, "beatport_id": 12, "family": "house"},
            {"taxonomy_id": 12, "beatport_id": 6, "family": "techno"},
            {"taxonomy_id": 13, "beatport_id": 107, "family": "other"},
        ],
        [0.4, 0.2, 0.3, 0.1],
    )
    return spec


def _model(**thresholds):
    spec = _spec()
    feats = [f"knn:{g}" for g in CLASSES]
    return {
        "format": gc.MODEL_FORMAT,
        "version": gc.MODEL_VERSION,
        "featurize": spec,
        "model_a": {
            "features": feats,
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
        "thresholds": {"binary_min": 0.8, "fine_min": 0.6, "family_min": 0.6, **thresholds},
    }


def _rec(knn=None, deezer=None, **raw):
    return {
        "catalog_id": 1,
        "groups": {},
        "knn": knn,
        "deezer_album_genres": deezer,
        "n_sets": 0,
        "raw": raw,
        "label": None,
    }


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for env in ("GENRE_MODEL_BINARY_MIN", "GENRE_MODEL_FINE_MIN", "GENRE_MODEL_FAMILY_MIN",
                "GENRE_MODEL_PATH"):
        monkeypatch.delenv(env, raising=False)
    gc.clear_model_cache()
    yield
    gc.clear_model_cache()


# ── featurize ────────────────────────────────────────────────────────────────


def test_group_names_mirror_signals_module():
    from workers.genre_signals import GROUP_NAMES

    assert gc.GROUP_NAMES == GROUP_NAMES


def test_featurize_names_match_declared_order():
    spec = _spec()
    feats = gc.featurize(_rec(), spec)
    assert list(feats) == gc.genre_feature_names(spec)


def test_featurize_deterministic_and_json_string_keys():
    spec = _spec()
    rec = _rec(knn=[10, 10, 12], deezer=["Pop"], bpm=124.0, duration_ms=360000,
               release_date="2021-05-01", title="Track (Extended Remix)",
               has_deezer=True, has_embedding=True)
    rec["groups"] = {"artist": {"10": 3, "12": 1}, "set_neighbours": {"11": 0.5}}
    rec["n_sets"] = 4
    a, b = gc.featurize(rec, spec), gc.featurize(json.loads(json.dumps(rec)), spec)
    assert a == b
    rec_int = dict(rec, groups={"artist": {10: 3, 12: 1}, "set_neighbours": {11: 0.5}})
    assert gc.featurize(rec_int, spec) == a
    assert a["bpm"] == 124.0 and a["bpm_missing"] == 0.0
    assert a["dur"] == 360.0 and a["year"] == 2021.0
    assert a["t_remix"] == 1.0 and a["t_dub"] == 0.0
    assert a["dz_other"] == 1.0 and a["dz_electronic"] == 0.0
    assert a["knn:10"] == 2.0 and a["knn:12"] == 1.0 and a["knn_has"] == 1.0
    assert a["in_sets"] == 1.0 and a["log_sets"] == pytest.approx(math.log1p(4))
    assert a["artist:n"] == pytest.approx(math.log1p(4))
    assert a["artist:10"] > 0 > a["artist:13"]  # evidence vs no evidence
    assert a["set_neighbours:11"] > 0


def test_llr_is_zero_without_evidence():
    feats = gc.featurize(_rec(), _spec())
    for g in CLASSES:
        assert feats[f"album:{g}"] == pytest.approx(0.0)
    assert feats["album:n"] == 0.0


def test_featurize_incomplete_records():
    spec = _spec()
    for rec in (
        {},
        {"groups": None, "raw": None, "knn": None, "deezer_album_genres": None},
        _rec(knn=[], deezer=[], bpm=None, release_date=None, duration_ms=None),
        _rec(knn=[999, "x"], deezer=[None, ""], bpm="abc", release_date="20"),
        {"groups": {"artist": {"999": 5, "bad": "x", "10": -1}}, "raw": {}},
    ):
        feats = gc.featurize(rec, spec)
        assert list(feats) == gc.genre_feature_names(spec)
        assert all(math.isfinite(v) for v in feats.values())
        assert feats["bpm_missing"] == 1.0 and feats["year_missing"] == 1.0
        assert feats["dz_absent"] == 1.0 and feats["knn_has"] == 0.0
        assert feats["artist:n"] == 0.0


def test_deezer_side_and_detail():
    assert gc.deezer_side(None) is None
    assert gc.deezer_side([]) is None
    assert gc.deezer_side(["Rap/Hip Hop", "Dance"]) == "electronic"
    assert gc.deezer_side(["Jazz"]) == "other"
    assert gc.deezer_detail(["Dance", "Jazz", "Pop"]) == "Jazz"
    assert gc.deezer_detail(["Dance"]) is None
    assert gc.deezer_detail(None) is None


def test_binary_features():
    spec = _spec()
    rec = _rec(knn=[13, 13, 10, 10], deezer=["Pop"])
    rec["groups"] = {"artist": {"13": 3, "10": 1}}
    rec["n_sets"] = 2
    out = gc.binary_features(rec, spec, [0.1, 0.1, 0.2, 0.6])
    assert set(out) == set(gc.BINARY_FEATURES)
    assert out["model_p_open"] == pytest.approx(0.6)
    assert out["audio_open"] == 0.5 and out["audio_has"] == 1.0
    assert out["artist_open"] == 0.75 and out["artist_has"] == 1.0
    assert out["set_open"] == 0.5 and out["set_has"] == 0.0
    assert out["deezer"] == -1.0 and out["in_sets"] == 1.0
    empty = gc.binary_features({}, spec, [0.25] * 4)
    assert empty["audio_has"] == 0.0 and empty["deezer"] == 0.0


# ── decide ───────────────────────────────────────────────────────────────────


def test_decide_fine_genre():
    d = gc.decide(_rec(knn=[10] * 20), _model())
    assert d.kind == gc.KIND_ELECTRONIC
    assert d.genre_id == 10 and d.family == "house" and d.detail is None
    side = 1 - d.p_other
    assert d.confidence == pytest.approx(side * d.p_top_genre)
    assert d.p_top_genre > 0.99


def test_decide_other_with_deezer_detail():
    d = gc.decide(_rec(knn=[13] * 20, deezer=["Dance", "Jazz"]), _model())
    assert d.kind == gc.KIND_OTHER
    assert d.family == "other" and d.genre_id is None
    assert d.detail == "Jazz"
    assert d.confidence == pytest.approx(d.p_other)
    assert gc.decide(_rec(knn=[13] * 20, deezer=["Dance"]), _model()).detail is None


def test_decide_unclassified_binary():
    d = gc.decide(_rec(knn=[10] * 10 + [13] * 10), _model())
    assert d.kind == gc.KIND_UNCLASSIFIED
    assert d.confidence is None and d.genre_id is None and d.family is None
    assert 0.2 < d.p_other < 0.8


def test_decide_family_fallback():
    d = gc.decide(_rec(knn=[10] * 10 + [11] * 10), _model())
    assert d.kind == gc.KIND_ELECTRONIC
    assert d.genre_id is None and d.family == "house"
    assert d.p_top_family == pytest.approx(1.0, abs=1e-3)
    assert d.confidence == pytest.approx((1 - d.p_other) * d.p_top_family)


def test_decide_unclassified_electronic():
    d = gc.decide(_rec(knn=[10] * 10 + [12] * 10), _model())
    assert d.kind == gc.KIND_UNCLASSIFIED
    assert d.top_genre_id == 10  # tie → lowest id, deterministic
    assert d.p_top_family == pytest.approx(0.5, abs=1e-3)


def test_env_thresholds_override(monkeypatch):
    rec = _rec(knn=[10] * 10 + [12] * 10)
    monkeypatch.setenv("GENRE_MODEL_FINE_MIN", "0.4")
    d = gc.decide(rec, _model())
    assert d.kind == gc.KIND_ELECTRONIC and d.genre_id == 10
    monkeypatch.setenv("GENRE_MODEL_FINE_MIN", "abc")
    assert gc.decide(rec, _model()).kind == gc.KIND_UNCLASSIFIED
    monkeypatch.setenv("GENRE_MODEL_BINARY_MIN", "0.999")
    assert gc.decide(_rec(knn=[10] * 20), _model()).kind == gc.KIND_UNCLASSIFIED
    monkeypatch.setenv("GENRE_MODEL_FAMILY_MIN", "0.4")
    assert gc.thresholds(_model())["family_min"] == 0.4


def test_thresholds_defaults_when_model_has_none():
    m = _model()
    m["thresholds"] = {}
    assert gc.thresholds(m) == gc.DEFAULT_THRESHOLDS


# ── load_model ───────────────────────────────────────────────────────────────


def _write(path, model):
    path.write_text(json.dumps(model), encoding="utf-8")
    return str(path)


def test_load_model_absent_returns_none(tmp_path):
    assert gc.load_model(str(tmp_path / "nope.json")) is None


def test_load_model_incompatible_returns_none(tmp_path):
    m = _model()
    m["version"] = gc.MODEL_VERSION + 1
    assert gc.load_model(_write(tmp_path / "v.json", m)) is None
    broken = _model()
    broken["model_a"]["coef"] = broken["model_a"]["coef"][:2]
    assert gc.load_model(_write(tmp_path / "b.json", broken)) is None
    (tmp_path / "junk.json").write_text("{not json", encoding="utf-8")
    assert gc.load_model(str(tmp_path / "junk.json")) is None


def test_load_model_cached_and_env_path(tmp_path, monkeypatch):
    path = _write(tmp_path / "model.json", _model())
    monkeypatch.setenv("GENRE_MODEL_PATH", path)
    first = gc.load_model()
    assert first is not None and first["version"] == gc.MODEL_VERSION
    os.remove(path)
    assert gc.load_model() is first  # served from the process cache
    gc.clear_model_cache()
    assert gc.load_model() is None


def test_default_path_points_to_genre_model_dir():
    assert gc.DEFAULT_MODEL_PATH.endswith(os.path.join("genre_model", "model.json"))
