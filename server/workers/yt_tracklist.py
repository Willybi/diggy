"""Pure parser of YouTube set tracklists (C14.c).

No I/O, no session — the same acabit as ``workers.set_title_meta``, importable from
the worker, the API and the ops scripts alike (NO celery/redis/DB dependency).

YouTube sets are imported metadata-only (no tracklist). Many of them carry one in
plain text, either in the video DESCRIPTION (uploader) or in a viewer COMMENT
("03:12 Artist - Title" lines). This module turns such free text into structured
lines; the Deezer linking and the Celery task are built on top of it.

Building blocks:

- :func:`extract_tracklist` — the best tracklist of ONE text ("timed" or
  "numbered"), or nothing.
- :func:`find_best_tracklist` — description first, else the best comment.
- :func:`is_better` — "replace the stored tracklist?" (strictly more clean lines).
- :func:`candidate_pairs` — (artist, title) search pairs of a line, BOTH orders:
  community lists are often written "Title - Artist", so the parser never decides
  which side is the artist — the Deezer validator downstream does.

Ported from the C14.c gate prototype ``scripts/local/yt_tracklists/analyze.py``
(validated on a 200-video corpus) and hardened: timecode range check, timecode
ranges ("00:00 - 03:12 …"), separator chosen outside brackets, "???"/"ID" sides
carrying a comment, numbered blocks of plain sentences dropped.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime

# ── constants ────────────────────────────────────────────────────────────────

# A text is a tracklist only from this many lines on: below it, a handful of
# timecodes is a comment chatting about moments of the set ("the tune at 14:00").
MIN_TRACKLIST_LINES = 5

# Share of consecutive timecode pairs that must be non-decreasing for a "timed"
# list. Tolerates a few typos, rejects a list of track DURATIONS ("Title (6:10)").
TIMED_INCREASING_SHARE = 0.8

KIND_CLEAN = "clean"
KIND_ID = "id"
KIND_UNSPLIT = "unsplit"

ORIGIN_DESCRIPTION = "description"
ORIGIN_COMMENT = "comment"

MODE_TIMED = "timed"
MODE_NUMBERED = "numbered"

# ── data ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TracklistLine:
    """One parsed tracklist line.

    ``left``/``right`` are the two sides of the "-" / "–" / "—" separator, in the
    order written — NOT presumed artist/title (see :func:`candidate_pairs`).
    ``kind``: ``clean`` (two usable sides), ``id`` (legitimate but unidentified
    line: "ID - ID", "???", "unreleased" alone on a side…), ``unsplit`` (no usable
    separator: "Intro", "Hooked Up").
    """

    position: int
    timecode_ms: int | None
    left: str | None
    right: str | None
    raw: str
    kind: str


@dataclass(frozen=True)
class Tracklist:
    """A tracklist found for a video, with its provenance."""

    origin: str
    mode: str
    lines: tuple[TracklistLine, ...]
    published_at: datetime | None = None

    @property
    def clean_count(self):
        """Number of ``clean`` lines — the quality measure used to compare lists."""
        return sum(1 for line in self.lines if line.kind == KIND_CLEAN)


# ── line parsing ─────────────────────────────────────────────────────────────

# "m:ss", "mm:ss", "h:mm:ss" (groups: hours?, minutes, seconds).
_TC = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})"
# Timecode at the start of a line, optionally after a numbering and inside
# brackets: "12. [01:02:03] Artist - Title", "1:02:03 - Artist - Title", "(4:05) …".
_LEAD_TC_RE = re.compile(
    r"^\s*(?:\d{1,3}\s*[.)\-]\s*)?[\[(]?" + _TC + r"[\])]?\s*[-–—|:.)\]]*\s*(.*)$"
)
# The END of a timecode range right after the leading timecode: "00:00 - 03:12 …".
_RANGE_END_RE = re.compile(r"^[\[(]?" + _TC + r"[\])]?(?=\s|$)\s*[-–—|:.)\]]*\s*")
# Timecode at the end of a line: "Artist - Title 3:12", "Intro - 0:00".
_TRAIL_TC_RE = re.compile(r"^(.*?)\s*[-–—|(\[]*\s*" + _TC + r"[\])]?\s*$")
_NUMBERED_RE = re.compile(r"^\s*(\d{1,3})\s*[.)]\s+(.+)$")
_NUMBER_PREFIX_RE = re.compile(r"^\s*\d{1,3}\s*[.)]\s+")
# The separator between the two sides, spaced on at least one side so a
# hyphenated name ("Jay-Z", "T-Rex") is never split: "A - B", "A -B", "A- B".
_SPLIT_RE = re.compile(r"\s+[-–—]\s+|\s+[-–—](?=\S)|(?<=\S)[-–—]\s+")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
# Bullet / separator noise trimmed off both ends of a line or a side.
_NOISE_CHARS = " \t-–—|•·*▪►▶→>~"
_PAREN_GROUP_RE = re.compile(r"[\[(][^\[\]()]*[\])]")
# A side that is a placeholder for an unidentified track.
_ID_SIDE_RE = re.compile(
    r"^(?:(?:track\s*)?id|\?+|unknown|unreleased|tba|tbc|n/?a)$", re.IGNORECASE
)


def _tc_ms(hours, minutes, seconds):
    """Milliseconds of a timecode, or ``None`` when it is not a real timecode.

    Seconds (and minutes when hours are present) must be < 60: "3:75" is a
    ratio or a score, not a position in the set.
    """
    h, m, s = int(hours or 0), int(minutes), int(seconds)
    if s >= 60 or (hours is not None and m >= 60):
        return None
    return ((h * 60 + m) * 60 + s) * 1000


def _collapse(text):
    return " ".join(text.split())


def _clean_body(body):
    """Drop URLs and bullet noise, collapse whitespace — the displayable line."""
    return _collapse(_URL_RE.sub(" ", body)).strip(_NOISE_CHARS)


def _is_id_side(side):
    """True when a side means "unidentified": "ID", "???", "ID (UR)", "??? (lol)"."""
    core = _PAREN_GROUP_RE.sub(" ", side)
    core = _collapse(core).strip(_NOISE_CHARS + ".!,:;")
    if not core:
        return False
    return bool(_ID_SIDE_RE.match(core))


def _split_sides(body):
    """Split on the first separator OUTSIDE brackets, or ``None``.

    "Camera (feat. X) - Days (A - B Edit)" splits after "Camera (feat. X)". When
    every separator sits inside brackets, the first one is used (prototype rule).
    """
    matches = list(_SPLIT_RE.finditer(body))
    if not matches:
        return None
    chosen = matches[0]
    for match in matches:
        before = body[: match.start()]
        depth = before.count("(") + before.count("[") - before.count(")") - before.count("]")
        if depth <= 0:
            chosen = match
            break
    return body[: chosen.start()].strip(), body[chosen.end():].strip()


def _parse_body(body):
    """Parse the text part of a line into ``(left, right, raw, kind)`` or ``None``.

    ``None`` = nothing displayable (empty, or only emoji/punctuation).
    """
    raw = _clean_body(body)
    if not raw or not any(c.isalnum() or c == "?" for c in raw):
        return None
    sides = _split_sides(raw)
    if sides is not None:
        left, right = (s.strip(_NOISE_CHARS) for s in sides)
        if left and right:
            if _is_id_side(left) or _is_id_side(right):
                return left, right, raw, KIND_ID
            return left, right, raw, KIND_CLEAN
    if _is_id_side(raw):
        return None, None, raw, KIND_ID
    return None, None, raw, KIND_UNSPLIT


def _match_lead_timecode(line):
    """``(timecode_ms, body)`` for a line opening on a timecode, else ``None``."""
    m = _LEAD_TC_RE.match(line)
    if not m:
        return None
    tc = _tc_ms(m.group(1), m.group(2), m.group(3))
    if tc is None:
        return None
    body = m.group(4)
    range_end = _RANGE_END_RE.match(body)
    if range_end and _tc_ms(range_end.group(1), range_end.group(2), range_end.group(3)) is not None:
        body = body[range_end.end():]
    if not body.strip():
        return None
    return tc, body


def _match_trail_timecode(line):
    """``(timecode_ms, body)`` for a line closing on a timecode, else ``None``."""
    m = _TRAIL_TC_RE.match(line)
    if not m:
        return None
    body = _NUMBER_PREFIX_RE.sub("", m.group(1)).strip()
    if len(body) <= 3:
        return None
    tc = _tc_ms(m.group(2), m.group(3), m.group(4))
    if tc is None:
        return None
    return tc, body


def _numbered_blocks(numbered):
    """Split ``(number, parsed)`` items into blocks on a numbering restart.

    A description often holds an unrelated numbered list ("1. Come for the
    music…") next to the tracklist: they must not be merged.
    """
    blocks, current, prev = [], [], None
    for number, parsed in numbered:
        if prev is not None and number <= prev:
            blocks.append(current)
            current = []
        current.append(parsed)
        prev = number
    if current:
        blocks.append(current)
    return blocks


def _build_lines(items):
    """``[(timecode_ms, (left, right, raw, kind))]`` → positioned :class:`TracklistLine`s."""
    return [
        TracklistLine(
            position=i,
            timecode_ms=tc,
            left=left,
            right=right,
            raw=raw,
            kind=kind,
        )
        for i, (tc, (left, right, raw, kind)) in enumerate(items, start=1)
    ]


def extract_tracklist(text):
    """Return ``(lines, mode)`` for the best tracklist found in ``text``.

    - ``timed``: >= :data:`MIN_TRACKLIST_LINES` timecoded lines (timecode leading
      or trailing), non-decreasing for >= :data:`TIMED_INCREASING_SHARE` of the
      consecutive pairs;
    - else ``numbered``: the numbered lines, cut into blocks on a numbering
      restart; a block is kept when it has >= :data:`MIN_TRACKLIST_LINES` lines of
      which at least half carry a separator (clean or id) — a numbered list of
      plain sentences ("1. Come for the music.") is not a tracklist — and the
      kept blocks are concatenated in order (a multi-mix livestream lists one
      numbered block per mix);
    - else ``([], None)``.

    Blank lines and free text around the list are ignored.
    """
    timed, numbered = [], []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        hit = _match_lead_timecode(line) or _match_trail_timecode(line)
        if hit is not None:
            parsed = _parse_body(hit[1])
            if parsed is not None:
                timed.append((hit[0], parsed))
            continue
        m = _NUMBERED_RE.match(line)
        if m:
            parsed = _parse_body(m.group(2))
            if parsed is not None:
                numbered.append((int(m.group(1)), parsed))

    if len(timed) >= MIN_TRACKLIST_LINES:
        tcs = [tc for tc, _ in timed]
        increasing = sum(b >= a for a, b in zip(tcs, tcs[1:]))
        if increasing >= TIMED_INCREASING_SHARE * (len(tcs) - 1):
            return _build_lines(timed), MODE_TIMED

    kept = []
    for block in _numbered_blocks(numbered):
        if len(block) < MIN_TRACKLIST_LINES:
            continue
        split = sum(1 for p in block if p[3] != KIND_UNSPLIT)
        if 2 * split < len(block):
            continue
        kept.extend(block)
    if kept:
        return _build_lines([(None, p) for p in kept]), MODE_NUMBERED
    return [], None


# ── choosing the tracklist of a video ────────────────────────────────────────


def _parse_published_at(raw):
    """ISO 8601 string ("…Z" accepted) → ``datetime``, ``None`` if absent/invalid."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def find_best_tracklist(description, comments):
    """Best tracklist of a video, or ``None``.

    The description wins whenever it holds a tracklist (the uploader's word).
    Otherwise the comment with the most clean lines, then the most lines; on a
    full tie the first comment given is kept. A comment is a dict
    ``{"text", "published_at" (ISO 8601 str or None)}``.
    """
    lines, mode = extract_tracklist(description)
    if lines:
        return Tracklist(origin=ORIGIN_DESCRIPTION, mode=mode, lines=tuple(lines))

    best, best_key = None, None
    for comment in comments or []:
        lines, mode = extract_tracklist((comment or {}).get("text"))
        if not lines:
            continue
        candidate = Tracklist(
            origin=ORIGIN_COMMENT,
            mode=mode,
            lines=tuple(lines),
            published_at=_parse_published_at(comment.get("published_at")),
        )
        key = (candidate.clean_count, len(candidate.lines))
        if best_key is None or key > best_key:
            best, best_key = candidate, key
    return best


def is_better(candidate, current_clean_count):
    """True iff ``candidate`` has strictly more clean lines than the stored list.

    Never replace with an equal or worse version (stability: a re-run on the same
    data must not churn the stored tracklist).
    """
    return candidate.clean_count > current_clean_count


# ── search pairs ─────────────────────────────────────────────────────────────

# A bracketed group mentioning one of these is a VERSION ("[Paperdoll Flip]"),
# kept; any other final square-bracket group is a label/catalog id, dropped.
_VERSION_WORD_RE = re.compile(
    r"\b(?:re-?mix\w*|rmx|mix|edit|re-?edit|dub|rework|bootleg|vip|version|extended"
    r"|flip|mash-?up|refix|remaster(?:ed)?|instrumental|acapella|a\s*cappella)\b",
    re.IGNORECASE,
)
_FINAL_SQUARE_RE = re.compile(r"\s*\[([^\[\]]*)\]\s*$")
# Zero-width joiner + variation selectors left behind once emoji are removed.
_INVISIBLE = {"‍", "︎", "️"}


def _clean_search_side(side):
    """Clean one side of a line for a search query.

    Drops URLs, emoji, bullet noise, an uncertainty "?" and FINAL square-bracket
    label groups ("Else [POPCORN]" → "Else"); keeps version groups — both
    "(Black 8 Remix)" and "[… Remix]" — the Deezer validator is remix-aware.
    """
    text = _URL_RE.sub(" ", side or "")
    text = "".join(
        c for c in text if c not in _INVISIBLE and unicodedata.category(c) != "So"
    )
    text = _collapse(text)
    while True:
        m = _FINAL_SQUARE_RE.search(text)
        if not m or _VERSION_WORD_RE.search(m.group(1)):
            break
        text = text[: m.start()]
    return text.strip(_NOISE_CHARS + "?")


def candidate_pairs(line):
    """Search pairs ``[(artist, title) forward, (artist, title) reverse]`` of a line.

    Forward = ``(left, right)``, reverse = ``(right, left)``, each side cleaned by
    :func:`_clean_search_side`. ``[]`` for a non-``clean`` line, or when a side
    is empty once cleaned.
    """
    if line.kind != KIND_CLEAN:
        return []
    left = _clean_search_side(line.left)
    right = _clean_search_side(line.right)
    if not left or not right:
        return []
    return [(left, right), (right, left)]


# ── version guard (C14.c L2, correctif 1) ────────────────────────────────────
#
# Lives HERE (stdlib) and not in ``workers.yt_tracklist_match`` (which imports the
# enrichment searchers → redis/httpx/SQLAlchemy): the host-side ``regate`` of the
# local tool ``worker/yt_tracklist_backfill`` re-applies it offline on a stored
# ``matches.ndjson`` without the server dependencies. ``yt_tracklist_match``
# re-exports it.

# Words that make a bracketed group (or a trailing inline word) a VERSION marker.
_VERSION_WORDS = frozenset(
    {
        "remix",
        "remixed",
        "rmx",
        "edit",
        "reedit",
        "dub",
        "rework",
        "reworked",
        "bootleg",
        "vip",
        "flip",
        "refix",
        "mashup",
        "mash",
        "version",
        "acapella",
        "acappella",
        "cappella",
        "instrumental",
    }
)
# Words that do NOT change the recording for a DJ ("Extended Mix", "Radio Edit").
_NEUTRAL_WORDS = frozenset(
    {
        "original",
        "extended",
        "radio",
        "club",
        "main",
        "album",
        "full",
        "length",
        "short",
        "clean",
        "explicit",
        "intro",
        "long",
        "inch",
        "remastered",
        "remaster",
    }
)
# Glue words allowed in a neutral group alongside a neutral word.
_NEUTRAL_FILLER = frozenset({"mix", "edit", "version", "cut", "the"})
# Tokens never counted as a NAME inside a version marker.
_MARKER_STOP = frozenset(
    {"dj", "mc", "the", "a", "an", "of", "and", "x", "vs", "feat", "ft", "featuring", "mix", "with", "s", "up"}
)
_UNRELEASED_WORDS = frozenset({"ur", "unreleased"})

_GROUP_RE = re.compile(r"[(\[]([^()\[\]]*)[)\]]")
_DASH_SEGMENT_RE = re.compile(r"\s+[-–—]\s+")
_RE_PREFIX_RE = re.compile(r"\bre-(?=edit|mix|work)")
_APOSTROPHE_RE = re.compile(r"['’‘`´]")


def _fold_tokens(text):
    """Accent/case/punctuation-insensitive tokens ("I’m" and "Im" → im)."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = _APOSTROPHE_RE.sub("", text)
    text = _RE_PREFIX_RE.sub("re", text)  # "re-edit" → "reedit"
    return re.findall(r"[^\W_]+", text)


@dataclass(frozen=True)
class _TitleParts:
    base: tuple  # folded tokens of the title, every marker/group removed
    has_version: bool
    names: frozenset  # name tokens of the bracketed / dash version markers


def _marker_names(tokens):
    """Name tokens of a version marker ("DJ Ant Remix" → {ant}); years dropped."""
    return {
        t
        for t in tokens
        if t not in _VERSION_WORDS
        and t not in _NEUTRAL_WORDS
        and t not in _NEUTRAL_FILLER
        and t not in _MARKER_STOP
        and not t.isdigit()
    }


def _classify_group(tokens):
    """``"unreleased"`` / ``"neutral"`` / ``"version"`` / ``None`` for one group.

    An unreleased tag ("(UR)", "[Unreleased]") is neither a version nor part of
    the base: the group is simply ignored. A "<Name> Mix" group ("Nicolas Jaar Mix", "J Ribbon Extended Mix") is a
    version too: the remixer is named even without the word "remix".
    """
    toks = set(tokens)
    if not toks:
        return None
    if toks & _UNRELEASED_WORDS:
        return "unreleased"
    plain = {t for t in toks if not t.isdigit()}
    if plain <= _NEUTRAL_WORDS | _NEUTRAL_FILLER and plain & _NEUTRAL_WORDS:
        return "neutral"
    if toks & _VERSION_WORDS or ("mix" in toks and _marker_names(tokens)):
        return "version"
    return None


def _split_title(title):
    """Split a title into its folded base + version marker facts.

    Markers come from bracketed groups ("(Omiki Remix)"), from " - " segments
    after the first one (Deezer's "Strobe - Radio Edit") and from a trailing
    inline version word ("Long season MG Edit", "Flavours VIP", "Say Nothing Dub
    Mix"). Every bracketed / dash group is dropped from the base, version or not
    ("[Die Orakel]", "(Techno 1996)", "(feat. X)").
    """
    text = title or ""
    groups = []
    while True:
        found = _GROUP_RE.findall(text)
        if not found:
            break
        groups.extend(found)
        text = _GROUP_RE.sub(" ", text)
    segments = _DASH_SEGMENT_RE.split(text)
    text, groups = segments[0], groups + segments[1:]

    has_version, names = False, set()
    for group in groups:
        tokens = _fold_tokens(group)
        kind = _classify_group(tokens)
        if kind == "version":
            has_version = True
            names.update(_marker_names(tokens))

    base = _fold_tokens(text)
    # Inline neutral tail: "Depths Original Mix", "Strobe Radio Edit" — only when
    # it ends on a glue word, so a title merely ending in "Long"/"Radio" is kept.
    if len(base) > 1 and base[-1] in _NEUTRAL_FILLER - {"the"}:
        i = len(base)
        while i > 1 and base[i - 1] in _NEUTRAL_WORDS | _NEUTRAL_FILLER:
            i -= 1
        if any(t in _NEUTRAL_WORDS for t in base[i:]):
            base = base[:i]
    # Inline version tail: "MG Edit", "VIP", "Dub Mix". The name before the word
    # has no reliable boundary, so it stays in the base and an inline marker only
    # requires the hit to carry SOME version marker.
    tail = 2 if len(base) > 2 and base[-1] == "mix" else 1
    if len(base) > tail and base[-tail] in _VERSION_WORDS:
        has_version = True
        base = base[:-tail]
    # An inline "unreleased" tag is not part of the title.
    base = [t for t in base if t != "unreleased"]
    return _TitleParts(tuple(base), has_version, frozenset(names))


def _contains_run(longer, shorter):
    """True when ``shorter`` is a contiguous token run of ``longer``."""
    n = len(shorter)
    return any(longer[i : i + n] == shorter for i in range(len(longer) - n + 1))


def version_compatible(line_title, matched_title):
    """Is the platform hit the same VERSION the tracklist line asks for?

    The searchers validate the title loosely (Beatport by substring on ``name``
    alone, ignoring ``mix_name``), so a validated hit can be the wrong version —
    "Aria (Omiki Remix)" linked to "Aria (Extended Mix)" — or another track's
    remix. ``line_title`` = the TITLE side of the retained search pair;
    ``matched_title`` = the hit's full title (Deezer ``title``, Beatport
    "name (mix_name)"). Rules:

    - folded base titles equal, or one a contiguous token run of the other
      ("Madman" vs "Frauds (Mall Grab Remix)" → False);
    - neutral groups (Original/Extended/Radio/Club/Main/Album… Mix, Intro) are
      not versions: same recording for a DJ;
    - a line WITHOUT a version marker → the hit must not carry one either. An
      unreleased tag ("(UR)", "unreleased") does not change that: an unreleased
      track with no version linked to the same title with no version is the SAME
      track, released after the set → accepted ("Marathon (UR)" ~ "Marathon
      (Original Mix)"). An unreleased EDIT/remix still needs a version on the hit
      ("Long season MG Edit (UR)" vs the original → False, rule below);
    - a line WITH a marker → the hit must carry one; when the line's bracketed
      marker names someone ("Omiki Remix"), one name token in common with the
      hit's marker ("Ant Remix" ~ "DJ Ant Remix").
    """
    line = _split_title(line_title)
    hit = _split_title(matched_title)
    if not line.base or not hit.base:
        return False
    if not (_contains_run(line.base, hit.base) or _contains_run(hit.base, line.base)):
        return False
    if not line.has_version:
        return not hit.has_version
    if not hit.has_version:
        return False
    return not line.names or bool(line.names & hit.names)
