"""Artist → YouTube-channel resolution cascade (C14.b 🅱, L1 — server-side).

The SERVER-SIDE port of the local gate cascade
(``scripts/local/channel_resolve_gate/resolve.py``): given an artist name, resolve
its YouTube channel with a 2-level cascade — official links (auto, high-confidence)
first, then an assisted search fallback (human-confirmed). On-demand only (never a
mass sweep), in-container (the prod YouTube key is restricted to the server's IPv4,
so the search tier ONLY works from the server — by design).

Two precision guards make this trustworthy:

  * an ENTITY guard on Wikidata — a ``P2397`` (YouTube channel id) is trusted ONLY
    when the Wikidata entity actually IS a music entity (``P31`` human/band/ensemble
    OR ``P106`` DJ/musician/composer/producer). A city that happens to carry a
    ``P2397`` (or a generic word) is rejected outright.
  * a fold-match guard on the search fallback — a raw search hit becomes a candidate
    only when its channel title folds-equal-or-contained to the artist name
    (:func:`fold_match`, reusing :func:`workers.artist_names.punct_fold_key`), and a
    "… - Topic" auto-channel (YouTube Music, never real sets) is excluded.

Cascade, stopping at the first that resolves:

  (a) Wikidata    : wbsearchentities → top Q-id → wbgetentities claims → guarded
                    ``P2397``. method="wikidata", confidence="high". Notes ``P3040``
                    (SoundCloud) to size the future SoundCloud volet.
  (b) MusicBrainz : an artist search → url-rels → an official YouTube link →
                    channel id. STRICT 1 req/s. method="musicbrainz",
                    confidence="high". Notes a SoundCloud rel.
  (c) YouTube search (only when ``allow_search`` and an ``api_key`` is set) →
                    filter "- Topic" → verify by :func:`fold_match` →
                    method="search", confidence="NEEDS_VERIFY".

Both official tiers (a, b) only ever return a channel *id* — yet MusicBrainz (and
sometimes Wikidata) point at a YouTube Music "… - Topic" auto-channel (zero real
sets). So before accepting an official channel id its real title is fetched
(:func:`workers.youtube.fetch_channel_title`) and a "- Topic" is REJECTED
(:func:`_accept_official_channel`) — the cascade then falls through to the next
tier (a MB "- Topic" thus drops to ``search``, which finds the real channel or
nothing). Best-effort: a missing key or a title-fetch outage accepts without the
check (never loses an otherwise-official resolution).

Design, mirroring ``workers/youtube.py``: HTTP goes through INJECTED httpx clients
(mockable in tests, zero real network), each request carries an explicit
User-Agent (Wikidata AND MusicBrainz 403/429 a blank one), and rate is paced by an
INJECTED async ``sleep`` (default :func:`asyncio.sleep`) so tests spend no wall
time. Per-method errors are ISOLATED — a Wikidata outage still lets MusicBrainz and
the search fallback run; :func:`resolve_artist_channel` never raises.
"""

import asyncio
import logging
import os
import re
from urllib.parse import quote

import httpx
from workers.artist_names import punct_fold_key
from workers.youtube import fetch_channel_title, resolve_channel_refs, search_channels

logger = logging.getLogger(__name__)

# ── Endpoints & tunables ──────────────────────────────────────────────────────

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
# Wikidata SPARQL endpoint — DISTINCT from the w/api.php search/claims API above.
# resolve_channel_by_deezer_id anchors on the Deezer artist id (property P2722)
# instead of the artist name: far more reliable, and the cohort already holds a
# deezer_id for ~99.6% of its members.
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
MUSICBRAINZ_API = "https://musicbrainz.org/ws/2"

# Politeness. Wikidata is generous but be gentle; MusicBrainz is a STRICT 1 req/s.
# Env-tunable so an operator can pace an ad-hoc batch without a code change.
WIKIDATA_DELAY = float(os.environ.get("WIKIDATA_RESOLVE_DELAY", "0.5"))
MUSICBRAINZ_DELAY = float(os.environ.get("MUSICBRAINZ_RESOLVE_DELAY", "1.0"))

# A folded name shorter than this is not trusted for an INCLUSION match (a 2-3 char
# fold would trivially match a long channel title). Env-tunable.
SEARCH_FOLD_MIN_LEN = int(os.environ.get("CHANNEL_RESOLVE_FOLD_MIN_LEN", "5"))
# How many YouTube channel hits to verify per name (each search.list costs 100
# quota units — the whole call is single-shot per name, gated on api_key upstream).
SEARCH_LIMIT = int(os.environ.get("CHANNEL_RESOLVE_SEARCH_LIMIT", "6"))

# How many Deezer ids per SPARQL VALUES query (one network request per chunk). Kept
# modest so a chunk's query URL + response stays small; env-tunable for an operator.
DEEZER_SPARQL_CHUNK = int(os.environ.get("CHANNEL_RESOLVE_DEEZER_CHUNK", "100"))

