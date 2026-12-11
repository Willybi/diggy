"""Electronic vs « Autre » on William's 168 validated tracks.

Signals: audio neighbours, Discogs, Deezer album genre, set presence, artist / set /
ISRC genre profiles, and the genre model's own probability mass on non-electronic genres.
Evaluated one by one, as a simple cascade, and as a small logistic regression
(leave-one-out on the 168, few features so it cannot memorise).
"""
import json, glob, os, csv, collections
import numpy as np
import os
os.environ.update(IDS_FILE="both/ids.txt", KNN_FILE="both/knn.out", DISCOGS_FILE="both/discogs.ndjson", INFO_FILE="both/info.csv", OUT_FILE="both/items.json")
exec(open("predict_target.py", encoding="utf-8").read())  # -> tids, tsig, P, classes, genres, items written

OPEN = {'Hip-Hop', 'R&B', 'Rock', 'Latin', 'Caribbean', 'African', 'Brazilian Funk', 'Country', 'Pop'}
open_idx = np.array([g in OPEN for g in genres])
DZ_ELEC = {"Electro", "Dance", "Techno/House", "Trance", "Dubstep", "Drum & Bass", "Breakbeat", "Chill Out/Trip-Hop/Lounge", "Electro Pop/Electro Rock", "Electronic"}

items = {it["id"]: it for it in json.load(open("both/items.json", encoding="utf-8"))}
ans = {}
LOT = {}
for f in glob.glob("review_db/answers/*.json") + glob.glob("lot2/review_db/answers/*.json"):
    LOT[int(os.path.basename(f)[:-5])] = 2 if f.startswith("lot2") else 1
    d = json.load(open(f, encoding="utf-8")); d = d.get("data", d); ans[int(os.path.basename(f)[:-5])] = d
info = {int(r["id"]): r for r in csv.DictReader(open("both/info.csv", encoding="utf-8"))}
dz = {}
for _f in ("deezer_genres.ndjson", "dz5k_genres.ndjson"):
    for _l in open(_f, encoding="utf-8"):
        _x = json.loads(_l); dz.setdefault(_x["catalog_id"], _x)

def truth_not_elec(a):
    return a["choice"] == "not_electronic" or (a.get("genre") in OPEN)

pos = {int(c): i for i, c in enumerate(tids)}
rows, ys, ids = [], [], []
for cid, a in ans.items():
    if a["choice"] == "unsure": continue
    i = pos[cid]; it = items[cid]
    def open_share(v):
        t = v.sum(); return (v[open_idx].sum() / t, 1.0) if t > 0 else (0.5, 0.0)
    au = it["audio"]
    kn = [g for g in []]
    # audio: recompute share over the 20 votes from knn dict built in predict_target
    votes = knn.get(cid, [])[:20]
    a_share, a_has = ((sum(genres[g] in OPEN for g in votes) / len(votes)), 1.0) if votes else (0.5, 0.0)
    d = it["discogs"]
    disc = 0.0 if not d else (1.0 if "Electronic" in d["genres"] else -1.0)
    g = dz.get(cid, {}).get("genres")
    deez = 0.0 if not g else (1.0 if set(g) & DZ_ELEC else -1.0)
    ar, ar_has = open_share(tsig["artist"][i]); st, st_has = open_share(tsig["set"][i]); isr, isr_has = open_share(tsig["isrc_reg"][i])
    p_open = float(P[i][np.isin(classes, np.nonzero(open_idx)[0])].sum())
    nsets = int(info[cid]["nsets"])
    rows.append({"audio_open": a_share, "audio_has": a_has, "discogs": disc, "deezer": deez,
                 "in_sets": float(nsets > 0), "log_sets": np.log1p(nsets),
                 "artist_open": ar, "artist_has": ar_has, "set_open": st, "set_has": st_has,
                 "isrc_open": isr, "isrc_has": isr_has, "model_p_open": p_open})
    ys.append(int(truth_not_elec(a))); ids.append(cid)
y = np.array(ys); names = list(rows[0].keys()); X = np.array([[r[k] for k in names] for r in rows])
print(f"\n{len(y)} titres, dont pas électro {y.sum()} ({y.mean()*100:.0f}%)")

def rep(name, pred, mask=None):
    m = np.ones(len(y), bool) if mask is None else mask
    if not m.any(): return
    acc = (pred[m] == y[m]).mean()
    ne = (y[m] == 1); el = ~ne
    print(f"  {name:38s} couverture {m.mean()*100:4.0f}%  juste {acc*100:4.0f}%  (pas-électro repérés {((pred[m]==1)&ne).sum()}/{ne.sum()}, électro gardés {((pred[m]==0)&el).sum()}/{el.sum()})")

print("\n== chaque indice seul ==")
col = {n: X[:, k] for k, n in enumerate(names)}
rep("toujours 'pas électro'", np.ones(len(y), int))
rep("audio: >50% voisins Open/Pop", (col["audio_open"] > 0.5).astype(int), col["audio_has"] > 0)
rep("Discogs: pas 'Electronic'", (col["discogs"] < 0).astype(int), col["discogs"] != 0)
rep("Deezer album: pas électro", (col["deezer"] < 0).astype(int), col["deezer"] != 0)
rep("jamais en set", (col["in_sets"] == 0).astype(int))
rep("artiste: >50% titres Open/Pop", (col["artist_open"] > 0.5).astype(int), col["artist_has"] > 0)
rep("sets: >50% voisins Open/Pop", (col["set_open"] > 0.5).astype(int), col["set_has"] > 0)
rep("ISRC: >50% Open/Pop", (col["isrc_open"] > 0.5).astype(int), col["isrc_has"] > 0)
rep("modèle genre: proba Open > 50%", (col["model_p_open"] > 0.5).astype(int))

