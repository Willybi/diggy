"""Genre classifier for tracks without a Beatport genre (C16 L5b) — PURE, stdlib only.

WHY — Diggy classifies the ~441k visible tracks that carry no Beatport genre with a
STATISTICAL model (invariant #5: no LLM computes nor writes a genre). The signals of a
track come from ``workers.genre_signals.collect_signals`` (L5a); this module turns them
into named variables (:func:`featurize`) and into a DECISION (:func:`decide`), from a
model file trained OFFLINE by the local tool ``worker/genre_classifier/train.py``
(numpy + scikit-learn, never installed on the server). Inference is plain Python: a
standardised logistic regression is a dot product and a softmax / sigmoid.

The trainer imports :func:`featurize` from HERE, so training and production compute
exactly the same variables. Simulating the target's missing values (bpm, year, audio,
Deezer) happens ONLY in the trainer, never here.

TWO MODELS in one versioned JSON file (``server/workers/genre_model/model.json``):

* **A — genre**: multinomial logistic regression over the Beatport genres (classes =
  ``genre_taxonomy`` PKs), learnt on Beatport-labeled tracks. Variables: per signal
  group the smoothed log-ratio (``llr``) against the class prior + ``log1p`` of the
  group total; the audio-neighbour vote per class + a presence flag; raw numerics
  (bpm, duration, year, missing flags, title keywords, Deezer/embedding presence,
  sets); the Deezer album genre (electronic / not electronic / absent).
* **B — electronic vs « Autre »**: binary logistic regression learnt on William's gold
  set (positive class = « Autre », i.e. Beatport Open Format or not electronic), on
  SUMMARY variables: A's « Open Format » probability mass, the Open Format share per
  signal (audio vote, artist, sets, ISRC), Deezer album genre, set presence.

DECISION (:func:`decide`, D5 of the C16 brief):

1. B gives p(Autre). ``max(p, 1-p) < binary_min`` → ``unclassified`` (invariant #4:
   better unclassified than misclassified).
2. « Autre » → ``family='other'``, no genre; ``detail`` = the first NON-electronic
   Deezer album genre when there is one (a reliable source, D5.3).
3. Electronic → A renormalised over the electronic genres: the fine genre when its
   probability ≥ ``fine_min``; else the family of highest cumulated probability when
   ≥ ``family_min``; else ``unclassified``.
4. ``confidence`` = probability of the side B retained × probability of the level
   written (fine genre or family; 1 for « Autre »).

Thresholds: defaults stored in the model file (proposed by the trainer), overridable
by env ``GENRE_MODEL_BINARY_MIN`` / ``GENRE_MODEL_FINE_MIN`` / ``GENRE_MODEL_FAMILY_MIN``
(read at every decision; an unreadable value falls back to the model's default).

No database, no network, no write.
"""

import json
import logging
import math
import os
from dataclasses import dataclass, field

from workers.genre_families import OTHER, family_for_genre

logger = logging.getLogger(__name__)

MODEL_FORMAT = "diggy-genre-model"
MODEL_VERSION = 1

DEFAULT_MODEL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "genre_model", "model.json"
)

# Defaults used when the model file carries no threshold (D5: 0.8 for the binary).
DEFAULT_THRESHOLDS = {"binary_min": 0.8, "fine_min": 0.5, "family_min": 0.5}
_THRESHOLD_ENV = {
    "binary_min": "GENRE_MODEL_BINARY_MIN",
    "fine_min": "GENRE_MODEL_FINE_MIN",
    "family_min": "GENRE_MODEL_FAMILY_MIN",
}

# Signal groups of a L5a record (mirror of workers.genre_signals.GROUP_NAMES — kept
# literal so this module stays import-light; a test checks they match).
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

# Benchmark (eval_signals.numeric) title keywords.
TITLE_KEYWORDS = (
    "remix",
    "dub",
    "vip",
    "edit",
    "radio",
    "feat",
    "live",
    "instrumental",
    "acapella",
    "rework",
    "bootleg",
)

# Deezer album genres counted as electronic (benchmark binary_eval2.DZ_ELEC).
DZ_ELECTRONIC = (
    "Electro",
    "Dance",
    "Techno/House",
    "Trance",
    "Dubstep",
    "Drum & Bass",
    "Breakbeat",
    "Chill Out/Trip-Hop/Lounge",
    "Electro Pop/Electro Rock",
    "Electronic",
)

