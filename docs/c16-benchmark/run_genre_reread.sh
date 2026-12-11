#!/bin/sh
# Daily Beatport genre re-read (genre curation benchmark, 2026-12). NO DB write.
# Output persists on the HOST (survives container recreation); resumes after
# the last catalog_id written. Remove the cron line once run.log says "END".
D=/root/genre_reread
OUT=$D/reread.ndjson
AFTER=$(python3 -c '
import json,sys
last=0
try:
    for l in open(sys.argv[1],encoding="utf-8"):
        try: last=json.loads(l)["catalog_id"]
        except Exception: pass
except FileNotFoundError: pass
print(last)' "$OUT")
echo "=== $(date -u +%FT%TZ) start after=$AFTER" >> $D/run.log
cd /root/diggy && docker compose exec -T api python - --stdout --after "$AFTER" --max-calls 1500 --sleep 3 \
  < $D/bp_genre_reread.py >> $OUT 2>> $D/run.log
echo "=== $(date -u +%FT%TZ) exit=$?" >> $D/run.log