# Per-request cap for :func:`wikidata_links_by_deezer_ids` (C14.d L4): that query
# carries FOUR OPTIONALs (P2397/P434/P1953/P3040) and the benchmark saw ReadTimeouts
# at 100 ids per request — so whatever the env says, never more than 40 per query.
WIKIDATA_LINKS_MAX_CHUNK = 40
WIKIDATA_LINKS_CHUNK = min(DEEZER_SPARQL_CHUNK, WIKIDATA_LINKS_MAX_CHUNK)

# MusicBrainz answers 503 when its global rate limiter trips: retried twice, after
# these waits (seconds), before giving up with ChannelResolveHTTPError.
MUSICBRAINZ_503_BACKOFF = (3.0, 10.0)

# Discogs (C14.d L4): authenticated API (60 req/min with a personal token). The
# caller reads the token from env DISCOGS_TOKEN and passes it in; it is never
# logged. A 429 is retried ONCE after DISCOGS_429_WAIT seconds.
DISCOGS_API = "https://api.discogs.com"
DISCOGS_DELAY = float(os.environ.get("DISCOGS_DELAY", "1.1"))
DISCOGS_429_WAIT = 60.0

# Wikidata & MusicBrainz both REQUIRE a descriptive, contactable User-Agent (they
# 403/429 a blank one). Env-tunable; keep it identifying with a contact.
RESOLVE_USER_AGENT = os.environ.get(
    "CHANNEL_RESOLVE_USER_AGENT",
    "diggy-channel-resolve/1.0 "
    "(https://diggy-music.fr; williamb.bienvenu@gmail.com) server-preflight",
)

# ── Wikidata entity guard ─────────────────────────────────────────────────────
# P31 (instance of): the entity must BE a person/band/ensemble …
MUSIC_INSTANCE_QIDS = frozenset(
    {
        "Q5",        # human
        "Q215380",   # musical group / band
        "Q2088357",  # musical ensemble
    }
)
# … OR carry a musical P106 (occupation).
MUSIC_OCCUPATION_QIDS = frozenset(
    {
        "Q130857",   # DJ
        "Q639669",   # musician
        "Q36834",    # composer
        "Q183945",   # record producer
    }
)


class ChannelResolveHTTPError(Exception):
    """Wikidata / MusicBrainz returned a non-200.

    Twin of :class:`~workers.youtube.YouTubeHTTPError`: lets the cascade tell an
    outage apart from a legitimate empty result. Raised by the low-level fetch and
    CAUGHT per-method in :func:`resolve_artist_channel` (never a global crash).
    """

    def __init__(self, status_code: int, context: str):
        self.status_code = status_code
        self.context = context
        super().__init__(f"resolve source returned {status_code} on {context}")


# ── YouTube URL parsing / building (ported from the local gate) ───────────────
# youtube.py has no PUBLIC pure URL→ref parser (only the async, network-bound
# ``resolve_channel_id`` and private regexes), so the gate's pure parser is ported
# here — the port the L1 brief asks for. Kept spirit-synced with youtube.py's
# regexes (« UC… » channel id, @handle, /c/, /user/).
_YT_CHANNEL_RE = re.compile(r"youtube\.com/channel/([A-Za-z0-9_-]+)", re.IGNORECASE)
_YT_HANDLE_RE = re.compile(r"youtube\.com/(@[A-Za-z0-9_.-]+)", re.IGNORECASE)
_YT_CUSTOM_RE = re.compile(r"youtube\.com/c/([A-Za-z0-9_.-]+)", re.IGNORECASE)
_YT_USER_RE = re.compile(r"youtube\.com/user/([A-Za-z0-9_.-]+)", re.IGNORECASE)


def parse_youtube_ref(url: str | None) -> tuple[str, str] | None:
    """Extract a ``(kind, ref)`` from a YouTube URL, or ``None``.

    kind ∈ channel_id ("UC…") / handle ("@name") / custom ("/c/Name") / user
    ("/user/Name"). Matched most-specific-first so "/channel/" wins over a bare path.
    """
    if not url:
        return None
    for kind, rx in (
        ("channel_id", _YT_CHANNEL_RE),
        ("handle", _YT_HANDLE_RE),
        ("custom", _YT_CUSTOM_RE),
        ("user", _YT_USER_RE),
    ):
        m = rx.search(url)
        if m:
            return kind, m.group(1)
    return None


def youtube_url_from_ref(kind: str, ref: str) -> str:
    """Canonical YouTube URL for a ``(kind, ref)``."""
    if kind == "channel_id":
        return f"https://www.youtube.com/channel/{ref}"
    if kind == "handle":
        return f"https://www.youtube.com/{ref}"
    if kind == "custom":
        return f"https://www.youtube.com/c/{ref}"
    if kind == "user":
        return f"https://www.youtube.com/user/{ref}"
    return ""


# ── Name folding for the search-fallback verification ─────────────────────────


