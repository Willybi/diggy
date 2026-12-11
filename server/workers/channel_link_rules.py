"""Decision rules for automatic artist → YouTube channel linking (C14.d, L4).

PURE: no I/O, no DB, no network. The sources are collected elsewhere
(:mod:`workers.artist_channel_resolve` for Wikidata / MusicBrainz / Discogs,
:mod:`workers.youtube` for channel titles and subscriber counts, the sets table
for the channels hosting an artist's sets); this module only decides.

Benchmark the thresholds rest on (815 existing links as ground truth):

  * Wikidata (P2722 Deezer id → P2397): 682/684 right.
  * MusicBrainz (Deezer URL → url-rels): 137/158 conform; the 21 others are
    mostly "- Topic", VEVO or secondary channels, only 4 true errors.
  * Discogs (artist urls): 303/372 right, ~10 true errors (personal / old
    low-subscriber channels) — never enough to link on its own.
  * Sets (a channel hosting the artist's sets whose name folds equal to the
    artist's): ~99 % precision; known false positives = a title with non-Latin
    characters the fold erases ("Omar ؏"), short / generic names.

Project invariant #4 drives every rule: when in doubt, propose for review (or do
nothing) rather than link wrongly.
"""

import os
import unicodedata

from workers.artist_channel_resolve import fold_match, is_topic_channel
from workers.artist_names import fold_base, punct_fold_key

# An organizer channel is only proposed when it hosts sets of at least this many
# distinct artists (env-tunable).
ORG_MIN_ARTISTS = int(os.environ.get("ORG_MIN_ARTISTS", "10"))

# A Discogs-only pick (no official source, no set channel) links automatically
# (operator decision 2026-12-11). "0"/"false" sends it back to admin review.
DISCOGS_ONLY_AUTO = os.environ.get("DISCOGS_ONLY_AUTO", "1").strip().lower() not in (
    "0",
    "false",
    "no",
)

# A folded artist name shorter than this (spaces not counted) makes a sets-exact
# match unreliable: "Mau P" → "maup", 4 characters → review.
SHORT_NAME_MIN_LEN = 5

AUTO = "auto"
REVIEW = "review"
NONE = "none"
LINK = "link"
REPLACE = "replace"


# ── Channel picking ───────────────────────────────────────────────────────────


def is_vevo(title: str | None) -> bool:
    """True when the channel title contains "vevo" (any case).

    VEVO channels carry an artist's label clips, not the artist's own channel —
    one of the main reasons MusicBrainz picks diverged from ground truth.
    """
    return bool(title) and "vevo" in title.lower()


def pick_main_channel(ids, info: dict) -> str | None:
    """Among ``ids``, the main channel: not Topic, not VEVO, known in ``info``,
    most subscribers (tie → input order). ``None`` if none qualifies.

    MusicBrainz lists Topic / VEVO / secondary channels next to the main one
    (21 of 158 MB picks); the most-followed remaining channel is the main one.
    An id missing from ``info`` (deleted channel, or info not fetched) is skipped.
    """
    best: str | None = None
    best_subs = -1
    for cid in ids or []:
        meta = (info or {}).get(cid)
        if not meta:
            continue
        title = meta.get("title")
        if is_topic_channel(title) or is_vevo(title):
            continue
        subs = int(meta.get("subscribers") or 0)
        if subs > best_subs:
            best, best_subs = cid, subs
    return best


# ── Sets evidence ─────────────────────────────────────────────────────────────


def _erased_by_fold(title: str) -> bool:
    """True when the fold erases a visible non-ASCII sign of ``title``.

    A letter (category L*) or "other symbol" (So) outside ASCII that folds to
    nothing ("؏" is an Arabic sign of category So, "東" a letter) means the folded
    comparison ignored part of the name: "Omar ؏" folds to "omar" yet is not the
    artist Omar's channel (a known sets false positive). Accented / transliterated
    letters ("é", "ø", "ß") fold to something and do not trigger. Emoji (So) do
    trigger — deliberately conservative: the case only goes to review.
    """
    for ch in title or "":
        if ord(ch) < 128:
            continue
        cat = unicodedata.category(ch)
        if (cat.startswith("L") or cat == "So") and not fold_base(ch):
            return True
    return False


def _most_videos(groups: list[dict]) -> str | None:
    best = None
    best_n = -1
    for g in groups:
        n = int(g.get("n_videos") or 0)
        if n > best_n:
            best, best_n = g.get("external_id"), n
    return best


def classify_set_evidence(artist_name: str, groups) -> dict:
    """Classify the channels hosting an artist's sets.

    ``groups`` = ``[{"external_id", "channel_name", "n_videos"}]``. Returns
    ``{"exact": id | None, "included": id | None, "guard": str | None}``:

      * ``exact``: a non-Topic channel whose punctuation fold equals the
        artist's (~99 % precision); several → the one with the most videos.
      * ``included``: otherwise, a :func:`fold_match` inclusion (never auto).
      * ``guard``: why ``exact`` cannot be trusted alone — ``"non_latin_title"``
        when the chosen channel's title has characters the fold erased,
        ``"short_name"`` when the folded artist name is under 5 characters
        (spaces not counted). The
        two known false-positive families of the benchmark.
    """
    empty = {"exact": None, "included": None, "guard": None}
    artist_key = punct_fold_key(artist_name)
    if not artist_key:
        return empty

    candidates = [
        g
        for g in groups or []
        if g.get("external_id") and not is_topic_channel(g.get("channel_name"))
    ]
    exact = [
        g for g in candidates if punct_fold_key(g.get("channel_name") or "") == artist_key
    ]
    exact_id = _most_videos(exact) if exact else None
    included_id = None
    if exact_id is None:
        included = [
            g for g in candidates if fold_match(artist_name, g.get("channel_name") or "")
        ]
        included_id = _most_videos(included) if included else None

    chosen_id = exact_id or included_id
    guard = None
    if chosen_id:
        chosen = next(g for g in candidates if g.get("external_id") == chosen_id)
        if _erased_by_fold(chosen.get("channel_name") or ""):
            guard = "non_latin_title"
        elif len(artist_key.replace(" ", "")) < SHORT_NAME_MIN_LEN:
            guard = "short_name"
    return {"exact": exact_id, "included": included_id, "guard": guard}