# Audio neighbours read per track (benchmark: the first 20 votes).
DEFAULT_KNN_K = 20
# Laplace-like smoothing strength of the per-group log-ratio (benchmark ``a``).
DEFAULT_LLR_ALPHA = 1.0

# Summary variables of model B (calque of binary_eval2, without Discogs).
BINARY_FEATURES = (
    "model_p_open",
    "audio_open",
    "audio_has",
    "deezer",
    "in_sets",
    "log_sets",
    "artist_open",
    "artist_has",
    "set_open",
    "set_has",
    "isrc_open",
    "isrc_has",
)

# ``genre_detail`` column width (catalog.genre_detail String(100)).
_DETAIL_MAX = 100

KIND_ELECTRONIC = "electronic"
KIND_OTHER = "other"
KIND_UNCLASSIFIED = "unclassified"


# ── featurization ────────────────────────────────────────────────────────────────


def _as_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _year(release_date):
    """Year of an ISO date string (``YYYY…``), else None."""
    if not isinstance(release_date, str) or len(release_date) < 4:
        return None
    return _as_int(release_date[:4])


def _group_vector(raw, index):
    """``{genre_id: count}`` (keys may be JSON strings) → list over the classes.

    Genre ids unknown to the model are ignored (neither in a class nor in the total).
    """
    vec = [0.0] * len(index)
    if not isinstance(raw, dict):
        return vec
    for key, value in raw.items():
        pos = index.get(_as_int(key))
        num = _as_float(value)
        if pos is None or num is None or num <= 0:
            continue
        vec[pos] += num
    return vec


def _knn_votes(knn, index, k):
    """Votes of the first ``k`` labeled neighbours over the classes; None if absent."""
    if not isinstance(knn, (list, tuple)):
        return None
    vec = [0.0] * len(index)
    for gid in list(knn)[:k]:
        pos = index.get(_as_int(gid))
        if pos is not None:
            vec[pos] += 1.0
    return vec


def deezer_side(album_genres, dz_electronic=DZ_ELECTRONIC):
    """``'electronic'`` / ``'other'`` / ``None`` (absent) from the Deezer album genres."""
    if not isinstance(album_genres, (list, tuple)):
        return None
    names = [g for g in album_genres if isinstance(g, str) and g.strip()]
    if not names:
        return None
    elec = set(dz_electronic)
    return "electronic" if any(g in elec for g in names) else "other"


def deezer_detail(album_genres, dz_electronic=DZ_ELECTRONIC):
    """First NON-electronic Deezer album genre (the « Autre » detail), else None."""
    if not isinstance(album_genres, (list, tuple)):
        return None
    elec = set(dz_electronic)
    for g in album_genres:
        if isinstance(g, str) and g.strip() and g not in elec:
            return g.strip()[:_DETAIL_MAX]
    return None


def _spec_parts(spec):
    classes = [int(c) for c in spec["classes"]]
    index = {gid: i for i, gid in enumerate(classes)}
    prior = [float(p) for p in spec["prior"]]
    return classes, index, prior


def genre_feature_names(spec):
    """Ordered variable names produced by :func:`featurize` for this spec."""
    classes = [int(c) for c in spec["classes"]]
    keywords = spec.get("title_keywords", TITLE_KEYWORDS)
    names = [
        "bpm",
        "bpm_missing",
        "dur",
        "dur_missing",
        "year",
        "year_missing",
        "has_deezer",
        "has_embedding",
        "in_sets",
        "log_sets",
        "dz_electronic",
        "dz_other",
        "dz_absent",
    ]
    names += [f"t_{kw}" for kw in keywords]
    for group in spec.get("groups", GROUP_NAMES):
        names += [f"{group}:{gid}" for gid in classes]
        names.append(f"{group}:n")
    names += [f"knn:{gid}" for gid in classes]
    names.append("knn_has")
    return names


