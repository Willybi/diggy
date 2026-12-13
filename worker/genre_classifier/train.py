#!/usr/bin/env python
"""C16 L5b — LOCAL trainer of the genre classifier (numpy + scikit-learn, host Python).

WHY — the server classifies tracks without a Beatport genre in pure Python
(``server/workers/genre_classifier.py``) from a JSON model file. This tool produces
that file, offline, from READ-ONLY prod exports, and reports how well it does on
William's gold set. The variables are computed by the SERVER's ``featurize`` (imported
below, never re-implemented here), so training and production see the same numbers.

Inputs:

  --train FILE      NDJSON of ``export_genre_signals.py --population beatport``
                    (Beatport-labeled tracks; their label is the class).
  --gold FILE       NDJSON of ``export_genre_signals.py --ids-file`` on the 320 gold ids.
  --answers FILE    ``docs/c16-benchmark/validation_answers.json``.
  --taxonomy FILE   JSON of the ``genre_taxonomy`` rows (``id``, ``beatport_id``,
                    ``kind``, ``name``, ``family``, ``category``) — a list, or an object
                    holding it under ``rows`` (see README for the psql one-liner). The
                    raw API answer of ``seed_genre_taxonomy.py --save-json`` is NOT
                    enough: it lacks the taxonomy PKs the labels point to.
  --target-sample   optional NDJSON of ``--population target`` (a sample) to measure
                    its missing rates (bpm, year, audio, Deezer); else the benchmark's.

Models (C16 brief D5, benchmark ``predict_target.py`` / ``binary_eval2.py``):

  A  genre — multinomial logistic regression (StandardScaler + C=0.1) on the Beatport
     tracks, with the TARGET's missing values simulated (a Beatport track has a bpm and
     a date far more often than a track without Beatport).
  B  electronic vs « Autre » — binary logistic regression (C=0.5) on the gold set's
     summary variables (A's Open Format mass, Open Format share per signal, Deezer,
     sets). Validated lot 1 → lot 2 and lot 2 → lot 1, then refit on the whole gold set.

Output: ``model.json`` (``--out``) + a text report (``--report``, also on stdout).
Proposed thresholds = the LOWEST grid value reaching the DoD targets (electronic /
Autre ≥ 90 % in BOTH cross-lot directions; fine genre ≥ 85 %; family ≥ 85 %), on at
least ``MIN_SUPPORT`` covered tracks. When no value reaches a target the report says so
and the strictest grid value is written, flagged ``target_met: false`` — never a claim.

Usage (from the repo root, local Python with numpy + scikit-learn):
    python worker/genre_classifier/train.py --train train.ndjson --gold gold.ndjson \\
        --answers docs/c16-benchmark/validation_answers.json --taxonomy taxonomy.json \\
        --target-sample target.ndjson --out server/workers/genre_model/model.json
"""

import argparse
import json
import os
import random
import sys
from datetime import datetime, timezone

_REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
)
_SERVER = os.path.join(_REPO_ROOT, "server")
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

from workers import genre_classifier as gc  # noqa: E402
from workers.genre_families import OTHER  # noqa: E402

# Benchmark target missing rates (eval_signals.numeric): bpm 47 %, year 77 %.
# Audio / Deezer are not simulated without a target sample (the benchmark did not).
BENCHMARK_TARGET_MISSING = {"bpm": 0.47, "year": 0.77}

BINARY_GRID = (0.6, 0.7, 0.8, 0.9)
LEVEL_GRID = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
BINARY_TARGET = 0.90
FINE_TARGET = 0.85
FAMILY_TARGET = 0.85
MIN_SUPPORT = 10

C_GENRE = 0.1
C_BINARY = 0.5
HOLDOUT_SHARE = 0.2


# ── inputs ────────────────────────────────────────────────────────────────────────


