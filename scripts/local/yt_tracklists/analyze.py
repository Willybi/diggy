"""C14.c GATE — analyse the YouTube corpus collected by ``fetch_corpus.py``.

LOCAL, stdlib only, no network, no prod connection:

    python scripts/local/yt_tracklists/analyze.py corpus.ndjson [--samples 5]

Measures, per sample (A = TrackID sets with a YouTube link, B = YouTube-only):

1. Coverage: share of videos where a tracklist exists, by origin (description vs
   comment, uploader vs community).
2. Clean parse: share of tracklist lines parsed into a usable "artist - title"
   (an "ID"/"???" line is counted apart — it is a legitimate line, not a parse
   failure, but it will never be linked).
3. Delay: comment tracklist publishedAt − video publishedAt.
4. Concordance (sample A only): community lines vs the TrackID tracklist —
   precision (parsed lines found in TrackID) and recall (TrackID tracks found).

The parser here is a GATE prototype; the production parser (C14.c, if GO) will
be a pure module in ``server/workers``. Decides nothing: prints the numbers.
"""

import argparse
import json
import re
import statistics
import sys
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher

MIN_TIMED_LINES = 5

# Timecode at the start of a line, optionally after a numbering / bullet /
# bracket: "12. [01:02:03] Artist - Title", "1:02:03 - Artist - Title", "(4:05)".
_TC = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})"
_LEAD_TC_RE = re.compile(
    r"^\s*(?:\d{1,3}\s*[.)\-]\s*)?[\[(]?" + _TC + r"[\])]?\s*[-–—|:.)\]]*\s*(.*)$"
)
_TRAIL_TC_RE = re.compile(r"^(.*?)\s*[-–—|(\[]*\s*" + _TC + r"[\])]?\s*$")
_NUMBERED_RE = re.compile(r"^\s*(\d{1,3})\s*[.)]\s+(.+)$")
_SPLIT_RE = re.compile(r"\s+[-–—]\s+|\s+[-–—](?=\S)|(?<=\S)[-–—]\s+")
_ID_RE = re.compile(r"^\s*(?:id|\?+|unknown|unreleased|tba|n/?a)\s*$", re.I)
_URL_RE = re.compile(r"https?://\S+")
_ANY_PAREN_RE = re.compile(r"[\[(][^\])]*[\])]")
_FEAT_RE = re.compile(r"\b(?:feat|ft|featuring)\b\.?.*$", re.I)


def tc_ms(h, m, s):
    return ((int(h or 0) * 60 + int(m)) * 60 + int(s)) * 1000