def featurize(record, spec):
    """L5a signal record → ``{variable: float}`` (deterministic, never raises on a
    missing / malformed field: the variable falls back to 0 with its missing flag).

    ``spec`` = the model's ``featurize`` block: ``classes`` (taxonomy PKs, model A
    order), ``prior`` (class prior, same order), optional ``groups``, ``llr_alpha``,
    ``knn_k``, ``title_keywords``, ``dz_electronic``.
    """
    record = record if isinstance(record, dict) else {}
    classes, index, prior = _spec_parts(spec)
    n_classes = len(classes)
    alpha = float(spec.get("llr_alpha", DEFAULT_LLR_ALPHA))
    knn_k = int(spec.get("knn_k", DEFAULT_KNN_K))
    keywords = spec.get("title_keywords", TITLE_KEYWORDS)
    dz_elec = spec.get("dz_electronic", DZ_ELECTRONIC)
    raw = record.get("raw") if isinstance(record.get("raw"), dict) else {}

    out = {}
    bpm = _as_float(raw.get("bpm"))
    if bpm is not None and bpm <= 0:
        bpm = None
    out["bpm"] = bpm if bpm is not None else 0.0
    out["bpm_missing"] = 1.0 if bpm is None else 0.0
    dur = _as_float(raw.get("duration_ms"))
    if dur is not None and dur <= 0:
        dur = None
    out["dur"] = dur / 1000.0 if dur is not None else 0.0
    out["dur_missing"] = 1.0 if dur is None else 0.0
    year = _year(raw.get("release_date"))
    out["year"] = float(year) if year is not None else 0.0
    out["year_missing"] = 1.0 if year is None else 0.0
    out["has_deezer"] = 1.0 if raw.get("has_deezer") else 0.0
    out["has_embedding"] = 1.0 if raw.get("has_embedding") else 0.0
    n_sets = _as_float(record.get("n_sets")) or 0.0
    n_sets = max(n_sets, 0.0)
    out["in_sets"] = 1.0 if n_sets > 0 else 0.0
    out["log_sets"] = math.log1p(n_sets)

    side = deezer_side(record.get("deezer_album_genres"), dz_elec)
    out["dz_electronic"] = 1.0 if side == "electronic" else 0.0
    out["dz_other"] = 1.0 if side == "other" else 0.0
    out["dz_absent"] = 1.0 if side is None else 0.0

    title = raw.get("title")
    title = title.lower() if isinstance(title, str) else ""
    for kw in keywords:
        out[f"t_{kw}"] = 1.0 if kw in title else 0.0

    groups = record.get("groups") if isinstance(record.get("groups"), dict) else {}
    for group in spec.get("groups", GROUP_NAMES):
        vec = _group_vector(groups.get(group), index)
        total = sum(vec)
        for gid, v, p in zip(classes, vec, prior):
            out[f"{group}:{gid}"] = math.log(
                ((v + alpha * n_classes * p) / (total + alpha * n_classes)) / p
            )
        out[f"{group}:n"] = math.log1p(total)

    votes = _knn_votes(record.get("knn"), index, knn_k)
    for i, gid in enumerate(classes):
        out[f"knn:{gid}"] = votes[i] if votes is not None else 0.0
    out["knn_has"] = 1.0 if votes is not None and sum(votes) > 0 else 0.0
    return out


def _open_share(vec, open_mask):
    """(share of Open Format mass, has-signal flag) — (0.5, 0) without signal."""
    total = sum(vec)
    if total <= 0:
        return 0.5, 0.0
    return sum(v for v, o in zip(vec, open_mask) if o) / total, 1.0


def binary_features(record, spec, probs_a):
    """Summary variables of model B (``BINARY_FEATURES``) for one record.

    ``probs_a`` = model A probabilities in the ``spec['classes']`` order.
    """
    record = record if isinstance(record, dict) else {}
    classes, index, _ = _spec_parts(spec)
    open_ids = {int(g) for g in spec.get("open_classes", [])}
    open_mask = [gid in open_ids for gid in classes]
    knn_k = int(spec.get("knn_k", DEFAULT_KNN_K))
    groups = record.get("groups") if isinstance(record.get("groups"), dict) else {}

    out = {"model_p_open": sum(p for p, o in zip(probs_a, open_mask) if o)}
    votes = _knn_votes(record.get("knn"), index, knn_k)
    out["audio_open"], out["audio_has"] = _open_share(votes or [0.0] * len(classes), open_mask)
    side = deezer_side(
        record.get("deezer_album_genres"), spec.get("dz_electronic", DZ_ELECTRONIC)
    )
    out["deezer"] = {"electronic": 1.0, "other": -1.0}.get(side, 0.0)
    n_sets = max(_as_float(record.get("n_sets")) or 0.0, 0.0)
    out["in_sets"] = 1.0 if n_sets > 0 else 0.0
    out["log_sets"] = math.log1p(n_sets)
    for name, group in (("artist", "artist"), ("set", "set"), ("isrc", "isrc_reg")):
        share, has = _open_share(_group_vector(groups.get(group), index), open_mask)
        out[f"{name}_open"], out[f"{name}_has"] = share, has
    return out