def _equal_or_included(a: str, b: str, min_len: int) -> bool:
    """Equal, or the shorter of ``a``/``b`` contained in the longer, with a length
    guard. Assumes both non-empty."""
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= min_len and shorter in longer


def fold_match(name: str, title: str, min_len: int = SEARCH_FOLD_MIN_LEN) -> bool:
    """True when the artist ``name`` folds equal to — or is confidently contained
    in — the channel ``title`` (or vice-versa).

    Reuses :func:`workers.artist_names.punct_fold_key` for the fold, then two passes:
    on the folded forms (equal, or an inclusion whose shorter side is ≥ ``min_len``),
    and a SPACE-INSENSITIVE pass with every space removed on both sides
    ("Amelie Lens" vs "AmelieLens", "David Guetta" vs "davidguettaofficial") —
    YouTube titles/handles are often glued together, safe because the search tier
    stays ``NEEDS_VERIFY`` (human-confirmed). A blank fold on either side (fully
    non-Latin name) never matches, in either pass (invariant #4).
    """
    a = punct_fold_key(name)
    b = punct_fold_key(title)
    if not a or not b:
        return False
    if _equal_or_included(a, b, min_len):
        return True
    a_ns = a.replace(" ", "")
    b_ns = b.replace(" ", "")
    if not a_ns or not b_ns:
        return False
    return _equal_or_included(a_ns, b_ns, min_len)


def is_topic_channel(title: str | None) -> bool:
    """True when ``title`` is a YouTube Music "… - Topic" auto-channel.

    These carry only algorithmically-generated audio uploads (never real DJ sets),
    so a hit whose title ends in "- Topic" is EXCLUDED from the search fallback.
    """
    return bool(title) and title.strip().lower().endswith("- topic")


# ── Wikidata helpers ──────────────────────────────────────────────────────────


def _headers(user_agent: str) -> dict[str, str]:
    return {"User-Agent": user_agent, "Accept": "application/json"}


async def _get_json(
    client: httpx.AsyncClient, url: str, params: dict, headers: dict, context: str
) -> dict:
    """GET ``url`` and return parsed JSON; raise :class:`ChannelResolveHTTPError` on
    a non-200. The single network seam the resolvers route through."""
    resp = await client.get(url, params=params, headers=headers)
    if resp.status_code != 200:
        raise ChannelResolveHTTPError(resp.status_code, context)
    return resp.json()


def _sparql_headers(user_agent: str) -> dict[str, str]:
    """Headers for the SPARQL endpoint — same descriptive UA, but the
    sparql-results JSON Accept (the query.wikidata.org endpoint negotiates on it)."""
    return {"User-Agent": user_agent, "Accept": "application/sparql-results+json"}


def _chunks(seq: list, size: int):
    """Yield successive ``size``-length slices of ``seq`` (local helper)."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _dedup_ordered(ids) -> list[str]:
    """Strip + de-duplicate ``ids`` to non-empty strings, first-seen order kept."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in ids or []:
        value = str(raw).strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _claim_string(claims: dict, prop: str) -> str | None:
    """First non-empty STRING value of ``prop`` in a Wikidata claims dict, or None."""
    for c in claims.get(prop) or []:
        try:
            value = c["mainsnak"]["datavalue"]["value"]
        except (KeyError, TypeError):
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _claim_entity_ids(claims: dict, prop: str) -> list[str]:
    """All wikibase-entity Q-ids of ``prop`` in a Wikidata claims dict.

    P31/P106 values are wikibase-entityid objects
    (``{"entity-type": "item", "id": "Q5", …}``) — this pulls the ``id``.
    """
    out: list[str] = []
    for c in claims.get(prop) or []:
        try:
            value = c["mainsnak"]["datavalue"]["value"]
        except (KeyError, TypeError):
            continue
        if isinstance(value, dict):
            qid = value.get("id")
            if qid:
                out.append(qid)
    return out


def is_music_entity(claims: dict) -> bool:
    """True when a Wikidata claims dict describes a MUSIC entity (the entity guard).

    Guards ``P2397`` against a false positive: only a person/band/ensemble (``P31``)
    OR an entity with a musical occupation (``P106`` DJ/musician/composer/producer)
    is trusted. A city or generic word carrying a stray ``P2397`` fails here.
    """
    if set(_claim_entity_ids(claims, "P31")) & MUSIC_INSTANCE_QIDS:
        return True
    return bool(set(_claim_entity_ids(claims, "P106")) & MUSIC_OCCUPATION_QIDS)