def load_ndjson(path):
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def load_taxonomy(path):
    """Taxonomy rows → list of dicts; raises SystemExit on an unusable file."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    rows = data.get("rows") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise SystemExit("--taxonomy: expected a list of genre_taxonomy rows")
    out = []
    for r in rows:
        if not isinstance(r, dict) or not {"id", "beatport_id", "kind", "name"} <= set(r):
            raise SystemExit(
                "--taxonomy: each row needs id, beatport_id, kind, name "
                "(export genre_taxonomy from the DB — see README)"
            )
        out.append(r)
    return out


def taxonomy_genres(rows):
    """``{taxonomy_id: class entry}`` for the GENRES (not sub-genres)."""
    out = {}
    for r in rows:
        if r.get("kind") != "genre":
            continue
        entry = {
            "taxonomy_id": int(r["id"]),
            "beatport_id": int(r["beatport_id"]),
            "name": r["name"],
            "family": r.get("family"),
            "category": r.get("category"),
        }
        entry["family"] = gc.class_family(entry)
        out[entry["taxonomy_id"]] = entry
    return out


def map_gold(answers, genres):
    """William's answers → ``({catalog_id: {lot, other, genre_id}}, stats)``.

    ``not_electronic`` → « Autre »; ``model`` / ``other_genre`` → the GENRE matched by
    name (case/space-insensitive), « Autre » when it is Open Format; ``unsure`` and
    unknown names are skipped and counted.
    """
    by_name = {e["name"].strip().casefold(): e for e in genres.values()}
    items, stats = {}, {
        "answers": 0,
        "unsure": 0,
        "not_electronic": 0,
        "open_format": 0,
        "electronic": 0,
        "unknown_name": 0,
        "unknown_names": [],
    }
    for a in answers:
        stats["answers"] += 1
        choice = a.get("choice")
        cid, lot = int(a["catalog_id"]), a.get("lot")
        if choice == "unsure":
            stats["unsure"] += 1
            continue
        if choice == "not_electronic":
            stats["not_electronic"] += 1
            items[cid] = {"lot": lot, "other": True, "genre_id": None}
            continue
        name = a.get("genre")
        entry = by_name.get(name.strip().casefold()) if isinstance(name, str) else None
        if choice not in ("model", "other_genre") or entry is None:
            stats["unknown_name"] += 1
            stats["unknown_names"].append(name)
            continue
        other = entry["family"] == OTHER
        stats["open_format" if other else "electronic"] += 1
        items[cid] = {"lot": lot, "other": other, "genre_id": entry["taxonomy_id"]}
    return items, stats


# ── target-gap simulation (trainer ONLY) ──────────────────────────────────────────


def _missing(record):
    raw = record.get("raw") or {}
    bpm = raw.get("bpm")
    return {
        "bpm": bpm is None or not (isinstance(bpm, (int, float)) and bpm > 0),
        "year": not (isinstance(raw.get("release_date"), str) and raw["release_date"][:4].isdigit()),
        "knn": not record.get("knn"),
        "deezer": gc.deezer_side(record.get("deezer_album_genres")) is None,
    }


def missing_rates(records):
    """Share of records missing each of bpm / year / knn / deezer."""
    if not records:
        return {}
    counts = dict.fromkeys(("bpm", "year", "knn", "deezer"), 0)
    for r in records:
        for k, v in _missing(r).items():
            counts[k] += v
    return {k: v / len(records) for k, v in counts.items()}


def blank_probabilities(train_rates, target_rates):
    """Per field, the probability to blank a PRESENT train value so the train missing
    rate matches the target's: ``(t - r) / (1 - r)``, clipped to [0, 1]."""
    out = {}
    for k, t in target_rates.items():
        r = train_rates.get(k, 0.0)
        out[k] = 0.0 if r >= 1 else min(1.0, max(0.0, (t - r) / (1 - r)))
    return out


def simulate_gaps(record, probs, rng):
    """Copy of ``record`` with fields blanked per ``probs`` (bpm/year/knn/deezer)."""
    rec = json.loads(json.dumps(record))
    raw = rec.setdefault("raw", {})
    if rng.random() < probs.get("bpm", 0.0):
        raw["bpm"] = None
    if rng.random() < probs.get("year", 0.0):
        raw["release_date"] = None
    if rng.random() < probs.get("knn", 0.0):
        rec["knn"] = None
        raw["has_embedding"] = False
    if rng.random() < probs.get("deezer", 0.0):
        rec["deezer_album_genres"] = None
    return rec


# ── fitting (numpy / scikit-learn, imported lazily) ─────────────────────────────


def _matrix(rows, names):
    import numpy as np

    return np.array([[float(r.get(n, 0.0)) for n in names] for r in rows], dtype=float)


def fit_logistic(X, y, C, max_iter):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    # scikit-learn >= 1.10 deprecates C in favour of alpha = 1/C (same model).
    reg = {"alpha": 1.0 / C} if "alpha" in LogisticRegression().get_params() else {"C": C}
    clf = LogisticRegression(max_iter=max_iter, **reg)
    return make_pipeline(StandardScaler(), clf).fit(X, y)


