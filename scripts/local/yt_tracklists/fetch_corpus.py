"""C14.c GATE — collect a YouTube description + comments corpus (READ-ONLY).

Runs INSIDE the prod ``api`` container (the YouTube key is IPv4-restricted to
the VPS), fed on stdin, and prints NDJSON on stdout:

    ssh diggy-vps "cd /root/diggy && docker compose exec -T api python -" \\
        < scripts/local/yt_tracklists/fetch_corpus.py > corpus.ndjson

Writes NOTHING to the database (SELECT only) nor to MinIO. Two samples:

* ``A`` (concordance): TrackID sets whose ``source_url`` is a YouTube video and
  that carry >= MIN_TRACKS identified tracks — their TrackID tracklist is
  exported next to the YouTube text so a community tracklist can be compared
  against it.
* ``B`` (coverage): YouTube sets (``source='youtube'``) with NO twin (root,
  non-virtual) — the sets C14.c is meant to fill.

Quota: videos.list = 1 unit / 50 ids, commentThreads.list = 1 unit / video
(one page, 100 most relevant top-level comments). ~210 units for 200 videos.

Env knobs: ``GATE_SAMPLE_A`` (100), ``GATE_SAMPLE_B`` (100),
``GATE_MIN_TRACKS`` (10), ``GATE_SEED`` (0.42 — reproducible sample).
"""

import asyncio
import json
import os
import re
import sys

import asyncpg
import httpx

API = "https://www.googleapis.com/youtube/v3"
KEY = os.environ.get("YOUTUBE_API_KEY", "")
SAMPLE_A = int(os.environ.get("GATE_SAMPLE_A", "100"))
SAMPLE_B = int(os.environ.get("GATE_SAMPLE_B", "100"))
MIN_TRACKS = int(os.environ.get("GATE_MIN_TRACKS", "10"))
SEED = float(os.environ.get("GATE_SEED", "0.42"))

_VID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|live/|embed/|shorts/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def video_id(url):
    m = _VID_RE.search(url or "")
    return m.group(1) if m else None


SQL_A = """
SELECT s.id, s.title, s.source_url, s.played_date, s.channel,
       s.time_hit_rate, s.duration_ms
FROM sets s
WHERE s.source = 'trackid'
  AND s.unreliable IS NOT TRUE
  AND s.source_url ~* 'youtu(\\.be/|be\\.com/)'
  AND (SELECT count(*) FROM set_tracks st
       WHERE st.set_id = s.id AND st.is_id IS NOT TRUE) >= $1
ORDER BY random()
LIMIT $2
"""

SQL_B = """
SELECT s.id, s.title, s.source_url, s.played_date, s.channel,
       NULL::float AS time_hit_rate, s.duration_ms
FROM sets s
WHERE s.source = 'youtube'
  AND s.parent_set_id IS NULL
  AND s.is_virtual IS NOT TRUE
ORDER BY random()
LIMIT $1
"""

SQL_TRACKS = """
SELECT st.set_id, st.position, st.timecode_ms, st.is_id,
       coalesce(nullif(st.raw_artist, ''), c.artist) AS artist,
       coalesce(nullif(st.raw_title, ''), c.title) AS title
FROM set_tracks st
LEFT JOIN catalog c ON c.id = st.catalog_id
WHERE st.set_id = ANY($1::int[])
ORDER BY st.set_id, st.position
"""