# ── Artist decision ───────────────────────────────────────────────────────────


def _result(decision: str, channel_id, reason: str, kind: str = LINK) -> dict:
    return {
        "decision": decision,
        "channel_id": channel_id,
        "proposal_kind": kind,
        "reason": reason,
    }


def decide_artist(
    name: str,
    *,
    wikidata=None,
    musicbrainz=None,
    discogs=None,
    sets: dict | None = None,
    info: dict | None = None,
    existing: dict | None = None,
) -> dict:
    """Decide whether (and how) to link ``name`` to a YouTube channel.

    ``wikidata`` / ``musicbrainz`` / ``discogs`` = candidate channel ids of each
    source (raw, Topic/VEVO included); ``sets`` = :func:`classify_set_evidence`
    output; ``info`` = :func:`workers.youtube.fetch_channels_info` output;
    ``existing`` = ``None`` or ``{"external_id", "title"}`` of the channel already
    linked. Returns ``{"decision": "auto"|"review"|"none", "channel_id",
    "proposal_kind": "link"|"replace", "reason"}``.
    """
    info = info or {}
    sets = sets or {}
    wd_raw = list(wikidata or [])
    mb_raw = list(musicbrainz or [])
    dg_raw = list(discogs or [])

    # (a) One pick per source.
    wd = pick_main_channel(wd_raw, info)
    mb = pick_main_channel(mb_raw, info)
    dg = pick_main_channel(dg_raw, info)
    se = sets.get("exact")
    si = sets.get("included")
    guard = sets.get("guard")
    official = wd or mb

    # (b) Already linked: only ever PROPOSE a replacement, never auto-replace.
    if existing:
        ex_id = existing.get("external_id")
        ex_title = existing.get("title")
        if official and official != ex_id:
            # A Topic/VEVO link is the typical wrong pick (MB benchmark).
            if is_topic_channel(ex_title) or is_vevo(ex_title):
                return _result(REVIEW, official, "existing_topic_vevo", REPLACE)
            # The current link appears in no source at all while an official
            # one (682/684 WD, 137/158 MB) says otherwise.
            if ex_id not in wd_raw and ex_id not in mb_raw and ex_id not in dg_raw:
                return _result(REVIEW, official, "existing_disagrees", REPLACE)
        return _result(NONE, None, "already_linked")

    # (c) Official sources (WD 682/684, MB 4 true errors): auto only when every
    # other available pick agrees with them.
    if official:
        picks = {p for p in (wd, mb, dg, se) if p}
        if len(picks) == 1:
            return _result(AUTO, official, "official")
        return _result(REVIEW, official, "sources_disagree")

    # (d) Discogs (303 right / 372 in the benchmark, ~10 true errors). Arbitrated
    # 2026-12-11 by the operator: Discogs alone is reliable enough to link
    # (DISCOGS_ONLY_AUTO, default on; 0 = back to review). A set channel naming a
    # DIFFERENT channel is a real disagreement → always review.
    if dg:
        if se == dg:
            return _result(AUTO, dg, "discogs_sets_agree")
        if se:
            return _result(REVIEW, dg, "discogs_sets_disagree")
        return _result(AUTO if DISCOGS_ONLY_AUTO else REVIEW, dg, "discogs_only")

    # (e) Sets exact (~99 %): auto unless one of the two known false-positive
    # families applies.
    if se:
        if guard:
            return _result(REVIEW, se, f"sets_exact_{guard}")
        return _result(AUTO, se, "sets_exact")

    # (f) An inclusion match is too loose to link alone.
    if si:
        return _result(REVIEW, si, "sets_included")

    # (g) Nothing to go on.
    return _result(NONE, None, "no_evidence")


# ── Organizer decision ────────────────────────────────────────────────────────


def decide_organizer(
    n_artists: int,
    dominant_share: float,
    *,
    min_artists: int = ORG_MIN_ARTISTS,
    min_share: float = 0.6,
) -> str:
    """``"review"`` or ``"none"`` for an organizer (non-artist) channel.

    ``n_artists`` = distinct artists across the sets the channel hosts;
    ``dominant_share`` = share of those sets carried by the dominant organizer
    name. Never ``"auto"``: an organizer has no official source to corroborate
    it, so it always goes through a human. Proposed only when the channel is a
    real multi-artist venue (≥ ``min_artists``) consistently under one name
    (≥ ``min_share``).
    """
    if n_artists >= min_artists and dominant_share >= min_share:
        return REVIEW
    return NONE