def export_softmax(pipe, names, n_classes):
    """Fitted pipeline → model block (rows in class index order 0..n-1)."""
    sc, clf = pipe[0], pipe[-1]
    classes = [int(c) for c in clf.classes_]
    if classes != list(range(n_classes)):
        raise ValueError(f"classes {classes} do not cover 0..{n_classes - 1}")
    coef, intercept = clf.coef_.tolist(), clf.intercept_.tolist()
    if len(coef) == 1:  # binary sklearn shape → equivalent 2-row softmax
        coef, intercept = [[0.0] * len(names), coef[0]], [0.0, intercept[0]]
    return {
        "features": list(names),
        "mean": sc.mean_.tolist(),
        "scale": sc.scale_.tolist(),
        "coef": coef,
        "intercept": intercept,
    }


def export_sigmoid(pipe, names):
    sc, clf = pipe[0], pipe[-1]
    if [int(c) for c in clf.classes_] != [0, 1]:
        raise ValueError("binary model needs both classes")
    return {
        "features": list(names),
        "mean": sc.mean_.tolist(),
        "scale": sc.scale_.tolist(),
        "coef": clf.coef_[0].tolist(),
        "intercept": float(clf.intercept_[0]),
    }


def build_classes(train_records, genres):
    """Class entries (taxonomy genres present as labels) + label index + skip count."""
    seen, skipped = {}, 0
    for r in train_records:
        label = (r.get("label") or {}).get("genre_id")
        gid = int(label) if label is not None else None
        if gid in genres:
            seen[gid] = seen.get(gid, 0) + 1
        else:
            skipped += 1
    entries = [genres[g] for g in sorted(seen)]
    return entries, seen, skipped


def train_genre_model(train_records, entries, counts, blank, *, seed=3, holdout=True):
    """Fit A. Returns ``(spec, block, pipe, metrics)``."""
    import numpy as np

    classes = [e["taxonomy_id"] for e in entries]
    index = {g: i for i, g in enumerate(classes)}
    n = sum(counts.values())
    prior = [(counts[g] + 1) / (n + len(classes)) for g in classes]
    spec = gc.build_spec(entries, prior)
    names = gc.genre_feature_names(spec)

    rng = random.Random(seed)
    rows, y = [], []
    for r in train_records:
        gid = (r.get("label") or {}).get("genre_id")
        if gid is None or int(gid) not in index:
            continue
        rows.append(gc.featurize(simulate_gaps(r, blank, rng), spec))
        y.append(index[int(gid)])
    X, y = _matrix(rows, names), np.array(y)

    metrics = {"n_train": int(len(y)), "n_classes": len(classes)}
    if holdout and len(y) >= 50:
        perm = np.random.default_rng(seed).permutation(len(y))
        cut = int(len(y) * (1 - HOLDOUT_SHARE))
        tr, te = perm[:cut], perm[cut:]
        hp = fit_logistic(X[tr], y[tr], C_GENRE, 500)
        pred = hp[-1].classes_[hp.predict_proba(X[te]).argmax(1)]
        fam = [spec["families"][str(g)] for g in classes]
        metrics["holdout"] = {
            "n": int(len(te)),
            "genre_acc": float((pred == y[te]).mean()),
            "family_acc": float(np.mean([fam[p] == fam[t] for p, t in zip(pred, y[te])])),
        }
    pipe = fit_logistic(X, y, C_GENRE, 500)
    return spec, export_softmax(pipe, names, len(classes)), pipe, metrics


def gold_rows(gold_records, gold_items, spec, block_a):
    """Per gold track with an answer: (cid, item, record, A probs, B variables)."""
    out = []
    for rec in gold_records:
        cid = int(rec["catalog_id"])
        item = gold_items.get(cid)
        if item is None:
            continue
        probs = gc.softmax_predict(gc.featurize(rec, spec), block_a)
        out.append((cid, item, rec, probs, gc.binary_features(rec, spec, probs)))
    return out


def _binary_report(p, y, grid):
    rows = []
    for t in grid:
        cov = [max(pi, 1 - pi) >= t for pi in p]
        n = sum(cov)
        ok = sum(1 for pi, yi, c in zip(p, y, cov) if c and int(pi >= 0.5) == yi)
        rows.append({"t": t, "coverage": n / len(p) if p else 0.0, "n": n,
                     "acc": ok / n if n else None})
    return rows


