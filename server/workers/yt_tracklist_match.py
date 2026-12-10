"""Link one parsed YouTube tracklist line to a track (C14.c L2).

The L1 parser (:mod:`workers.yt_tracklist`) splits a line into two sides without
knowing which one is the artist — community lists are often written
"Title - Artist". This module tries BOTH orders (:func:`candidate_pairs`) against
the platform searchers and lets their validators decide:

1. Deezer — :func:`workers.enrichment._search_deezer_async` (cascade + the X3/X4
   validation ``deezer_enrich._deezer_hit_matches``: remix-aware title + folded
   artist), forward pair first, then reverse;
2. Beatport (opt-in, second resort) — :func:`workers.enrichment._search_beatport_async`
   (API v4 + the ``beatport.client`` artist/title guards), same order.

Both searchers are reused AS IS: no matcher is re-implemented here, so a line is
linked under exactly the precision guarantees of the catalog enrichment.

VERSION GUARD (correctif 1): those guarantees are loose on the VERSION — the
Beatport track pick compares the title by substring on ``name`` alone, ignoring
``mix_name``, so ~22 % of the Beatport links of the gate tied "Aria (Omiki Remix)"
to "Aria (Extended Mix)". Every validated hit (Deezer and Beatport) therefore also
goes through :func:`workers.yt_tracklist.version_compatible` (pure, stdlib — kept
there so the host-side ``regate`` can import it). A rejected hit is DISCARDED and
the loop goes on (next orientation, then Beatport); the shared searchers stay
untouched (they also serve the catalog drain).

OUTAGE ≠ NOT FOUND (E1): a ``DeezerHTTPError`` / ``BeatportHTTPError`` (and its
run-wide stop subclasses ``BeatportStopError``…) is NEVER turned into ``"none"``.
It propagates — the caller decides (retry later, mark the line in error, stop
Beatport for the run). ``"none"`` only ever means "searched, nothing validated".

No DB, no session: callable from a local tool, a Celery task or an OPS script.
"""

from dataclasses import dataclass, field, replace

from workers.enrichment import _search_beatport_async, _search_deezer_async
from workers.yt_tracklist import (
    KIND_CLEAN,
    TracklistLine,
    candidate_pairs,
    version_compatible,
)

__all__ = ["LineMatch", "match_line", "version_compatible"]

STATUS_DEEZER = "deezer"
STATUS_BEATPORT = "beatport"
STATUS_NONE = "none"
STATUS_SKIPPED = "skipped"

ORIENTATION_FORWARD = "forward"
ORIENTATION_REVERSE = "reverse"

# candidate_pairs() order: forward = (left, right), reverse = (right, left).
_ORIENTATIONS = (ORIENTATION_FORWARD, ORIENTATION_REVERSE)


@dataclass(frozen=True)
class LineMatch:
    """Outcome of :func:`match_line` for one tracklist line.

    ``status``: ``deezer`` / ``beatport`` (a validated hit), ``none`` (searched,
    nothing validated) or ``skipped`` (not searched: a non-clean line, or a clean
    line with no usable side once cleaned). ``orientation`` tells which side was
    the artist: ``forward`` = left, ``reverse`` = right (``None`` unless matched).
    ``matched_artist``/``matched_title`` are the PLATFORM's names, for human review.
    ``rejected_deezer``/``rejected_beatport`` count the validated hits DISCARDED
    by the version guard for this line (whatever the final status).
    ``beatport_track`` carries the normalized Beatport payload of the validated
    hit (the ``_normalize_api_track`` shape ``enrich_from_beatport`` consumes),
    so callers never re-read the track; it is left out of equality and repr.
    """

    status: str
    orientation: str | None = None
    deezer_track_id: str | None = None
    beatport_id: str | None = None
    matched_artist: str | None = None
    matched_title: str | None = None
    rejected_deezer: int = 0
    rejected_beatport: int = 0
    beatport_track: dict | None = field(default=None, compare=False, repr=False)

    @property
    def version_rejected(self):
        """Hits discarded by the version guard for this line (Deezer + Beatport)."""
        return self.rejected_deezer + self.rejected_beatport


SKIPPED = LineMatch(status=STATUS_SKIPPED)
NOT_FOUND = LineMatch(status=STATUS_NONE)


def _beatport_artist_names(track):
    names = [a.get("name") for a in (track.get("artists") or []) if a.get("name")]
    return ", ".join(names) or None


def _beatport_full_title(track):
    """Beatport keeps the version apart (``mix_name``): rebuild "Name (Mix)"."""
    name = track.get("name") or ""
    mix = track.get("mix_name") or ""
    if mix and mix.lower() not in name.lower():
        return f"{name} ({mix})" if name else mix
    return name or None


async def match_line(
    pool, line: TracklistLine, *, use_beatport: bool = False, rcache=None
) -> LineMatch:
    """Link ``line`` to a Deezer track (else, opt-in, a Beatport track).

    - a non-``clean`` line → ``skipped`` (no request);
    - a clean line whose sides are empty once cleaned (no search pair) →
      ``skipped`` too: nothing was searched, so it must not read as a miss;
    - Deezer on the forward pair, then the reverse pair: the first VALIDATED hit
      that is also :func:`version_compatible` with the pair's title wins
      (``status="deezer"``); a hit of the wrong version is discarded (counted)
      and the loop goes on;
    - if both fail and ``use_beatport``: same loop on Beatport;
    - else ``none`` (carrying the discard counts).

    ``pool`` is a :class:`workers.async_http.HttpPool` (or any object exposing
    ``deezer_get`` / ``beatport_api_get``). ``rcache`` is the optional Redis
    read-through cache of the Beatport searcher. HTTP errors PROPAGATE (E1).
    """
    if line.kind != KIND_CLEAN:
        return SKIPPED
    pairs = candidate_pairs(line)
    if not pairs:
        return SKIPPED

    rejected = {STATUS_DEEZER: 0, STATUS_BEATPORT: 0}

    def _counts():
        return {
            "rejected_deezer": rejected[STATUS_DEEZER],
            "rejected_beatport": rejected[STATUS_BEATPORT],
        }

    for orientation, (artist, title) in zip(_ORIENTATIONS, pairs):
        hit = await _search_deezer_async(pool, artist, title)
        if not hit:
            continue
        if not version_compatible(title, hit.get("title") or ""):
            rejected[STATUS_DEEZER] += 1
            continue
        return LineMatch(
            status=STATUS_DEEZER,
            orientation=orientation,
            deezer_track_id=str(hit["id"]),
            matched_artist=(hit.get("artist") or {}).get("name"),
            matched_title=hit.get("title"),
            **_counts(),
        )

    if use_beatport:
        for orientation, (artist, title) in zip(_ORIENTATIONS, pairs):
            track = await _search_beatport_async(pool, title, artist, None, rcache)
            if not track:
                continue
            full_title = _beatport_full_title(track)
            if not version_compatible(title, full_title or ""):
                rejected[STATUS_BEATPORT] += 1
                continue
            return LineMatch(
                status=STATUS_BEATPORT,
                orientation=orientation,
                beatport_id=str(track["id"]),
                matched_artist=_beatport_artist_names(track),
                matched_title=full_title,
                beatport_track=track,
                **_counts(),
            )

    return replace(NOT_FOUND, **_counts())
