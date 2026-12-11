"""Genre benchmark: each signal alone, then combined (HistGradientBoosting, 5-fold CV).

usage: python -I eval_signals.py [pool_size] [--knn knn_all.out]
"""
import sys, pickle, re, collections
import numpy as np, pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.model_selection import cross_val_predict, StratifiedKFold

S = pickle.load(open("signals.pkl", "rb"))
genres, label, cat, pairs, counts, nbr, emb = (S[k] for k in ("genres", "label", "cat", "pairs", "counts", "nbr", "emb"))
NG = len(genres)
FAM = {
 'House': ['House','Deep House','Tech House','Afro House','Organic House','Jackin House','Funky House','Bass House','Progressive House','Melodic House & Techno','Indie Tech','Minimal / Deep Tech','Nu Disco / Disco','Indie Dance','Latin Electronic','Amapiano'],
 'Techno': ['Techno (Peak Time / Driving)','Techno (Raw / Deep / Hypnotic)','Hard Techno','Electro (Classic / Detroit / Modern)'],
 'Trance': ['Trance (Main Floor)','Trance (Raw / Deep / Hypnotic)','Psy-Trance'],
 'Bass': ['Drum & Bass','Dubstep','140 / Deep Dubstep / Grime','Breaks / Breakbeat / UK Bass','UK Garage / Bassline','Bass / Club','Trap / Future Bass'],
 'Hard': ['Hard Dance / Hardcore / Neo Rave'],
 'Mainstage/Pop': ['Mainstage','Dance / Pop','Pop'],
 'Chill': ['Electronica','Ambient / Experimental','Downtempo'],
 'Open': ['Hip-Hop','R&B','Rock','Latin','Caribbean','African','Brazilian Funk','Country'],
 'Tools': ['DJ Tools / Acapellas','DJ Edits'],
}
fam_of = np.array([next(f for f, gs in FAM.items() if g in gs) for g in genres])

args = sys.argv[1:]
knn_file = None
if "--knn" in args:
    knn_file = args[args.index("--knn") + 1]
    args = [a for a in args if a not in ("--knn", knn_file)]
rng = np.random.default_rng(7)
labeled_ids = label.index[label.index.isin(cat.index)].to_numpy()

knn = {}
if knn_file:
    import csv
    for row in csv.reader(open(knn_file)):
        if len(row) != 3 or not row[0].isdigit(): continue
        q, c, d = int(row[0]), int(row[1]), float(row[2])
        if c == q or c not in label.index: continue
        knn.setdefault(q, []).append(int(label[c]))
    pool = np.array([q for q in knn if q in cat.index])
    print("pool = KNN sample (stratified)", len(pool))
else:
    n = int(args[0]) if args else 40000
    pool = rng.choice(labeled_ids, size=n, replace=False)
    print("pool = random natural sample", len(pool))
y = label.reindex(pool).to_numpy().astype(int)

def group_signal(name, ids, loo_y=None):
    """Sum of labeled genre counts over the keys of each id, minus self (leave-one-out)."""
    p = pairs[name]; m = counts[name]
    sub = p[p["catalog_id"].isin(ids)].drop_duplicates(subset=["catalog_id", "key"])
    sub = sub[sub["key"].isin(m.index)]
    out = np.zeros((len(ids), NG))
    pos = pd.Series(np.arange(len(ids)), index=ids)
    rows = pos.reindex(sub["catalog_id"]).to_numpy()
    mat = m.reindex(sub["key"]).to_numpy()
    np.add.at(out, rows, mat)
    if loo_y is not None:  # each key counted the id itself 'selfw' times (default once)
        w = sub["selfw"].to_numpy() if "selfw" in sub.columns else np.ones(len(sub))
        nk = np.bincount(rows, weights=w, minlength=len(ids))
        out[np.arange(len(ids)), loo_y] -= nk
    return np.clip(out, 0, None)

def nbr_signal(ids):
    return nbr.reindex(ids).fillna(0).to_numpy()

