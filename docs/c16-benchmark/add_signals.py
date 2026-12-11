"""Add artist-centred signals to signals.pkl.

New group signals (pairs carry an optional 'selfw' = how many times the track's own
label is inside the key's counts, subtracted for leave-one-out):
  artist_main   : genres of the other tracks of the PRIMARY artist (position 0)
  artist_feat   : genres of the other tracks of featured / secondary artists
  artist_as_dj  : genres of what the track's artist plays when credited as DJ of a set
  artist_mates  : genres of every track played in the same sets as the artist's tracks
"""
import pickle
import numpy as np, pandas as pd
from scipy import sparse

S = pickle.load(open("signals.pkl", "rb"))
label, cat, pairs, counts = S["label"], S["cat"], S["pairs"], S["counts"]
NG = len(S["genres"])
ca = pd.read_csv("sig/catalog_artists.csv.gz")
ca = ca[ca["catalog_id"].isin(cat.index)]

def counts_of(p):
    pl = p.join(label, on="catalog_id").dropna(subset=["y"])
    return pl.groupby(["key", "y"]).size().unstack(fill_value=0).reindex(columns=range(NG), fill_value=0)

for name, sub in (("artist_main", ca[ca["position"] == 0]), ("artist_feat", ca[ca["position"] > 0])):
    p = sub[["catalog_id", "artist_id"]].rename(columns={"artist_id": "key"}).drop_duplicates()
    pairs[name] = p; counts[name] = counts_of(p)
    print(name, len(p), len(counts[name]))

# artist_as_dj: key = artist, counts = genres of the tracks in sets where he is DJ
dj_counts = counts["set_dj"]
p = ca[["catalog_id", "artist_id"]].rename(columns={"artist_id": "key"}).drop_duplicates()
p = p[p["key"].isin(dj_counts.index)].copy()
inself = pairs["set_dj"].assign(selfw=1)  # (track, dj) pairs: the track was played by that dj
p = p.merge(inself, on=["catalog_id", "key"], how="left").fillna({"selfw": 0})
pairs["artist_as_dj"] = p; counts["artist_as_dj"] = dj_counts
print("artist_as_dj", len(p), "artists who DJ", p["key"].nunique())

# artist_mates: sum over sets containing any track of the artist of that set's labeled genre counts
st_pairs = pairs["set"]  # (catalog_id, key=set_id), good sets only
set_counts = counts["set"]
a_s = st_pairs.merge(ca[["catalog_id", "artist_id"]], on="catalog_id")[["artist_id", "key"]].drop_duplicates()
a_s = a_s[a_s["key"].isin(set_counts.index)]
art_idx = {a: i for i, a in enumerate(a_s["artist_id"].unique())}
set_idx = pd.Series(np.arange(len(set_counts)), index=set_counts.index)
A = sparse.csr_matrix((np.ones(len(a_s)), (a_s["artist_id"].map(art_idx), set_idx.reindex(a_s["key"]).to_numpy())),
                      shape=(len(art_idx), len(set_counts)))
M = A @ sparse.csr_matrix(set_counts.to_numpy())
mates = pd.DataFrame(M.toarray(), index=list(art_idx.keys()), columns=range(NG))
nsets = st_pairs.groupby("catalog_id").size().rename("selfw")
p = ca[["catalog_id", "artist_id"]].rename(columns={"artist_id": "key"}).drop_duplicates()
p = p[p["key"].isin(mates.index)].join(nsets, on="catalog_id").fillna({"selfw": 0})
pairs["artist_mates"] = p; counts["artist_mates"] = mates
print("artist_mates", len(p), "artists", len(mates))

pickle.dump(S, open("signals.pkl", "wb"))
print("saved")
