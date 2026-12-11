"""Re-read the CURRENT Beatport genre / sub-genre of every catalog row that has a
beatport_id, 100 ids per API call, into an NDJSON file. NO database write.

Run inside the api container:
  python - --dry-run                        (2 batches, printed, nothing saved)
  python - --out /tmp/x.ndjson --max-calls 1500   (resumable via <out>.ckpt)

Every API call increments the shared daily counter beatport:api_calls:<UTC day>
(same as the drain) and the run stops before eating into the drain's share:
it refuses to go above BEATPORT_DAILY_REQUEST_CAP - BEATPORT_TRENDS_RESERVE.
"""
import argparse
import asyncio
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import asyncpg
import httpx
import redis
from beatport.auth import get_auth

B = "https://api.beatport.com/v4"
BATCH = 100

p = argparse.ArgumentParser()
p.add_argument("--dry-run", action="store_true")
p.add_argument("--out")
p.add_argument("--max-calls", type=int, default=1500)
p.add_argument("--sleep", type=float, default=1.5)
p.add_argument("--stdout", action="store_true", help="records to stdout (host-side file), logs to stderr")
p.add_argument("--after", type=int, default=0, help="resume after this catalog id")
a = p.parse_args()
if not a.dry_run and not a.out and not a.stdout:
    sys.exit("--out or --stdout required unless --dry-run")

cap = int(os.environ.get("BEATPORT_DAILY_REQUEST_CAP", "15000"))
reserve = int(os.environ.get("BEATPORT_TRENDS_RESERVE", "1500"))
ceiling = cap - reserve
r = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://redis:6379/0"), socket_timeout=2)


def count_call():
    key = "beatport:api_calls:" + datetime.now(timezone.utc).strftime("%Y%m%d")
    n = int(r.incr(key))
    if n == 1:
        r.expire(key, 2 * 24 * 3600)
    return n


def shared_count():
    key = "beatport:api_calls:" + datetime.now(timezone.utc).strftime("%Y%m%d")
    return int(r.get(key) or 0)


def ref(o):
    return [o.get("id"), o.get("name")] if isinstance(o, dict) else None


async def main():
    ckpt = (a.out + ".ckpt") if a.out else None
    after = int(open(ckpt).read().strip()) if ckpt and os.path.exists(ckpt) else a.after
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg", "postgresql")
    conn = await asyncpg.connect(dsn)
    token = get_auth().get_access_token()
    out = open(a.out, "a", encoding="utf-8") if a.out else (sys.stdout if a.stdout else None)
    calls, rows_done, stats = 0, 0, Counter()
    max_calls = 2 if a.dry_run else a.max_calls
    async with httpx.AsyncClient(timeout=60) as http:
        while calls < max_calls:
            if shared_count() + 1 > ceiling:
                print(f"STOP shared counter {shared_count()} >= ceiling {ceiling}", file=sys.stderr)
                break
            rows = await conn.fetch(
                """SELECT id, beatport_id, genres FROM catalog
                   WHERE id > $1 AND hidden_reason IS NULL
                     AND beatport_id ~ '^[0-9]+$'
                   ORDER BY id LIMIT $2""", after, BATCH)
            if not rows:
                print("END of worklist", file=sys.stderr)
                break
            ids = ",".join(x["beatport_id"] for x in rows)
            count_call()
            resp = await http.get(f"{B}/catalog/tracks/", params={"id": ids, "per_page": BATCH},
                                  headers={"Authorization": "Bearer " + token})
            calls += 1
            if resp.status_code == 401:
                token = get_auth().get_access_token()
                continue
            if resp.status_code != 200:
                print(f"STOP HTTP {resp.status_code} after id={after}", file=sys.stderr)
                break
            by_id = {str(t["id"]): t for t in resp.json().get("results", [])}
            fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for x in rows:
                t = by_id.get(x["beatport_id"])
                stored = list(x["genres"] or [])
                g = ref(t.get("genre")) if t else None
                sg = ref(t.get("sub_genre")) if t else None
                rec = {"catalog_id": x["id"], "beatport_id": x["beatport_id"], "found": t is not None,
                       "genre": g, "sub_genre": sg, "stored": stored, "fetched_at": fetched_at}
                stats["rows"] += 1
                if not t:
                    stats["not_found"] += 1
                else:
                    stats["with_sub"] += bool(sg)
                    if not stored:
                        stats["stored_empty"] += 1
                    elif g and g[1] in stored:
                        stats["stored_matches"] += 1
                    else:
                        stats["stored_differs"] += 1
                if out:
                    out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                elif rows_done < 12:
                    print(json.dumps(rec, ensure_ascii=False))
                rows_done += 1
            after = rows[-1]["id"]
            if out:
                out.flush()
            if ckpt:
                with open(ckpt, "w") as f:
                    f.write(str(after))
            time.sleep(a.sleep)
    await conn.close()
    print(f"calls={calls} last_id={after} shared_counter={shared_count()}/{cap} ceiling={ceiling} stats={dict(stats)}",
          file=sys.stderr)


asyncio.run(main())