print("\n== cascade simple (premier indice disponible) ==")
for order in (["deezer", "discogs", "audio"], ["discogs", "deezer", "audio"], ["audio", "deezer", "discogs"]):
    pred = np.full(len(y), -1)
    for k in order:
        if k == "audio": v = np.where(col["audio_has"] > 0, (col["audio_open"] > 0.5).astype(int), -1)
        else: v = np.where(col[k] != 0, (col[k] < 0).astype(int), -1)
        pred = np.where(pred == -1, v, pred)
    cov = pred != -1
    rep(" > ".join(order), np.where(cov, pred, 1), cov)
    rep(" > ".join(order) + " (+ défaut 'pas électro')", np.where(cov, pred, 1))

print("\n== régression logistique (leave-one-out sur les 168) ==")
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
def loo(feats, C=0.5):
    idx = [names.index(f) for f in feats]; Xs = X[:, idx]; p = np.zeros(len(y))
    for k in range(len(y)):
        m = np.arange(len(y)) != k
        sc = StandardScaler().fit(Xs[m]); clf = LogisticRegression(C=C, max_iter=1000).fit(sc.transform(Xs[m]), y[m])
        p[k] = clf.predict_proba(sc.transform(Xs[k:k+1]))[0, 1]
    return p
sets = {
  "audio seul": ["audio_open", "audio_has"],
  "audio + Deezer + Discogs": ["audio_open", "audio_has", "deezer", "discogs"],
  "+ sets": ["audio_open", "audio_has", "deezer", "discogs", "in_sets", "log_sets", "set_open", "set_has"],
  "tout": names,
}
best = None
for tag, feats in sets.items():
    p = loo(feats)
    pred = (p > 0.5).astype(int)
    rep(tag, pred)
    if tag == "tout": best = p
    if tag == "+ sets": best_sets = p
print("\n  seuil de confiance (modèle 'tout'): ")
conf = np.maximum(best, 1 - best)
for t in (0.6, 0.7, 0.8, 0.9):
    rep(f"    confiance >= {t}", (best > 0.5).astype(int), conf >= t)
clf = LogisticRegression(C=0.5, max_iter=1000).fit(StandardScaler().fit_transform(X), y)
print("\n  poids (standardisés, modèle 'tout', + = pousse vers 'pas électro'):")
for n, w in sorted(zip(names, clf.coef_[0]), key=lambda x: -abs(x[1])): print(f"    {n:14s} {w:+.2f}")
json.dump({"ids": ids, "y": y.tolist(), "p": best.tolist()}, open("binary_loo.json", "w"))

lot = np.array([LOT[c] for c in ids])
print("\n== validation croisée entre lots (vrai test) ==")
for tr_l, te_l in ((1, 2), (2, 1)):
    for tag, feats in sets.items():
        idx = [names.index(f) for f in feats]
        m_tr, m_te = lot == tr_l, lot == te_l
        sc = StandardScaler().fit(X[m_tr][:, idx]); clf = LogisticRegression(C=0.5, max_iter=1000).fit(sc.transform(X[m_tr][:, idx]), y[m_tr])
        p = clf.predict_proba(sc.transform(X[m_te][:, idx]))[:, 1]
        pred = (p > 0.5).astype(int); yt = y[m_te]; conf = np.maximum(p, 1 - p)
        line = f"  appris lot {tr_l} -> testé lot {te_l} | {tag:26s} juste {(pred==yt).mean()*100:4.0f}%"
        for t in (0.8, 0.9):
            mm = conf >= t
            line += f" | conf>={t}: {mm.mean()*100:3.0f}% couverts, {(pred[mm]==yt[mm]).mean()*100:3.0f}% justes" if mm.any() else ""
        print(line)
print("\nlot 2 seul : pas électro", y[lot == 2].mean(), "n", (lot == 2).sum())
# genre-model accuracy (top-1 / top-3) per lot, on all known answers and on the electronic ones
OPEN_G = OPEN
for L in (1, 2):
    ok1 = ok3 = n = e_ok = e_n = 0
    for c, a in ans.items():
        if LOT[c] != L or a["choice"] == "unsure": continue
        t = a["genre"] if a["choice"] in ("model", "other_genre") else "NOT_ELEC"
        props = [m["genre"] for m in items[c]["model"]]
        n += 1; ok1 += t == props[0]; ok3 += t in props
        if t != "NOT_ELEC" and t not in OPEN_G: e_n += 1; e_ok += t == props[0]
    print(f"lot {L}: modèle genre top-1 {ok1/n*100:.0f}%  top-3 {ok3/n*100:.0f}%  (n={n}) ; sur l'électro seul genre juste {e_ok/max(1,e_n)*100:.0f}% (n={e_n})")
# genre accuracy on electronic truth, lot 2