# ── pure-Python logistic regression ────────────────────────────────────────────


def _standardize(x, block):
    out = []
    for v, m, s in zip(x, block["mean"], block["scale"]):
        out.append((v - m) / s if s else v - m)
    return out


def _vector(features, names):
    return [float(features.get(n, 0.0)) for n in names]


def softmax_predict(features, block):
    """Multinomial LR probabilities (``block['coef']`` = one row per class)."""
    z = _standardize(_vector(features, block["features"]), block)
    logits = [
        sum(w * v for w, v in zip(row, z)) + b
        for row, b in zip(block["coef"], block["intercept"])
    ]
    top = max(logits)
    exps = [math.exp(v - top) for v in logits]
    total = sum(exps)
    return [e / total for e in exps]


def sigmoid_predict(features, block):
    """Binary LR probability of the POSITIVE class (``block['coef']`` = one row)."""
    z = _standardize(_vector(features, block["features"]), block)
    logit = sum(w * v for w, v in zip(block["coef"], z)) + float(block["intercept"])
    if logit >= 0:
        return 1.0 / (1.0 + math.exp(-logit))
    e = math.exp(logit)
    return e / (1.0 + e)


# ── decision ────────────────────────────────────────────────────────────────────


@dataclass
class GenreDecision:
    """Outcome of :func:`decide` (fields map onto ``apply_genre`` in a later lot)."""

    kind: str  # electronic | other | unclassified
    genre_id: int | None = None  # genre_taxonomy PK (fine genre only)
    family: str | None = None
    detail: str | None = None
    confidence: float | None = None
    # diagnostics
    p_other: float | None = None
    top_genre_id: int | None = None
    p_top_genre: float | None = None
    top_family: str | None = None
    p_top_family: float | None = None
    probs: dict = field(default_factory=dict)  # {genre_id: p} over electronic genres


def _env_threshold(name, default):
    raw = os.environ.get(_THRESHOLD_ENV[name])
    if raw is None or not raw.strip():
        return default
    value = _as_float(raw.strip())
    return value if value is not None else default


def thresholds(model):
    """Effective thresholds: model defaults, then env overrides."""
    base = dict(DEFAULT_THRESHOLDS)
    for k, v in (model.get("thresholds") or {}).items():
        if k in base and _as_float(v) is not None:
            base[k] = float(v)
    return {k: _env_threshold(k, v) for k, v in base.items()}


def electronic_distribution(probs_a, spec):
    """Model A renormalised over the ELECTRONIC genres.

    Returns ``({genre_id: p}, {family: cumulated p})``; both empty when A puts no
    mass on an electronic genre.
    """
    classes = [int(c) for c in spec["classes"]]
    families = {int(k): v for k, v in spec["families"].items()}
    open_ids = {int(g) for g in spec.get("open_classes", [])}
    elec = {gid: p for gid, p in zip(classes, probs_a) if gid not in open_ids}
    total = sum(elec.values())
    if not elec or total <= 0:
        return {}, {}
    elec = {gid: p / total for gid, p in elec.items()}
    fam_mass = {}
    for gid, p in elec.items():
        fam = families.get(gid)
        if fam:
            fam_mass[fam] = fam_mass.get(fam, 0.0) + p
    return elec, fam_mass


