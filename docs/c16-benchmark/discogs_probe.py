"""Discogs genre/style probe (read-only DB, runs inside the api container, stdin script).

For each catalog id: search Discogs releases by artist + track title, keep the top
results' genres/styles. Prints one NDJSON line per id. The token never leaves env.
"""
import asyncio, json, os, re, sys, time
import httpx
from sqlalchemy import text
from database import SessionLocal as async_session

IDS = [int(x) for x in os.environ["PROBE_IDS"].split(",") if x]
TOKEN = os.environ.get("DISCOGS_TOKEN")
UA = "DiggyGenreBenchmark/1.0 +https://diggy-music.fr"
DELAY = 1.1

def clean_title(t):
    t = re.sub(r"\s*[\(\[][^)\]]*(mix|edit|version|remaster|remastered|radio|extended|original)[^)\]]*[\)\]]", "", t, flags=re.I)
    return t.strip()

async def main():
    if not TOKEN:
        print(json.dumps({"error": "no token"})); return
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT c.id, c.title, c.artist, c.isrc, "
            "(SELECT a.name FROM catalog_artists ca JOIN artists a ON a.id=ca.artist_id "
            " WHERE ca.catalog_id=c.id ORDER BY ca.position LIMIT 1) AS main_artist "
            "FROM catalog c WHERE c.id = ANY(:ids)"), {"ids": IDS})).all()
    h = {"User-Agent": UA, "Authorization": f"Discogs token={TOKEN}"}
    async with httpx.AsyncClient(timeout=20, headers=h) as cl:
        for cid, title, artist, isrc, main_artist in rows:
            art = main_artist or (artist or "")
            q = {"type": "release", "artist": art, "track": clean_title(title or ""), "per_page": 5}
            out = {"catalog_id": cid, "artist": art, "title": title}
            for attempt in range(2):
                await asyncio.sleep(DELAY)
                try:
                    r = await cl.get("https://api.discogs.com/database/search", params=q)
                except Exception as e:
                    out["error"] = type(e).__name__; break
                if r.status_code == 429 and attempt == 0:
                    await asyncio.sleep(60); continue
                if r.status_code != 200:
                    out["error"] = r.status_code; break
                res = r.json().get("results", [])
                out["n"] = len(res)
                out["hits"] = [{"title": x.get("title"), "year": x.get("year"), "genre": x.get("genre"),
                                "style": x.get("style"), "label": (x.get("label") or [None])[0]} for x in res]
                break
            print(json.dumps(out, ensure_ascii=False), flush=True)

asyncio.run(main())