def cross_lot(rows):
    """Train B on one lot, test on the other (both directions)."""
    names = list(gc.BINARY_FEATURES)
    out = []
    for tr_lot, te_lot in ((1, 2), (2, 1)):
        tr = [r for r in rows if r[1]["lot"] == tr_lot]
        te = [r for r in rows if r[1]["lot"] == te_lot]
        y_tr = [int(r[1]["other"]) for r in tr]
        if not te or len(set(y_tr)) < 2:
            out.append({"train": tr_lot, "test": te_lot, "error": "lot sans les deux classes"})
            continue
        pipe = fit_logistic(_matrix([r[4] for r in tr], names), y_tr, C_BINARY, 1000)
        p = pipe.predict_proba(_matrix([r[4] for r in te], names))[:, 1].tolist()
        y_te = [int(r[1]["other"]) for r in te]
        acc = sum(int(pi >= 0.5) == yi for pi, yi in zip(p, y_te)) / len(y_te)
        out.append({"train": tr_lot, "test": te_lot, "n_train": len(tr), "n_test": len(te),
                    "acc": acc, "grid": _binary_report(p, y_te, BINARY_GRID)})
    return out


def level_report(rows, spec, genres):
    """Fine genre / family accuracy of A (renormalised on electronic) on the gold
    set's ELECTRONIC answers, by threshold."""
    fine, fam = [], []
    for _cid, item, _rec, probs, _b in rows:
        if item["other"] or item["genre_id"] is None:
            continue
        elec, mass = gc.electronic_distribution(probs, spec)
        if not elec:
            continue
        top = max(elec, key=lambda g: (elec[g], -g))
        top_fam = max(mass, key=lambda f: (mass[f], f))
        truth_fam = genres[item["genre_id"]]["family"]
        fine.append((elec[top], top == item["genre_id"]))
        fam.append((mass[top_fam], top_fam == truth_fam))

    def grid(pairs):
        res = []
        for t in LEVEL_GRID:
            cov = [ok for p, ok in pairs if p >= t]
            res.append({"t": t, "n": len(cov), "coverage": len(cov) / len(pairs) if pairs else 0.0,
                        "acc": sum(cov) / len(cov) if cov else None})
        return res

    return {"n": len(fine), "fine": grid(fine), "family": grid(fam)}


def propose(grids, target):
    """Lowest threshold whose accuracy ≥ target on ≥ MIN_SUPPORT tracks in EVERY grid."""
    for i, row in enumerate(grids[0]):
        if all(
            g[i]["acc"] is not None and g[i]["acc"] >= target and g[i]["n"] >= MIN_SUPPORT
            for g in grids
        ):
            return row["t"], True
    return grids[0][-1]["t"], False


# ── report ──────────────────────────────────────────────────────────────────────


def _pct(x):
    return "  —  " if x is None else f"{x * 100:5.1f}%"


def format_report(ctx):
    L = []
    L.append("== Genre classifier (C16 L5b) — rapport d'entraînement ==")
    L.append(f"Entraînement A : {ctx['a_metrics']['n_train']} titres Beatport, "
             f"{ctx['a_metrics']['n_classes']} genres ; labels hors taxonomie ignorés : "
             f"{ctx['skipped_labels']}")
    L.append(f"Trous simulés (proba d'effacer une valeur présente) : {ctx['blank']}")
    h = ctx["a_metrics"].get("holdout")
    if h:
        L.append(f"A, holdout Beatport ({h['n']} titres) : genre {_pct(h['genre_acc'])} "
                 f"famille {_pct(h['family_acc'])}")
    g = ctx["gold_stats"]
    L.append(f"Gold set : {g['answers']} réponses ; unsure {g['unsure']} ; pas électro "
             f"{g['not_electronic']} ; Open Format {g['open_format']} ; électro "
             f"{g['electronic']} ; nom inconnu {g['unknown_name']} {g['unknown_names']} ; "
             f"sans signaux exportés {ctx['gold_missing']}")
    L.append(f"B entraîné sur {ctx['n_gold']} titres du gold set")
    L.append("")
    L.append("-- Électro / Autre, validation croisée lot ↔ lot --")
    for d in ctx["cross"]:
        if "error" in d:
            L.append(f"  lot {d['train']} → lot {d['test']} : {d['error']}")
            continue
        L.append(f"  lot {d['train']} → lot {d['test']} (n={d['n_train']}→{d['n_test']}) "
                 f"juste sans seuil {_pct(d['acc'])}")
        for r in d["grid"]:
            L.append(f"    confiance ≥ {r['t']:.1f} : couverture {_pct(r['coverage'])} "
                     f"(n={r['n']}) juste {_pct(r['acc'])}")
    L.append("")
    lv = ctx["levels"]
    L.append(f"-- Genre fin / famille sur les réponses électro (n={lv['n']}) --")
    for f, fa in zip(lv["fine"], lv["family"]):
        L.append(f"  seuil {f['t']:.1f} : genre fin couverture {_pct(f['coverage'])} "
                 f"(n={f['n']}) juste {_pct(f['acc'])} | famille couverture "
                 f"{_pct(fa['coverage'])} (n={fa['n']}) juste {_pct(fa['acc'])}")
    L.append("")
    L.append("-- Seuils proposés --")
    for key, target in (("binary_min", BINARY_TARGET), ("fine_min", FINE_TARGET),
                        ("family_min", FAMILY_TARGET)):
        val, met = ctx["thresholds"][key], ctx["targets_met"][key]
        state = "cible atteinte" if met else "CIBLE NON ATTEINTE — valeur la plus stricte de la grille"
        L.append(f"  {key} = {val} (cible {target * 100:.0f} %, ≥ {MIN_SUPPORT} titres) : {state}")
    return "\n".join(L)