def numeric(ids, simulate_target=False):
    """Track-level features. Key is dropped (never present on the target). With
    simulate_target, bpm / year are blanked at the target's missing rates (47 % / 77 %)
    so the model learns to cope with them missing."""
    c = cat.reindex(ids)
    t = c["title"].fillna("").str.lower()
    bpm = c["bpm"].to_numpy(dtype=float).copy()
    year = pd.to_datetime(c["release_date"], errors="coerce").dt.year.to_numpy(dtype=float).copy()
    if simulate_target:
        r = np.random.default_rng(3)
        bpm[r.random(len(bpm)) < 0.47] = np.nan
        year[r.random(len(year)) < 0.77] = np.nan
    feats = pd.DataFrame({
        "bpm": np.nan_to_num(bpm, nan=0), "bpm_missing": np.isnan(bpm).astype(float),
        "dur": (c["duration_ms"] / 1000).fillna(0).to_numpy(), "dur_missing": c["duration_ms"].isna().astype(float).to_numpy(),
        "year": np.nan_to_num(year, nan=0), "year_missing": np.isnan(year).astype(float),
        "has_dz": c["has_dz"].astype(str).str.startswith("t").astype(float).to_numpy(),
        "emb": np.isin(ids, list(emb)).astype(float),
    })
    for kw in ["remix", "dub", "vip", "edit", "radio", "feat", "live", "instrumental", "acapella", "rework", "bootleg"]:
        feats["t_" + kw] = t.str.contains(kw, regex=False).astype(float)
    return feats.to_numpy(dtype=float), list(feats.columns)

import os
GROUPS = ["artist", "album", "album_label", "isrc_reg", "set", "set_dj", "set_channel", "playlist",
          "artist_main", "artist_feat", "artist_as_dj", "artist_mates"]
if os.environ.get("SIGNALS"): GROUPS = os.environ["SIGNALS"].split(",")
GROUPS = [g for g in GROUPS if g in pairs]
sig = {g: group_signal(g, pool, y) for g in GROUPS}
if not os.environ.get("SIGNALS") or "set_neighbours" in os.environ["SIGNALS"]:
    sig["set_neighbours"] = nbr_signal(pool)
if knn:
    k = np.zeros((len(pool), NG))
    for i, q in enumerate(pool):
        for g in knn[q][:20]: k[i, g] += 1
    sig["audio_knn"] = k

def acc_report(name, pred, mask=None):
    m = np.ones(len(y), bool) if mask is None else mask
    if m.sum() == 0: return
    ok = pred[m] == y[m]; fo = fam_of[pred[m]] == fam_of[y[m]]
    rec = [ok[y[m] == g].mean() for g in range(NG) if (y[m] == g).sum() >= 5]
    print(f"  {name:16s} couverture {m.mean()*100:5.1f}%  genre {ok.mean()*100:5.1f}%  famille {fo.mean()*100:5.1f}%  (rappel moyen/genre {np.mean(rec)*100:4.1f}%)")

print("\n== chaque signal seul (sur les titres où il existe) ==")
prior = np.bincount(y, minlength=NG)
acc_report("prior (genre le + fréquent)", np.full(len(y), prior.argmax()))
for name, v in sig.items():
    has = v.sum(1) > 0
    acc_report(name, v.argmax(1), has)

# target coverage (tracks without Beatport, visible)
tgt = cat.index[~cat["has_bp"].astype(str).str.startswith("t")].to_numpy()
print(f"\n== couverture sur la cible ({len(tgt)} titres sans Beatport) ==")
cov = {}
for g in GROUPS:
    v = group_signal(g, tgt)
    cov[g] = v.sum(1) > 0
    print(f"  {g:16s} {cov[g].mean()*100:5.1f}%")
cov["set_neighbours"] = nbr.index.isin(tgt) if False else np.isin(tgt, nbr.index.to_numpy())
print(f"  {'set_neighbours':16s} {cov['set_neighbours'].mean()*100:5.1f}%")
ct = cat.reindex(tgt)
print(f"  {'bpm':16s} {ct['bpm'].notna().mean()*100:5.1f}%")
print(f"  {'audio (embedding)':16s} {np.isin(tgt, list(emb)).mean()*100:5.1f}%")
anyctx = np.zeros(len(tgt), bool)
for g in ["artist", "set", "set_neighbours", "isrc_reg", "album_label"]: anyctx |= cov[g]
print(f"  au moins artiste/set/isrc/label: {anyctx.mean()*100:5.1f}%")