async def resolve_wikidata(
    client: httpx.AsyncClient,
    name: str,
    *,
    sleep=asyncio.sleep,
    user_agent: str = RESOLVE_USER_AGENT,
) -> dict:
    """Resolve ``name`` via Wikidata → ``{channel_id, has_soundcloud, is_music_entity}``.

    wbsearchentities → top Q-id → wbgetentities claims. The ENTITY GUARD
    (:func:`is_music_entity`) gates everything: a non-music top hit returns
    ``channel_id=None`` even if it carries a ``P2397``. Otherwise ``channel_id`` =
    ``P2397`` (the "UC…" YouTube channel id) and ``has_soundcloud`` = ``P3040``
    present. Raises :class:`ChannelResolveHTTPError` on a non-200 (caught upstream).
    """
    empty = {"channel_id": None, "has_soundcloud": False, "is_music_entity": False}
    name = (name or "").strip()
    if not name:
        return empty
    headers = _headers(user_agent)

    await sleep(WIKIDATA_DELAY)
    data = await _get_json(
        client,
        WIKIDATA_API,
        {
            "action": "wbsearchentities",
            "search": name,
            "language": "en",
            "uselang": "en",
            "format": "json",
            "type": "item",
            "limit": 5,
        },
        headers,
        "wikidata:search",
    )
    hits = data.get("search") or []
    qid = hits[0].get("id") if hits else None
    if not qid:
        return empty

    await sleep(WIKIDATA_DELAY)
    data = await _get_json(
        client,
        WIKIDATA_API,
        {"action": "wbgetentities", "ids": qid, "format": "json", "props": "claims"},
        headers,
        "wikidata:claims",
    )
    claims = ((data.get("entities") or {}).get(qid) or {}).get("claims") or {}
    if not is_music_entity(claims):
        return empty

    return {
        "channel_id": _claim_string(claims, "P2397") or None,
        "has_soundcloud": bool(_claim_string(claims, "P3040")),
        "is_music_entity": True,
    }


# ── MusicBrainz helpers ───────────────────────────────────────────────────────


def _scan_rels_for_links(relations: list) -> tuple[str | None, str | None]:
    """Return ``(youtube_url, soundcloud_url)`` — the first of each in url-rels."""
    yt = sc = None
    for rel in relations:
        target = (rel.get("url") or {}).get("resource") or ""
        if not target:
            continue
        low = target.lower()
        if yt is None and "youtube.com" in low:
            yt = target
        if sc is None and "soundcloud.com" in low:
            sc = target
    return yt, sc


async def resolve_musicbrainz(
    client: httpx.AsyncClient,
    name: str,
    mbid: str | None = None,
    *,
    sleep=asyncio.sleep,
    user_agent: str = RESOLVE_USER_AGENT,
) -> dict:
    """Resolve ``name`` via MusicBrainz → ``{channel_id, channel_url, has_soundcloud}``.

    Uses ``mbid`` when supplied, else searches ``ws/2/artist`` for the top hit, then
    reads its ``url-rels`` for an official YouTube link (channel/@handle/c/user →
    :func:`parse_youtube_ref`) and a SoundCloud rel. STRICT 1 req/s (paced by the
    injected ``sleep``). Raises :class:`ChannelResolveHTTPError` on a non-200.
    """
    empty = {"channel_id": None, "channel_url": None, "has_soundcloud": False}
    headers = _headers(user_agent)

    if not mbid:
        name = (name or "").strip()
        if not name:
            return empty
        await sleep(MUSICBRAINZ_DELAY)
        data = await _get_json(
            client,
            f"{MUSICBRAINZ_API}/artist",
            {"query": name, "fmt": "json", "limit": 3},
            headers,
            "musicbrainz:search",
        )
        artists = data.get("artists") or []
        mbid = artists[0].get("id") if artists else None
        if not mbid:
            return empty

    await sleep(MUSICBRAINZ_DELAY)
    data = await _get_json(
        client,
        f"{MUSICBRAINZ_API}/artist/{quote(mbid)}",
        {"inc": "url-rels", "fmt": "json"},
        headers,
        "musicbrainz:rels",
    )
    yt_url, sc_url = _scan_rels_for_links(data.get("relations") or [])
    has_sc = bool(sc_url)
    ref = parse_youtube_ref(yt_url) if yt_url else None
    if not ref:
        return {"channel_id": None, "channel_url": None, "has_soundcloud": has_sc}
    kind, val = ref
    return {
        "channel_id": val,
        "channel_url": youtube_url_from_ref(kind, val),
        "has_soundcloud": has_sc,
    }


# ── Cascade ───────────────────────────────────────────────────────────────────


