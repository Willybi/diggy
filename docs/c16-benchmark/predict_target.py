"""Train the combined model on a Beatport pool, predict the 200 target tracks.

Writes review_items.json: one item per target track with model top-3, audio vote,
Discogs hint and display info, for the human validation page.
"""
import sys, json, csv, collections
import numpy as np, pandas as pd
sys.argv = ["x", "20000"]
src = open("eval_signals.py", encoding="utf-8").read().split("def acc_report")[0]
exec(src)  # defines pool, y, sig (LOO), group_signal, nbr_signal, numeric, genres, NG, FAM, fam_of...
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline

prior = (np.bincount(y, minlength=NG) + 1) / (len(y) + NG)
def llr(v, a=1.0):
    t = v.sum(1, keepdims=True)
    return np.log(((v + a * NG * prior) / (t + a * NG)) / prior)
def features(ids, sigs, sim=False):
    num, _ = numeric(ids, simulate_target=sim)
    blocks = [np.nan_to_num(num, nan=-1)]
    for name in sigs:
        v = sigs[name]; blocks += [llr(v), np.log1p(v.sum(1, keepdims=True))]
    return np.hstack(blocks)

names = list(sig.keys())
clf = make_pipeline(StandardScaler(), LogisticRegression(max_iter=500, C=0.1)).fit(features(pool, sig, sim=True), y)

import os
E = os.environ.get
if E("IDS_FILE"):
    tids = np.array([int(x) for x in open(E("IDS_FILE")).read().strip().split(",")])
else:
    tids = np.array([int(x) for x in open("discogs_ids.txt").read().splitlines()[1].split(",")])
tsig = {g: group_signal(g, tids) for g in GROUPS}
if "set_neighbours" in names: tsig["set_neighbours"] = nbr_signal(tids)
P = clf.predict_proba(features(tids, tsig))
classes = clf.classes_

knn = collections.defaultdict(list)
for row in csv.reader(open(E("KNN_FILE","knn_target.out"))):
    if len(row) == 3 and row[0].isdigit() and row[0] != row[1] and int(row[1]) in label.index:
        knn[int(row[0])].append(int(label[int(row[1])]))
disc = {json.loads(l)["catalog_id"]: json.loads(l) for l in open(E("DISCOGS_FILE","discogs_out.ndjson"), encoding="utf-8")}
dz = {}
for f in ("deezer_genres.ndjson", "dz5k_genres.ndjson"):
    for l in open(f, encoding="utf-8"):
        x = json.loads(l); dz.setdefault(x["catalog_id"], x)
info = {int(r["id"]): r for r in csv.DictReader(open(E("INFO_FILE","target_info.csv"), encoding="utf-8"))}

items = []
for i, cid in enumerate(tids):
    order = np.argsort(-P[i])[:3]
    top = [{"genre": genres[classes[j]], "p": round(float(P[i, j]), 2)} for j in order]
    kv = collections.Counter(knn.get(cid, [])[:20]).most_common(2)
    d = disc.get(int(cid), {})
    dg, ds = collections.Counter(), collections.Counter()
    for h in (d.get("hits") or [])[:2]:
        dg.update(h.get("genre") or []); ds.update(h.get("style") or [])
    inf = info.get(int(cid), {})
    support = {g: int(tsig[g][i].sum()) for g in tsig}
    items.append({
        "id": int(cid), "title": inf.get("title"), "artist": inf.get("artist"), "album": inf.get("album") or None,
        "year": (inf.get("release_date") or "")[:4] or None, "bpm": inf.get("bpm") or None,
        "raw_genres": (inf.get("genres") or "{}").strip("{}").replace('"', "") or None,
        "nsets": int(inf.get("nsets") or 0), "deezer_id": inf.get("deezer_id") or None,
        "model": top,
        "audio": [{"genre": genres[g], "votes": c} for g, c in kv],
        "deezer_genres": dz.get(int(cid), {}).get("genres") or None,
        "discogs": {"genres": [k for k, _ in dg.most_common(3)], "styles": [k for k, _ in ds.most_common(4)]} if dg else None,
        "support": {"artiste": support.get("artist", 0), "sets": support.get("set", 0), "isrc": support.get("isrc_reg", 0)},
    })
json.dump(items, open(E("OUT_FILE","review_items.json"), "w", encoding="utf-8"), ensure_ascii=False)
print(len(items), "items")
c = collections.Counter(it["model"][0]["genre"] for it in items); print(c.most_common(12))
print("conf>=0.5:", sum(it["model"][0]["p"] >= 0.5 for it in items))
