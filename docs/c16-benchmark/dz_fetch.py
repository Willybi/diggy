"""Resumable Deezer album-genre fetch for a list of catalog ids (public API, ~4 req/s)."""
import csv, json, os, sys, time, urllib.request
src, dst = sys.argv[1], sys.argv[2]
done = set()
albums = {}
if os.path.exists(dst):
    for l in open(dst, encoding="utf-8"):
        r = json.loads(l); done.add(r["catalog_id"])
        if r.get("album_id") and "genres" in r: albums[r["album_id"]] = r
out = open(dst, "a", encoding="utf-8")
def get(u):
    for k in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "DiggyGenreBenchmark/1.0"}), timeout=15) as r:
                d = json.load(r)
            if isinstance(d, dict) and isinstance(d.get("error"), dict):
                if d["error"].get("code") == 4: time.sleep(5 * (k + 1)); continue
                return {"_err": d["error"].get("code")}
            return d
        except Exception:
            time.sleep(2 * (k + 1))
    return None
rows = [r for r in csv.DictReader(open(src, encoding="utf-8")) if int(r["id"]) not in done]
t0 = time.time()
for n, r in enumerate(rows, 1):
    res = {"catalog_id": int(r["id"])}
    did = r["deezer_id"]
    if did and did.isdigit():
        t = get(f"https://api.deezer.com/track/{did}"); time.sleep(0.22)
        if t is None: res["error"] = "track_fetch"
        elif "_err" in t: res["error"] = f"track_{t['_err']}"
        elif t.get("album"):
            aid = t["album"]["id"]; res["album_id"] = aid
            if aid in albums:
                for k in ("genres", "genre_id", "label", "record_type"): res[k] = albums[aid].get(k)
            else:
                a = get(f"https://api.deezer.com/album/{aid}"); time.sleep(0.22)
                if a and "_err" not in a:
                    res["genres"] = [g["name"] for g in (a.get("genres") or {}).get("data", [])]
                    res["genre_id"] = a.get("genre_id"); res["label"] = a.get("label"); res["record_type"] = a.get("record_type")
                    albums[aid] = res
                else: res["error"] = "album_fetch"
    out.write(json.dumps(res, ensure_ascii=False) + "\n"); out.flush()
    if n % 250 == 0: print(f"{n}/{len(rows)} {time.time()-t0:.0f}s", flush=True)
print("END", len(rows))