def decide(record, model) -> GenreDecision:
    """Decision for one L5a record with a loaded model (see the module docstring)."""
    spec = model["featurize"]
    families = {int(k): v for k, v in spec["families"].items()}
    th = thresholds(model)

    probs_a = softmax_predict(featurize(record, spec), model["model_a"])
    p_other = sigmoid_predict(
        binary_features(record, spec, probs_a), model["model_b"]
    )
    side_p = max(p_other, 1.0 - p_other)
    if side_p < th["binary_min"]:
        return GenreDecision(kind=KIND_UNCLASSIFIED, p_other=p_other)

    if p_other >= 0.5:
        return GenreDecision(
            kind=KIND_OTHER,
            family=OTHER,
            detail=deezer_detail(
                (record or {}).get("deezer_album_genres"),
                spec.get("dz_electronic", DZ_ELECTRONIC),
            ),
            confidence=side_p,
            p_other=p_other,
        )

    elec, fam_mass = electronic_distribution(probs_a, spec)
    if not elec:
        return GenreDecision(kind=KIND_UNCLASSIFIED, p_other=p_other)
    top_gid = max(elec, key=lambda g: (elec[g], -g))
    top_fam = max(fam_mass, key=lambda f: (fam_mass[f], f)) if fam_mass else None
    diag = {
        "p_other": p_other,
        "top_genre_id": top_gid,
        "p_top_genre": elec[top_gid],
        "top_family": top_fam,
        "p_top_family": fam_mass.get(top_fam) if top_fam else None,
        "probs": elec,
    }
    if elec[top_gid] >= th["fine_min"] and families.get(top_gid):
        return GenreDecision(
            kind=KIND_ELECTRONIC,
            genre_id=top_gid,
            family=families[top_gid],
            confidence=side_p * elec[top_gid],
            **diag,
        )
    if top_fam is not None and fam_mass[top_fam] >= th["family_min"]:
        return GenreDecision(
            kind=KIND_ELECTRONIC,
            family=top_fam,
            confidence=side_p * fam_mass[top_fam],
            **diag,
        )
    return GenreDecision(kind=KIND_UNCLASSIFIED, **diag)


# ── model file ────────────────────────────────────────────────────────────────


def class_family(cls):
    """Family of a model class entry: its taxonomy family, else the Beatport table."""
    return cls.get("family") or family_for_genre(cls.get("beatport_id"))


def build_spec(class_entries, prior, *, knn_k=DEFAULT_KNN_K, llr_alpha=DEFAULT_LLR_ALPHA):
    """``featurize`` block of a model from its class entries (trainer helper)."""
    classes = [int(c["taxonomy_id"]) for c in class_entries]
    families = {str(int(c["taxonomy_id"])): class_family(c) for c in class_entries}
    return {
        "classes": classes,
        "prior": [float(p) for p in prior],
        "families": families,
        "open_classes": [
            int(c["taxonomy_id"]) for c in class_entries if class_family(c) == OTHER
        ],
        "groups": list(GROUP_NAMES),
        "llr_alpha": float(llr_alpha),
        "knn_k": int(knn_k),
        "title_keywords": list(TITLE_KEYWORDS),
        "dz_electronic": list(DZ_ELECTRONIC),
    }


def validate_model(model):
    """True when ``model`` has the expected format, version and consistent shapes."""
    try:
        if model.get("format") != MODEL_FORMAT or model.get("version") != MODEL_VERSION:
            return False
        spec = model["featurize"]
        n = len(spec["classes"])
        if n < 2 or len(spec["prior"]) != n or any(float(p) <= 0 for p in spec["prior"]):
            return False
        if set(spec["families"]) != {str(int(c)) for c in spec["classes"]}:
            return False
        a, b = model["model_a"], model["model_b"]
        fa = len(a["features"])
        if len(a["coef"]) != n or len(a["intercept"]) != n:
            return False
        if any(len(row) != fa for row in a["coef"]):
            return False
        if len(a["mean"]) != fa or len(a["scale"]) != fa:
            return False
        fb = len(b["features"])
        if len(b["coef"]) != fb or len(b["mean"]) != fb or len(b["scale"]) != fb:
            return False
        float(b["intercept"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return True


# {absolute path: model} — a missing / invalid file is never cached (it may appear).
_MODEL_CACHE = {}


def clear_model_cache():
    _MODEL_CACHE.clear()


def load_model(path=None):
    """The model at ``path`` (default: env ``GENRE_MODEL_PATH``, else
    :data:`DEFAULT_MODEL_PATH`), or None when the file is absent, unreadable or of an
    incompatible format/version — callers then do nothing. Cached per process."""
    path = os.path.abspath(path or os.environ.get("GENRE_MODEL_PATH") or DEFAULT_MODEL_PATH)
    cached = _MODEL_CACHE.get(path)
    if cached is not None:
        return cached
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            model = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning("genre model unreadable at %s: %s", path, exc)
        return None
    if not isinstance(model, dict) or not validate_model(model):
        logger.warning(
            "genre model at %s ignored: format/version %r/%r incompatible (want %s/%s)",
            path,
            model.get("format") if isinstance(model, dict) else None,
            model.get("version") if isinstance(model, dict) else None,
            MODEL_FORMAT,
            MODEL_VERSION,
        )
        return None
    _MODEL_CACHE[path] = model
    return model
