"""Diggy genre families over the Beatport genre taxonomy (C16, lot 2) — PURE.

Why families: C16 makes the Beatport taxonomy the reference for a track's
canonical genre (47 genres, ~139 sub-genres). That is too fine for display and
filtering, so Diggy groups the Beatport genres into a handful of FAMILIES
(decision C16 D4), modelled on Beatport's own grouping: House, Techno, Trance,
Bass, Hard, Mainstage / Dance, Electronica / Chill, DJ tools — plus « Autre »,
which holds exactly the Beatport « Open Format » genres (pop, hip-hop, rock…).
That split is also the genre ``category``: ``open_format`` for the « Autre »
family, ``electronic`` for every other known genre.

Keyed by Beatport genre ID, never by name: Beatport renames genres (e.g. the
« Techno (Peak Time / Driving) » split) and sub-genre names are not unique, so
a name key would silently drop or mis-file a genre. A sub-genre inherits the
family and category of its parent genre — that inheritance is applied by the
seed script (``scripts/seed_genre_taxonomy.py``), not here.

An id missing from :data:`GENRE_FAMILY` means Beatport added a genre since this
table was written: the helpers return None and the seed script reports it so
the table can be completed. Stdlib only, no I/O.
"""

HOUSE = "house"
TECHNO = "techno"
TRANCE = "trance"
BASS = "bass"
HARD = "hard"
MAINSTAGE = "mainstage"
ELECTRONICA = "electronica"
DJ_TOOLS = "dj_tools"
OTHER = "other"

# Display order of the families (filters, admin).
FAMILY_ORDER = (
    HOUSE,
    TECHNO,
    TRANCE,
    BASS,
    HARD,
    MAINSTAGE,
    ELECTRONICA,
    DJ_TOOLS,
    OTHER,
)

# French display labels (UI text is French).
FAMILY_LABELS = {
    HOUSE: "House",
    TECHNO: "Techno",
    TRANCE: "Trance",
    BASS: "Bass",
    HARD: "Hard",
    MAINSTAGE: "Mainstage / Dance",
    ELECTRONICA: "Electronica / Chill",
    DJ_TOOLS: "Outils DJ",
    OTHER: "Autre",
}

CATEGORY_ELECTRONIC = "electronic"
CATEGORY_OPEN_FORMAT = "open_format"

# Beatport genre id → Diggy family. The comment is the Beatport name at the
# time of writing (documentation only — the id is the key).
GENRE_FAMILY = {
    # House
    5: HOUSE,  # House
    11: HOUSE,  # Tech House
    12: HOUSE,  # Deep House
    89: HOUSE,  # Afro House
    93: HOUSE,  # Organic House
    15: HOUSE,  # Progressive House
    91: HOUSE,  # Bass House
    97: HOUSE,  # Jackin House
    81: HOUSE,  # Funky House
    50: HOUSE,  # Nu Disco / Disco
    37: HOUSE,  # Indie Dance
    14: HOUSE,  # Minimal / Deep Tech
    112: HOUSE,  # Indie Tech
    98: HOUSE,  # Amapiano
    111: HOUSE,  # Latin Electronic
    # Techno
    6: TECHNO,  # Techno (Peak Time / Driving)
    92: TECHNO,  # Techno (Raw / Deep / Hypnotic)
    90: TECHNO,  # Melodic House & Techno
    94: TECHNO,  # Electro (Classic / Detroit / Modern)
    # Trance
    7: TRANCE,  # Trance (Main Floor)
    99: TRANCE,  # Trance (Raw / Deep / Hypnotic)
    13: TRANCE,  # Psy-Trance
    # Bass
    1: BASS,  # Drum & Bass
    18: BASS,  # Dubstep
    95: BASS,  # 140 / Deep Dubstep / Grime
    86: BASS,  # UK Garage / Bassline
    9: BASS,  # Breaks / Breakbeat / UK Bass
    85: BASS,  # Bass / Club
    38: BASS,  # Trap / Future Bass
    # Hard
    8: HARD,  # Hard Dance / Hardcore / Neo Rave
    2: HARD,  # Hard Techno
    # Mainstage / Dance
    96: MAINSTAGE,  # Mainstage
    39: MAINSTAGE,  # Dance / Pop
    # Electronica / Chill
    3: ELECTRONICA,  # Electronica
    63: ELECTRONICA,  # Downtempo
    100: ELECTRONICA,  # Ambient / Experimental
    # DJ tools
    16: DJ_TOOLS,  # DJ Tools / Acapellas
    110: DJ_TOOLS,  # DJ Edits
    # Autre = Beatport « Open Format »
    107: OTHER,  # Pop
    105: OTHER,  # Hip-Hop
    109: OTHER,  # Rock
    108: OTHER,  # R&B
    103: OTHER,  # Caribbean
    106: OTHER,  # Latin
    102: OTHER,  # African
    101: OTHER,  # Brazilian Funk
    104: OTHER,  # Country
}

# The Beatport « Open Format » genres = the « Autre » family.
OPEN_FORMAT_GENRE_IDS = frozenset(
    gid for gid, family in GENRE_FAMILY.items() if family == OTHER
)


def _as_id(beatport_genre_id):
    """The id as an int, or None when it is not an integer-like value."""
    if isinstance(beatport_genre_id, bool):
        return None
    try:
        return int(beatport_genre_id)
    except (TypeError, ValueError):
        return None


def family_for_genre(beatport_genre_id) -> str | None:
    """Diggy family of a Beatport genre id, None when the id is unknown."""
    gid = _as_id(beatport_genre_id)
    return GENRE_FAMILY.get(gid) if gid is not None else None


def category_for_genre(beatport_genre_id) -> str | None:
    """``open_format`` / ``electronic`` for a known genre id, None when unknown."""
    gid = _as_id(beatport_genre_id)
    if gid is None or gid not in GENRE_FAMILY:
        return None
    return CATEGORY_OPEN_FORMAT if gid in OPEN_FORMAT_GENRE_IDS else CATEGORY_ELECTRONIC