async def _accept_official_channel(
    yt_client: httpx.AsyncClient,
    channel_id: str,
    api_key: str,
    *,
    name: str,
) -> tuple[bool, str | None]:
    """Verify an OFFICIAL-link channel id (Wikidata/MusicBrainz tier) is not a
    YouTube Music "… - Topic" auto-channel, returning ``(accept, title)``.

    The official tiers only ever hand back a channel id (no title), so a
    :func:`is_topic_channel` check has nothing to bite on — yet MusicBrainz (and
    sometimes Wikidata) do point at a "- Topic" channel (zero real sets). We fetch
    the real title via :func:`workers.youtube.fetch_channel_title` and reject it:

      * ``api_key`` absent → ``(True, None)`` — no fetch possible, accept best-effort
        (a key-less env must not lose the resolution). Logged.
      * fetch error → ``(True, None)`` — ISOLATED (logged), accept without the check
        (a title-fetch outage must not fail an otherwise-official resolution).
      * a "- Topic" title → ``(False, None)`` — REJECT this tier; the cascade falls
        through to the next one (a MB "- Topic" thus drops to the ``search`` tier,
        which finds the real channel or nothing).
      * otherwise → ``(True, title)`` — accept, carrying the real channel title.
    """
    if not api_key:
        logger.info(
            "resolve_artist_channel: no api_key for %r — accepting official "
            "channel %s without a '- Topic' check",
            name,
            channel_id,
        )
        return True, None
    try:
        title = await fetch_channel_title(yt_client, channel_id, api_key)
    except Exception as exc:  # title-fetch outage isolated — accept without check
        logger.warning(
            "resolve_artist_channel: title fetch failed for %s (%r): %s — "
            "accepting official channel without a '- Topic' check",
            channel_id,
            name,
            exc,
        )
        return True, None
    if title is None:
        # channels.list answered with no item: the channel no longer exists (deleted
        # or terminated). A dead official link must not be proposed — fall through.
        logger.info(
            "resolve_artist_channel: rejecting unknown channel %s for %r",
            channel_id,
            name,
        )
        return False, None
    if is_topic_channel(title):
        logger.info(
            "resolve_artist_channel: rejecting '- Topic' channel %s (%r) for %r",
            channel_id,
            title,
            name,
        )
        return False, None
    return True, title


# ── Deezer-id batch resolution (official channels, no name, no quota) ──────────


async def resolve_channel_by_deezer_id(
    deezer_ids,
    *,
    wiki_client: httpx.AsyncClient,
    yt_client: httpx.AsyncClient,
    api_key: str,
    sleep=asyncio.sleep,
    user_agent: str = RESOLVE_USER_AGENT,
    chunk_size: int = DEEZER_SPARQL_CHUNK,
) -> dict:
    """Resolve a batch of Deezer artist ids to their OFFICIAL YouTube channel.

    Anchors on the Deezer artist id (Wikidata ``P2722``) rather than the artist
    name — far more reliable, and FREE (SPARQL has no quota). One SPARQL query per
    ``chunk_size`` ids maps ``P2722`` → ``P2397`` (the YouTube channel id)::

        SELECT ?deezer ?channel WHERE {
          VALUES ?deezer { "id1" "id2" … }
          ?item wdt:P2722 ?deezer .
          OPTIONAL { ?item wdt:P2397 ?channel }
        }

    No :func:`is_music_entity` guard is needed here (unlike :func:`resolve_wikidata`):
    carrying a ``P2722`` already makes the entity a music artist, so the id IS the
    guard. Each resolved channel id is still run through
    :func:`_accept_official_channel` (fetch its real title, REJECT a YouTube Music
    "… - Topic" auto-channel) — reused VERBATIM — before being accepted.

    Returns ``{deezer_id: {channel_id, channel_title, url, method, confidence}}`` for
    the ids that resolved to a real official channel ONLY; a miss (no ``P2722`` match
    or no ``P2397``) or a "- Topic" rejection is simply absent from the map.
    ``method="wikidata_deezer"``, ``confidence="high"``.

    Raises :class:`ChannelResolveHTTPError` if a SPARQL query returns a non-200 — the
    caller passes manageable batches and catches per batch so one transient outage
    neither fails the whole run nor marks its ids as tried (they retry next run).
    Title fetches inside :func:`_accept_official_channel` are isolated there (accepted
    best-effort on an outage), so they never raise out of this function.
    """
    out: dict[str, dict] = {}
    ids = _dedup_ordered(deezer_ids)
    if not ids:
        return out
    headers = _sparql_headers(user_agent)

    for chunk in _chunks(ids, chunk_size):
        await sleep(WIKIDATA_DELAY)
        values = " ".join(f'"{d}"' for d in chunk)
        query = (
            "SELECT ?deezer ?channel WHERE { "
            f"VALUES ?deezer {{ {values} }} "
            "?item wdt:P2722 ?deezer . "
            "OPTIONAL { ?item wdt:P2397 ?channel } }"
        )
        data = await _get_json(
            wiki_client,
            WIKIDATA_SPARQL,
            {"query": query, "format": "json"},
            headers,
            "wikidata:sparql:deezer",
        )

        # deezer_id → first channel id carrying a P2397 (an item without one is a
        # miss and is skipped — it simply never enters `candidates`).
        candidates: dict[str, str] = {}
        for binding in (data.get("results") or {}).get("bindings") or []:
            deezer_val = (binding.get("deezer") or {}).get("value")
            channel_val = (binding.get("channel") or {}).get("value")
            if deezer_val and channel_val:
                candidates.setdefault(deezer_val, channel_val)

        for deezer_val, channel_id in candidates.items():
            accept, title = await _accept_official_channel(
                yt_client, channel_id, api_key, name=f"deezer:{deezer_val}"
            )
            if accept:
                out[deezer_val] = {
                    "channel_id": channel_id,
                    "channel_title": title,
                    "url": youtube_url_from_ref("channel_id", channel_id),
                    "method": "wikidata_deezer",
                    "confidence": "high",
                }
    return out