# ── main ────────────────────────────────────────────────────────────────────────


def run(args):
    taxonomy = load_taxonomy(args.taxonomy)
    genres = taxonomy_genres(taxonomy)
    train_records = load_ndjson(args.train)
    gold_records = load_ndjson(args.gold)
    with open(args.answers, encoding="utf-8") as fh:
        answers = json.load(fh)
    answers = answers.get("answers", answers) if isinstance(answers, dict) else answers

    entries, counts, skipped = build_classes(train_records, genres)
    if len(entries) < 2:
        raise SystemExit("--train: fewer than 2 known genres among the labels")

    train_rates = missing_rates(train_records)
    if args.target_sample:
        target_rates = missing_rates(load_ndjson(args.target_sample))
    else:
        target_rates = dict(BENCHMARK_TARGET_MISSING)
    blank = blank_probabilities(train_rates, target_rates)

    spec, block_a, _pipe_a, a_metrics = train_genre_model(
        train_records, entries, counts, blank, seed=args.seed
    )

    gold_items, gold_stats = map_gold(answers, genres)
    rows = gold_rows(gold_records, gold_items, spec, block_a)
    gold_missing = len(set(gold_items) - {r[0] for r in rows})
    y_all = [int(r[1]["other"]) for r in rows]
    if len(set(y_all)) < 2:
        raise SystemExit("--gold: the answered tracks need both électro and Autre")

    cross = cross_lot(rows)
    levels = level_report(rows, spec, genres)
    binary_grids = [d["grid"] for d in cross if "grid" in d]
    thresholds, met = {}, {}
    if binary_grids:
        thresholds["binary_min"], met["binary_min"] = propose(binary_grids, BINARY_TARGET)
    else:
        thresholds["binary_min"], met["binary_min"] = BINARY_GRID[-1], False
    thresholds["fine_min"], met["fine_min"] = propose([levels["fine"]], FINE_TARGET)
    thresholds["family_min"], met["family_min"] = propose([levels["family"]], FAMILY_TARGET)

    names_b = list(gc.BINARY_FEATURES)
    pipe_b = fit_logistic(_matrix([r[4] for r in rows], names_b), y_all, C_BINARY, 1000)
    block_b = export_sigmoid(pipe_b, names_b)

    model = {
        "format": gc.MODEL_FORMAT,
        "version": gc.MODEL_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "classes": entries,
        "featurize": spec,
        "model_a": block_a,
        "model_b": block_b,
        "thresholds": thresholds,
        "metrics": {
            "genre_model": a_metrics,
            "gold": gold_stats,
            "n_gold": len(rows),
            "cross_lot": cross,
            "levels": levels,
            "targets_met": met,
            "blank_probabilities": blank,
            "target_missing_rates": target_rates,
        },
    }
    ctx = {
        "a_metrics": a_metrics, "skipped_labels": skipped,
        "blank": {k: round(v, 3) for k, v in blank.items()},
        "gold_stats": gold_stats, "gold_missing": gold_missing, "n_gold": len(rows),
        "cross": cross, "levels": levels, "thresholds": thresholds, "targets_met": met,
    }
    return model, format_report(ctx)


def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--train", required=True)
    p.add_argument("--gold", required=True)
    p.add_argument("--answers", required=True)
    p.add_argument("--taxonomy", required=True)
    p.add_argument("--target-sample", default=None)
    p.add_argument("--out", default="model.json")
    p.add_argument("--report", default=None, help="default: <out>.report.txt")
    p.add_argument("--seed", type=int, default=3)
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    model, report = run(args)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(model, fh, ensure_ascii=False)
    report_path = args.report or os.path.splitext(args.out)[0] + ".report.txt"
    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write(report + "\n")
    print(report)
    print(f"\nmodèle écrit : {args.out} ; rapport : {report_path}")
    return model


if __name__ == "__main__":
    main()