async def load_sample():
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction(readonly=True):
            await conn.execute(f"SELECT setseed({SEED})")
            rows_a = await conn.fetch(SQL_A, MIN_TRACKS, SAMPLE_A)
            rows_b = await conn.fetch(SQL_B, SAMPLE_B)
            tracks = await conn.fetch(SQL_TRACKS, [r["id"] for r in rows_a])
    finally:
        await conn.close()
    by_set = {}
    for t in tracks:
        by_set.setdefault(t["set_id"], []).append(
            {
                "position": t["position"],
                "timecode_ms": t["timecode_ms"],
                "is_id": bool(t["is_id"]),
                "artist": t["artist"],
                "title": t["title"],
            }
        )
    sample = []
    for group, rows in (("A", rows_a), ("B", rows_b)):
        for r in rows:
            vid = video_id(r["source_url"])
            if not vid:
                continue
            sample.append(
                {
                    "group": group,
                    "set_id": r["id"],
                    "video_id": vid,
                    "set_title": r["title"],
                    "channel": r["channel"],
                    "played_date": r["played_date"].isoformat() if r["played_date"] else None,
                    "time_hit_rate": r["time_hit_rate"],
                    "duration_ms": r["duration_ms"],
                    "trackid_tracks": by_set.get(r["id"]) if group == "A" else None,
                }
            )
    return sample


async def fetch_videos(client, ids):
    out = {}
    for i in range(0, len(ids), 50):
        batch = ids[i : i + 50]
        resp = await client.get(
            f"{API}/videos",
            params={"part": "snippet,statistics", "id": ",".join(batch), "key": KEY},
        )
        resp.raise_for_status()
        for item in resp.json().get("items", []):
            sn = item.get("snippet") or {}
            st = item.get("statistics") or {}
            out[item["id"]] = {
                "published_at": sn.get("publishedAt"),
                "channel_id": sn.get("channelId"),
                "channel_title": sn.get("channelTitle"),
                "title": sn.get("title"),
                "description": sn.get("description") or "",
                "comment_count": int(st["commentCount"]) if "commentCount" in st else None,
                "view_count": int(st["viewCount"]) if "viewCount" in st else None,
            }
    return out


async def fetch_comments(client, vid):
    resp = await client.get(
        f"{API}/commentThreads",
        params={
            "part": "snippet",
            "videoId": vid,
            "maxResults": 100,
            "order": "relevance",
            "textFormat": "plainText",
            "key": KEY,
        },
    )
    if resp.status_code != 200:
        # Per-video refusals (comments disabled, live/premiere, members-only…)
        # are a measured outcome, not a crash. Never log the URL (it holds the key).
        reason = ""
        try:
            reason = resp.json()["error"]["errors"][0]["reason"]
        except Exception:
            pass
        if resp.status_code in (401, 429) or reason in ("quotaExceeded", "keyInvalid"):
            raise RuntimeError(f"commentThreads stop: HTTP {resp.status_code} {reason}")
        return None, f"{resp.status_code}:{reason or 'unknown'}"
    comments = []
    for item in resp.json().get("items", []):
        top = ((item.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}
        comments.append(
            {
                "text": top.get("textOriginal") or top.get("textDisplay") or "",
                "published_at": top.get("publishedAt"),
                "like_count": top.get("likeCount"),
                "author_channel_id": (top.get("authorChannelId") or {}).get("value"),
            }
        )
    return comments, None


async def main():
    if not KEY:
        log("YOUTUBE_API_KEY absent — abort")
        sys.exit(2)
    sample = await load_sample()
    log(f"sample: {sum(s['group'] == 'A' for s in sample)} A + "
        f"{sum(s['group'] == 'B' for s in sample)} B")
    units = 0
    async with httpx.AsyncClient(timeout=20) as client:
        ids = sorted({s["video_id"] for s in sample})
        videos = await fetch_videos(client, ids)
        units += (len(ids) + 49) // 50
        for n, s in enumerate(sample, 1):
            v = videos.get(s["video_id"])
            s["video"] = v
            if v is None:
                s["comments"], s["comments_error"] = None, "video_unavailable"
            else:
                s["comments"], s["comments_error"] = await fetch_comments(client, s["video_id"])
                units += 1
            print(json.dumps(s, ensure_ascii=False), flush=True)
            if n % 25 == 0:
                log(f"{n}/{len(sample)} ({units} units)")
            await asyncio.sleep(0.1)
    log(f"done — {len(sample)} videos, ~{units} quota units")


asyncio.run(main())