# ── Multi-source link collection (C14.d L4) ───────────────────────────────────
# These clients only COLLECT the raw candidate links of each source; the decision
# (which channel, auto or review) lives in the PURE module
# :mod:`workers.channel_link_rules`. None of them fetches a channel title, none
# spends YouTube quota.


def _first_value(binding: dict, key: str) -> str | None:
    value = (binding.get(key) or {}).get("value")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


async def wikidata_links_by_deezer_ids(
    ids,
    *,
    client: httpx.AsyncClient,
    user_agent: str = RESOLVE_USER_AGENT,
    sleep=asyncio.sleep,
    chunk_size: int = WIKIDATA_LINKS_CHUNK,
) -> dict[str, dict]:
    """Map Deezer artist ids to their Wikidata links, one SPARQL query per chunk.

    Returns ``{deezer_id: {"youtube_ids": [every P2397], "mbid": P434 | None,
    "discogs_id": P1953 | None, "soundcloud": P3040 | None}}`` for the ids carried
    by a Wikidata item (``P2722``); an id with no item is absent. ALL the ``P2397``
    are kept (an item may list a main channel plus a Topic/VEVO one — the choice
    is :func:`workers.channel_link_rules.pick_main_channel`'s). Benchmark: 682/684
    right on 815 known links.

    ``chunk_size`` is clamped to :data:`WIKIDATA_LINKS_MAX_CHUNK` (40). A non-200
    raises :class:`ChannelResolveHTTPError`. Does not touch
    :func:`resolve_channel_by_deezer_id`, which keeps its own behaviour.
    """
    out: dict[str, dict] = {}
    deezer_ids = _dedup_ordered(ids)
    if not deezer_ids:
        return out
    size = max(1, min(int(chunk_size), WIKIDATA_LINKS_MAX_CHUNK))
    headers = _sparql_headers(user_agent)

    for chunk in _chunks(deezer_ids, size):
        await sleep(WIKIDATA_DELAY)
        values = " ".join(f'"{d}"' for d in chunk)
        query = (
            "SELECT ?deezer ?channel ?mbid ?discogs ?soundcloud WHERE { "
            f"VALUES ?deezer {{ {values} }} "
            "?item wdt:P2722 ?deezer . "
            "OPTIONAL { ?item wdt:P2397 ?channel } "
            "OPTIONAL { ?item wdt:P434 ?mbid } "
            "OPTIONAL { ?item wdt:P1953 ?discogs } "
            "OPTIONAL { ?item wdt:P3040 ?soundcloud } }"
        )
        data = await _get_json(
            client,
            WIKIDATA_SPARQL,
            {"query": query, "format": "json"},
            headers,
            "wikidata:sparql:links",
        )
        # The OPTIONALs multiply rows (cartesian product): fold them back per id.
        for binding in (data.get("results") or {}).get("bindings") or []:
            deezer_val = _first_value(binding, "deezer")
            if not deezer_val:
                continue
            entry = out.setdefault(
                deezer_val,
                {"youtube_ids": [], "mbid": None, "discogs_id": None, "soundcloud": None},
            )
            channel = _first_value(binding, "channel")
            if channel and channel not in entry["youtube_ids"]:
                entry["youtube_ids"].append(channel)
            for key, field in (
                ("mbid", "mbid"),
                ("discogs", "discogs_id"),
                ("soundcloud", "soundcloud"),
            ):
                if entry[field] is None:
                    entry[field] = _first_value(binding, key)
    return out


_DISCOGS_ARTIST_RE = re.compile(r"discogs\.com/(?:[a-z]{2}/)?artist/(\d+)", re.IGNORECASE)


def _scan_rels_all_links(relations: list) -> tuple[list[str], list[str], list[str]]:
    """Every YouTube URL, Discogs artist id and SoundCloud URL in MB url-rels.

    Unlike :func:`_scan_rels_for_links` (first of each), C14.d keeps them ALL: the
    benchmark's 21 non-conforming MB picks were mostly a "- Topic", a VEVO or a
    secondary channel listed first — the main one was further down.
    """
    youtube: list[str] = []
    discogs: list[str] = []
    soundcloud: list[str] = []
    for rel in relations or []:
        target = ((rel or {}).get("url") or {}).get("resource") or ""
        if not target:
            continue
        low = target.lower()
        if "youtube.com" in low:
            if target not in youtube:
                youtube.append(target)
        elif "soundcloud.com" in low:
            if target not in soundcloud:
                soundcloud.append(target)
        else:
            m = _DISCOGS_ARTIST_RE.search(target)
            if m and m.group(1) not in discogs:
                discogs.append(m.group(1))
    return youtube, discogs, soundcloud