def fold(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = text.replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def parse_line_body(body):
    """'Artist - Title' → dict(kind=clean|id|unsplit, artist, title)."""
    body = _URL_RE.sub("", body).strip(" -–—|•*")
    if not body:
        return None
    parts = _SPLIT_RE.split(body, maxsplit=1)
    if len(parts) == 2:
        artist, title = parts[0].strip(), parts[1].strip()
        if _ID_RE.match(artist) or _ID_RE.match(title) or not artist or not title:
            return {"kind": "id", "artist": artist, "title": title, "raw": body}
        return {"kind": "clean", "artist": artist, "title": title, "raw": body}
    if _ID_RE.match(body) or fold(body) in {"id id", "id"}:
        return {"kind": "id", "artist": None, "title": None, "raw": body}
    return {"kind": "unsplit", "artist": None, "title": None, "raw": body}


def extract_tracklist(text):
    """Return (lines, mode) for the best tracklist found in ``text``.

    mode = 'timed' (>= MIN_TIMED_LINES timecoded lines, mostly increasing),
    'numbered' (>= MIN_TIMED_LINES numbered lines without timecodes), or None.
    """
    timed, numbered = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _LEAD_TC_RE.match(line)
        if m and m.group(4).strip():
            parsed = parse_line_body(m.group(4))
            if parsed:
                parsed["tc_ms"] = tc_ms(m.group(1), m.group(2), m.group(3))
                timed.append(parsed)
            continue
        m = _TRAIL_TC_RE.match(line)
        if m and m.group(1).strip() and len(m.group(1)) > 3:
            parsed = parse_line_body(m.group(1))
            if parsed:
                parsed["tc_ms"] = tc_ms(m.group(2), m.group(3), m.group(4))
                timed.append(parsed)
            continue
        m = _NUMBERED_RE.match(line)
        if m:
            parsed = parse_line_body(m.group(2))
            if parsed:
                parsed["tc_ms"] = None
                numbered.append(parsed)
    if len(timed) >= MIN_TIMED_LINES:
        tcs = [x["tc_ms"] for x in timed]
        increasing = sum(b >= a for a, b in zip(tcs, tcs[1:]))
        if increasing >= 0.8 * (len(tcs) - 1):
            return timed, "timed"
    if len(numbered) >= MIN_TIMED_LINES:
        return numbered, "numbered"
    return [], None


def parse_dt(raw):
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def find_tracklist(rec):
    """Best tracklist for a video: description first, then comments.

    Returns dict(origin, mode, lines, delay_days) or None.
    """
    video = rec.get("video") or {}
    lines, mode = extract_tracklist(video.get("description"))
    if lines:
        return {"origin": "description", "mode": mode, "lines": lines, "delay_days": 0.0}
    best = None
    for c in rec.get("comments") or []:
        lines, mode = extract_tracklist(c.get("text"))
        if not lines:
            continue
        if best is None or len(lines) > len(best["lines"]):
            uploader = c.get("author_channel_id") and c.get("author_channel_id") == video.get(
                "channel_id"
            )
            pub, cpub = parse_dt(video.get("published_at")), parse_dt(c.get("published_at"))
            delay = (cpub - pub).total_seconds() / 86400 if pub and cpub else None
            best = {
                "origin": "comment_uploader" if uploader else "comment_community",
                "mode": mode,
                "lines": lines,
                "delay_days": delay,
            }
    return best


def key_of(artist, title):
    # Every bracketed chunk goes (remix info AND labels like "[POPCORN]").
    title = _FEAT_RE.sub("", _ANY_PAREN_RE.sub("", title or ""))
    artist = _FEAT_RE.sub("", _ANY_PAREN_RE.sub("", artist or ""))
    return fold(artist), fold(title)


def similar(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = set(a.split()), set(b.split())
    if ta and tb and (ta <= tb or tb <= ta):
        return 0.95
    return SequenceMatcher(None, a, b).ratio()


def line_matches(line, track, threshold=0.8):
    """Order-agnostic: community lists are often written "Title - Artist"."""
    la, lt = key_of(line["artist"], line["title"])
    ta, tt = key_of(track.get("artist"), track.get("title"))
    forward = similar(lt, tt) >= threshold and similar(la, ta) >= 0.6
    reverse = similar(la, tt) >= threshold and similar(lt, ta) >= 0.6
    return forward or reverse


def concordance(lines, tracks):
    clean = [x for x in lines if x["kind"] == "clean"]
    ref = [t for t in tracks or [] if not t.get("is_id") and t.get("title")]
    if not clean or not ref:
        return None
    hit_lines = sum(any(line_matches(x, t) for t in ref) for x in clean)
    hit_tracks = sum(any(line_matches(x, t) for x in clean) for t in ref)
    return {
        "precision": hit_lines / len(clean),
        "recall": hit_tracks / len(ref),
        "clean": len(clean),
        "ref": len(ref),
        "extra": len(clean) - hit_lines,
    }


def pct(n, d):
    return f"{100 * n / d:5.1f} %" if d else "   —  "


def quantiles(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return "—"
    q = lambda p: values[min(len(values) - 1, int(p * len(values)))]  # noqa: E731
    return f"médiane {statistics.median(values):.1f} j · p75 {q(0.75):.1f} j · p90 {q(0.9):.1f} j (n={len(values)})"


def report(records, n_samples):
    for group, label in (("A", "A — sets TrackID avec lien YouTube"), ("B", "B — sets YouTube sans TrackID")):
        recs = [r for r in records if r["group"] == group]
        if not recs:
            continue
        avail = [r for r in recs if r.get("video")]
        print(f"\n=== {label} : {len(recs)} sets, {len(avail)} vidéos disponibles")
        errs = {}
        for r in recs:
            if r.get("comments_error"):
                errs[r["comments_error"]] = errs.get(r["comments_error"], 0) + 1
        if errs:
            print("  commentaires indisponibles :", ", ".join(f"{k}={v}" for k, v in sorted(errs.items())))
        found = [(r, find_tracklist(r)) for r in avail]
        found = [(r, tl) for r, tl in found if tl]
        print(f"  tracklist trouvée : {len(found)}/{len(avail)} = {pct(len(found), len(avail))}")
        for origin in ("description", "comment_uploader", "comment_community"):
            n = sum(tl["origin"] == origin for _, tl in found)
            print(f"    · {origin:<18} {n:4d}  {pct(n, len(avail))}")
        for mode in ("timed", "numbered"):
            n = sum(tl["mode"] == mode for _, tl in found)
            print(f"    · mode {mode:<13} {n:4d}")
        lines = [x for _, tl in found for x in tl["lines"]]
        kinds = {k: sum(x["kind"] == k for x in lines) for k in ("clean", "id", "unsplit")}
        print(f"  lignes : {len(lines)} — propres {pct(kinds['clean'], len(lines))}, "
              f"ID/??? {pct(kinds['id'], len(lines))}, non découpées {pct(kinds['unsplit'], len(lines))}")
        if found:
            print(f"  lignes/tracklist : médiane {statistics.median(len(tl['lines']) for _, tl in found):.0f}")
        delays = [tl["delay_days"] for _, tl in found if tl["origin"].startswith("comment")]
        print(f"  délai commentaire après upload : {quantiles(delays)}")
        if group == "A":
            conc = [concordance(tl["lines"], r.get("trackid_tracks")) for r, tl in found]
            conc = [c for c in conc if c]
            if conc:
                tot_clean = sum(c["clean"] for c in conc)
                tot_hit = sum(c["clean"] - c["extra"] for c in conc)
                print(f"  concordance ({len(conc)} sets comparables) :")
                print(f"    précision (lignes propres retrouvées dans TrackID) : "
                      f"micro {pct(tot_hit, tot_clean)} · médiane/set {100 * statistics.median(c['precision'] for c in conc):.1f} %")
                print(f"    rappel (tracks TrackID retrouvées)                : "
                      f"médiane/set {100 * statistics.median(c['recall'] for c in conc):.1f} %")
                print(f"    lignes propres absentes de TrackID (gain ou erreur) : {tot_clean - tot_hit}")
        if n_samples:
            print(f"  --- {n_samples} exemples")
            for r, tl in found[:n_samples]:
                print(f"  [{r['set_id']}] {r['set_title'][:70]} — {tl['origin']}/{tl['mode']}, {len(tl['lines'])} lignes")
                for x in tl["lines"][:4]:
                    print(f"      {x['kind']:<8} {x['raw'][:80]}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("corpus", help="NDJSON produced by fetch_corpus.py")
    ap.add_argument("--samples", type=int, default=0, help="print N examples per group")
    args = ap.parse_args(argv)
    with open(args.corpus, encoding="utf-8") as fh:
        records = [json.loads(line) for line in fh if line.strip()]
    if not records:
        print("corpus vide", file=sys.stderr)
        return 1
    report(records, args.samples)
    return 0


if __name__ == "__main__":
    sys.exit(main())
