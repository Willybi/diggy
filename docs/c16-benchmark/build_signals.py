"""Build per-track genre signals (leave-one-out) for the genre benchmark.

Output: signals.pkl = dict with
  genres: list of 47 genre names
  label: Series catalog_id -> genre index (Beatport truth, from reread.ndjson)
  cat: catalog DataFrame (visible rows)
  groups: {signal_name: (pairs DataFrame [catalog_id,key], counts dict key->np.array)}
"""
import json, re, pickle, sys
import numpy as np, pandas as pd

D = "sig/"
genres, lab = [], {}
gi = {}
for line in open("reread.ndjson", encoding="utf-8"):
    r = json.loads(line)
    if r["found"] and r["genre"]:
        g = r["genre"][1]
        if g not in gi:
            gi[g] = len(genres); genres.append(g)
        lab[r["catalog_id"]] = gi[g]
label = pd.Series(lab, name="y")
NG = len(genres)
print("labeled", len(label), "genres", NG)

cat = pd.read_csv(D + "catalog.csv.gz", dtype={"isrc": str, "label": str, "key": str})
cat = cat.set_index("id")
print("catalog", len(cat))

ca = pd.read_csv(D + "catalog_artists.csv.gz")
cal = pd.read_csv(D + "catalog_albums.csv.gz")
alb = pd.read_csv(D + "albums.csv.gz", dtype={"label": str}).set_index("id")
st = pd.read_csv(D + "set_tracks.csv.gz")
sets = pd.read_csv(D + "sets.csv.gz", dtype={"channel_canonical": str}).set_index("id")
sa = pd.read_csv(D + "set_artists.csv.gz")
rt = pd.read_csv(D + "radar_tracks.csv.gz")
emb = set(pd.read_csv(D + "embedded.csv.gz")["catalog_id"])

def norm_label(s):
    if not isinstance(s, str): return None
    s = re.sub(r"\s+(records|recordings|music|ltd|limited|inc|digital)\.?$", "", s.strip().lower())
    return s or None

pairs = {}
# artist (all credited artists)
pairs["artist"] = ca[["catalog_id", "artist_id"]].rename(columns={"artist_id": "key"})
# album siblings
pairs["album"] = cal.rename(columns={"album_id": "key"})
# label via Deezer album label (catalog.label is Beatport-sourced on labeled rows -> leak)
al = cal.join(alb["label"], on="album_id").dropna(subset=["label"])
al["key"] = al["label"].map(norm_label)
pairs["album_label"] = al.dropna(subset=["key"])[["catalog_id", "key"]].drop_duplicates()
# ISRC registrant (country + registrant code = first 5 chars)
isr = cat["isrc"].dropna().str.upper().str[:5]
pairs["isrc_reg"] = pd.DataFrame({"catalog_id": isr.index, "key": isr.values})
# whole-set context (real sets only, reliable)
good = sets[(sets["source"] != "virtual") & (~sets["unreliable"].astype(str).str.startswith("t"))].index
stg = st[st["set_id"].isin(good)]
pairs["set"] = stg[["catalog_id", "set_id"]].rename(columns={"set_id": "key"}).drop_duplicates()
# DJ of the set (key = dj artist) -> genre profile of everything that DJ plays
sd = stg.merge(sa[["set_id", "artist_id"]], on="set_id")
pairs["set_dj"] = sd[["catalog_id", "artist_id"]].rename(columns={"artist_id": "key"}).drop_duplicates()
# set channel (Boiler Room, Cercle...)
sc = stg.join(sets["channel_canonical"], on="set_id").dropna(subset=["channel_canonical"])
pairs["set_channel"] = sc[["catalog_id", "channel_canonical"]].rename(columns={"channel_canonical": "key"}).drop_duplicates()
# followed playlists
pairs["playlist"] = rt.rename(columns={"watched_entity_id": "key"})[["catalog_id", "key"]].drop_duplicates()

# group counts over LABELED members
counts = {}
for name, p in pairs.items():
    p = p[p["catalog_id"].isin(cat.index)]
    pairs[name] = p
    pl = p.join(label, on="catalog_id").dropna(subset=["y"])
    m = pl.groupby(["key", "y"]).size().unstack(fill_value=0)
    m = m.reindex(columns=range(NG), fill_value=0)
    counts[name] = m
    print(f"{name:12s} pairs {len(p):9d} keys {p['key'].nunique():8d} labeled keys {len(m):8d}")

# set neighbours: tracks within +-3 positions in the same set, weighted 1/dist
stg = stg.sort_values(["set_id", "position"])
arr_s = stg["set_id"].to_numpy(); arr_c = stg["catalog_id"].to_numpy()
ylab = label.reindex(arr_c).to_numpy()
nbr_rows = []
for off in (1, 2, 3):
    for sign in (1, -1):
        j = np.arange(len(arr_c)) + sign * off
        ok = (j >= 0) & (j < len(arr_c))
        i = np.nonzero(ok)[0]; j = j[ok]
        same = arr_s[i] == arr_s[j]
        i, j = i[same], j[same]
        yj = ylab[j]; keep = ~np.isnan(yj) & (arr_c[i] != arr_c[j])
        nbr_rows.append(pd.DataFrame({"catalog_id": arr_c[i][keep], "y": yj[keep].astype(int), "w": 1.0 / off}))
nbr = pd.concat(nbr_rows).groupby(["catalog_id", "y"])["w"].sum().unstack(fill_value=0).reindex(columns=range(NG), fill_value=0)
print("set_neighbour tracks with labeled neighbours", len(nbr))

pickle.dump({"genres": genres, "label": label, "cat": cat, "pairs": pairs, "counts": counts,
             "nbr": nbr, "emb": emb}, open("signals.pkl", "wb"))
print("saved")