async def _musicbrainz_get(
    client: httpx.AsyncClient,
    url: str,
    params: dict,
    headers: dict,
    context: str,
    sleep,
) -> dict | None:
    """MusicBrainz GET paced at :data:`MUSICBRAINZ_DELAY`: 200 → JSON, 404 → None,
    503 → retried after each wait of :data:`MUSICBRAINZ_503_BACKOFF`, then (like
    any other non-200) :class:`ChannelResolveHTTPError`."""
    waits = list(MUSICBRAINZ_503_BACKOFF)
    while True:
        await sleep(MUSICBRAINZ_DELAY)
        resp = await client.get(url, params=params, headers=headers)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 404:
            return None
        if resp.status_code == 503 and waits:
            await sleep(waits.pop(0))
            continue
        raise ChannelResolveHTTPError(resp.status_code, context)


async def musicbrainz_links_by_mbid(
    mbid: str,
    *,
    client: httpx.AsyncClient,
    user_agent: str = RESOLVE_USER_AGENT,
    sleep=asyncio.sleep,
) -> dict | None:
    """Read an MB artist's url-rels → ``{"mbid", "youtube_urls", "discogs_ids",
    "soundcloud_urls"}``; ``None`` when the mbid is unknown (404).

    Lets a caller reuse the ``P434`` already given by Wikidata (one request saved).
    """
    mbid = (mbid or "").strip()
    if not mbid:
        return None
    data = await _musicbrainz_get(
        client,
        f"{MUSICBRAINZ_API}/artist/{quote(mbid)}",
        {"inc": "url-rels", "fmt": "json"},
        _headers(user_agent),
        "musicbrainz:rels",
        sleep,
    )
    if data is None:
        return None
    youtube, discogs, soundcloud = _scan_rels_all_links(data.get("relations") or [])
    return {
        "mbid": mbid,
        "youtube_urls": youtube,
        "discogs_ids": discogs,
        "soundcloud_urls": soundcloud,
    }


async def musicbrainz_links_by_deezer_id(
    deezer_id,
    *,
    client: httpx.AsyncClient,
    user_agent: str = RESOLVE_USER_AGENT,
    sleep=asyncio.sleep,
) -> dict | None:
    """Find the MB artist behind a Deezer artist URL, then read its url-rels.

    ``GET /ws/2/url?resource=https://www.deezer.com/artist/{id}&inc=artist-rels``
    → the first linked artist's mbid → :func:`musicbrainz_links_by_mbid`. ``None``
    when MB has no record of that URL (404) or no artist behind it. Benchmark:
    137/158 conform, the 21 others mostly Topic/VEVO/secondary picks, only 4 true
    errors — hence ALL YouTube links are returned for
    :func:`workers.channel_link_rules.pick_main_channel` to choose from.
    """
    deezer_id = str(deezer_id or "").strip()
    if not deezer_id:
        return None
    data = await _musicbrainz_get(
        client,
        f"{MUSICBRAINZ_API}/url",
        {
            "resource": f"https://www.deezer.com/artist/{deezer_id}",
            "inc": "artist-rels",
            "fmt": "json",
        },
        _headers(user_agent),
        "musicbrainz:url",
        sleep,
    )
    if data is None:
        return None
    mbid = None
    for rel in data.get("relations") or []:
        mbid = ((rel or {}).get("artist") or {}).get("id")
        if mbid:
            break
    if not mbid:
        return None
    return await musicbrainz_links_by_mbid(
        mbid, client=client, user_agent=user_agent, sleep=sleep
    )


async def discogs_links(
    discogs_id,
    *,
    client: httpx.AsyncClient,
    token: str,
    user_agent: str = RESOLVE_USER_AGENT,
    sleep=asyncio.sleep,
) -> list[str] | None:
    """YouTube URLs listed on a Discogs artist page (``urls`` field).

    ``None`` without a token (no call at all) or for an unknown artist (404). A 429
    is retried once after :data:`DISCOGS_429_WAIT`; any other non-200 raises
    :class:`ChannelResolveHTTPError` (the token never appears in it). Benchmark:
    303/372 right but ~10 true errors (personal/old low-subscriber channels) — so
    the decision module NEVER auto-links on Discogs alone.
    """
    discogs_id = str(discogs_id or "").strip()
    if not token or not discogs_id:
        return None
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Authorization": f"Discogs token={token}",
    }
    retried = False
    while True:
        await sleep(DISCOGS_DELAY)
        resp = await client.get(
            f"{DISCOGS_API}/artists/{quote(discogs_id)}", params={}, headers=headers
        )
        if resp.status_code == 200:
            break
        if resp.status_code == 404:
            return None
        if resp.status_code == 429 and not retried:
            retried = True
            await sleep(DISCOGS_429_WAIT)
            continue
        raise ChannelResolveHTTPError(resp.status_code, "discogs:artist")
    out: list[str] = []
    for url in resp.json().get("urls") or []:
        if isinstance(url, str) and "youtube.com" in url.lower() and url not in out:
            out.append(url.strip())
    return out