# combined model: logistic regression on per-signal log-likelihood ratios
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline
prior = (np.bincount(y, minlength=NG) + 1) / (len(y) + NG)
def llr(v, a=1.0):
    t = v.sum(1, keepdims=True)
    return np.log(((v + a * NG * prior) / (t + a * NG)) / prior)
num, num_names = numeric(pool, simulate_target=True)
num = np.nan_to_num(num, nan=-1)
names = list(num_names)
blocks = [num]
for name, v in sig.items():
    blocks.append(llr(v)); names += [f"{name}:{g}" for g in genres]
    blocks.append(np.log1p(v.sum(1, keepdims=True))); names.append(f"{name}:n")
X = np.hstack(blocks)
print("\nfeatures", X.shape)

def fit_eval(X, tag):
    clf = make_pipeline(StandardScaler(), LogisticRegression(max_iter=500, C=0.1))
    cv = StratifiedKFold(5, shuffle=True, random_state=0)
    P = cross_val_predict(clf, X, y, cv=cv, method="predict_proba")
    classes = np.unique(y)
    pred = classes[P.argmax(1)]; conf = P.max(1)
    print(f"\n== combiné: {tag} ==")
    acc_report("tous", pred)
    for t in (0.3, 0.5, 0.6, 0.7, 0.8, 0.9):
        acc_report(f"confiance>={t}", pred, conf >= t)
    return pred, conf, P

pred, conf, P = fit_eval(X, "tous signaux")
if knn:
    keep = [i for i, n in enumerate(names) if not n.startswith("audio_knn")]
    fit_eval(X[:, keep], "sans audio")
    keep = [i for i, n in enumerate(names) if n.startswith("audio_knn")]
    fit_eval(X[:, keep], "audio seul")

# per-genre recall of the combined model
print("\n== par genre (combiné) ==")
for g in sorted(range(NG), key=lambda g: -(pred[y == g] == g).mean() if (y == g).any() else 0):
    m = y == g
    if m.sum() < 5: continue
    wrong = collections.Counter(pred[m & (pred != g)]).most_common(2)
    print(f"  {(pred[m]==g).mean()*100:5.1f}%  n={m.sum():5d}  {genres[g]:38s} -> {', '.join(f'{genres[w]} {c}' for w,c in wrong)}")

# estimate target accuracy by reweighting on signal availability profile
def profile(has_artist, has_set, has_isrc, has_bpm):
    return has_artist * 8 + has_set * 4 + has_isrc * 2 + has_bpm
pp = profile(sig["artist"].sum(1) > 0, (sig["set"].sum(1) > 0) | (sig["set_neighbours"].sum(1) > 0), sig["isrc_reg"].sum(1) > 0, sig["album_label"].sum(1) > 0)
tp = profile(cov["artist"], cov["set"] | cov["set_neighbours"], cov["isrc_reg"], cov["album_label"])
print("\n== estimation sur la cible (repondération par profil de signaux: artiste/set/isrc/label) ==")
est, estf, covd = 0, 0, 0
for b in range(16):
    ts = (tp == b).mean()
    m = pp == b
    if ts == 0: continue
    a = (pred[m] == y[m]).mean() if m.sum() >= 20 else np.nan
    f = (fam_of[pred[m]] == fam_of[y[m]]).mean() if m.sum() >= 20 else np.nan
    print(f"  profil art={b>>3&1} set={b>>2&1} isrc={b>>1&1} label={b&1}: cible {ts*100:5.1f}%  pool n={m.sum():6d}  genre {a*100 if a==a else float('nan'):5.1f}%  famille {f*100 if f==f else float('nan'):5.1f}%")
    if a == a: est += ts * a; estf += ts * f; covd += ts
print(f"  => cible estimée: genre {est/covd*100:.1f}%  famille {estf/covd*100:.1f}%  (sur {covd*100:.0f}% de la cible représentée)")