async def _mb_ref_to_channel_id(
    yt_client: httpx.AsyncClient, mb: dict, api_key: str, *, name: str
) -> str | None:
    """The « UC… » id behind a MusicBrainz YouTube link, or ``None``.

    MusicBrainz often stores a ``@handle`` / ``/user/`` / ``/c/`` URL rather than a
    channel id, and such a handle can be dead (renamed or deleted channel —
    2026-12-11: « @twogirlsonemom » was proposed, then « Confirmer » failed with
    « channel_id introuvable »). The ref is resolved through
    :func:`workers.youtube.resolve_channel_refs` (forHandle/forUsername, 1 unit,
    never ``search.list``); an unresolvable ref returns ``None`` so the cascade
    falls through instead of proposing a link that cannot be confirmed.
    """
    url = mb.get("channel_url")
    ref = parse_youtube_ref(url) if url else None
    if not ref:
        return mb.get("channel_id")
    if ref[0] == "channel_id":
        return ref[1]
    mapping, _units = await resolve_channel_refs(yt_client, [ref], api_key)
    cid = mapping.get(ref)
    if not cid:
        logger.info(
            "resolve_artist_channel: musicbrainz link %s for %r does not resolve",
            url,
            name,
        )
    return cid


async def resolve_artist_channel(
    name: str,
    *,
    wiki_client: httpx.AsyncClient,
    mb_client: httpx.AsyncClient,
    yt_client: httpx.AsyncClient,
    api_key: str,
    allow_search: bool = True,
    sleep=asyncio.sleep,
    user_agent: str = RESOLVE_USER_AGENT,
    fold_min_len: int = SEARCH_FOLD_MIN_LEN,
    search_limit: int = SEARCH_LIMIT,
) -> dict | None:
    """Run the 2-level cascade for one artist ``name``.

    Returns ``{channel_id, channel_title, url, method, confidence, has_soundcloud}``
    on the first tier that resolves, else ``None`` (nothing found). ``has_soundcloud``
    accumulates across tiers so a channel found by search still carries a SoundCloud
    signal noted earlier.

    Errors are ISOLATED per tier: a Wikidata/MusicBrainz/search failure is logged and
    the cascade falls through to the next tier — this function never raises.
    """
    name = (name or "").strip()
    if not name:
        return None
    has_soundcloud = False

    # (a) Wikidata — official channel id, high confidence.
    try:
        wiki = await resolve_wikidata(
            wiki_client, name, sleep=sleep, user_agent=user_agent
        )
        has_soundcloud = has_soundcloud or wiki["has_soundcloud"]
        if wiki["channel_id"]:
            accept, title = await _accept_official_channel(
                yt_client, wiki["channel_id"], api_key, name=name
            )
            if accept:
                return {
                    "channel_id": wiki["channel_id"],
                    "channel_title": title,
                    "url": youtube_url_from_ref("channel_id", wiki["channel_id"]),
                    "method": "wikidata",
                    "confidence": "high",
                    "has_soundcloud": has_soundcloud,
                }
    except Exception as exc:  # per-tier isolation, fall through
        logger.warning(
            "resolve_artist_channel: wikidata failed for %r: %s", name, exc
        )

    # (b) MusicBrainz — official url-rel, high confidence.
    try:
        mb = await resolve_musicbrainz(
            mb_client, name, sleep=sleep, user_agent=user_agent
        )
        has_soundcloud = has_soundcloud or mb["has_soundcloud"]
        mb_cid = await _mb_ref_to_channel_id(yt_client, mb, api_key, name=name)
        if mb_cid:
            accept, title = await _accept_official_channel(
                yt_client, mb_cid, api_key, name=name
            )
            if accept:
                return {
                    "channel_id": mb_cid,
                    "channel_title": title,
                    "url": mb["channel_url"],
                    "method": "musicbrainz",
                    "confidence": "high",
                    "has_soundcloud": has_soundcloud,
                }
    except Exception as exc:  # per-tier isolation, fall through
        logger.warning(
            "resolve_artist_channel: musicbrainz failed for %r: %s", name, exc
        )

    # (c) Verified YouTube search — assisted fallback, NEEDS_VERIFY.
    if allow_search and api_key:
        try:
            items = await search_channels(
                yt_client, name, api_key, limit=search_limit
            )
            for item in items:
                cid = item.get("channel_id")
                title = item.get("title") or ""
                if not cid or not title:
                    continue
                if is_topic_channel(title):
                    continue
                if fold_match(name, title, fold_min_len):
                    return {
                        "channel_id": cid,
                        "channel_title": title,
                        "url": youtube_url_from_ref("channel_id", cid),
                        "method": "search",
                        "confidence": "NEEDS_VERIFY",
                        "has_soundcloud": has_soundcloud,
                    }
        except Exception as exc:  # per-tier isolation, no resolution
            logger.warning(
                "resolve_artist_channel: youtube search failed for %r: %s", name, exc
            )

    return None
