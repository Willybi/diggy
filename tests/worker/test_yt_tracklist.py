"""Tests for the pure YouTube tracklist parser (workers/yt_tracklist, C14.c L1).

Pure functions, no I/O — imported directly (same sys.path pattern as
test_set_title_meta.py). Most texts below are REAL excerpts of the C14.c gate
corpus (YouTube descriptions / viewer comments), copied verbatim — the corpus
file itself is not versioned and is never read here. The REJECTION cases (chat
comments, durations, a numbered list of sentences, a "10:90" chapter) matter as
much as the nominal ones: a false tracklist would feed wrong links downstream.
"""
import datetime
import os
import sys

import pytest

# Make the workers package importable (same pattern as test_set_title_meta.py).
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from workers.yt_tracklist import (  # noqa: E402
    MIN_TRACKLIST_LINES,
    Tracklist,
    TracklistLine,
    candidate_pairs,
    extract_tracklist,
    find_best_tracklist,
    is_better,
    version_compatible,
)

# ── real corpus excerpts ─────────────────────────────────────────────────────

# Description, timed "h:mm:ss", separator glued on one side ("Afroloco- Baile"),
# surrounded by free text, URLs and emoji.
DESC_TIMED_AFRO = """STEVE ANDREAS PRESENTS: Afro/Tech House DJ Mix #04 Sunset at Mangel Halto ARUBA

Turn up the volume, vibe out, and let the music take you away! 🔥

Follow me on:
Spotify:
https://open.spotify.com/artist/5cgrJ6S2UcstdytAs5PQz6?si=gQykVubkREG70WCV_YingA

⚠️ DISCLAIMER ⚠️
➡️ We do NOT own the rights for the songs used in the videos.

🎵 TRACK LIST:

0:00:00 Afroloco- Baile
0:01:51 Albert Delgado & Carlos Castro - Bakiri
0:03:56 Tony Touch - Apaga la Luz (Pablo Fierro Raw Mix)
0:05:43 DJ Jarell - Havanero
0:07:30 Sergio Rubio - La Parranda
0:09:01 Sam Hidd - Kiwake (Extended Mix)
"""

# Comment, bracketed timecodes, labels in final square brackets, "ID - ID" lines.
COMMENT_TIMED_LABELS = """TRACKLIST FOR ONE OF MY FAV SETS EVER:
[04:00] Sally C - Let's Get This [BIG SALDO'S CHUNKERS]
[08:00] Paul Cut - Else [POPCORN]
[10:45] The Magi - C'mon Clap Your Hands [GUIDANCE]
[15:00] ID - ID
[20:15] Kenny Dope pres. The Bucketheads - The Bomb! (These Sounds Fall Into My Mind) [HENRY STREET]
[22:00] Mike 303 - Wonder Girls [CLUBSTAR]
[24:40] Dred Stock - Pump (Dress It) (Rah Freeze Mix) [DEFECTED]
[44:00] Kerri Chandler - What Is 6:23 [NITE GROOVES]
[1:04:50] Hardrive 2000 - Chacha Muchacha [STRICTLY RHYTHM]
"""

# Description, numbered "01." list without timecodes, URLs around.
DESC_NUMBERED_DRUMCODE = """This week on Drumcode Radio we have a studio mix from Sam Paganini recorded in Treviso, Italy

Tracklist:
01. Oliver Way - Rubber Band
02. Sam Paganini - Feeling In The Air
03. Melvin Spix - The Stab
04. Hujus - Catalyst
05. Ramon Tapia - Saturated Mind
06. Sam Paganini - Roll
07. Khas - One After The Other

Subscribe: https://bit.ly/SubscribeDrumcode
Website: https://drumcode.se
"""

# Description: an unrelated numbered list (a manifesto) next to a timed list
# written "Title - Artist".
DESC_TITLE_ARTIST = """Book Club Meeting #11: SZNL play a groovy mix of tech and house at our Halloween party in New York City.

The Librarian's Manifesto
1. Come for the music.
2. Be open to unfamiliar music and sounds.
3. Respect one another.
4. Face each other instead of the DJ.
5. No phones allowed on the dance floor.
6. Dress to express yourself.
7. Dance your heart out.

Get Book Club Merch: https://bookclubstore.com/

00:00 Amplia - ANOTR
02:51 The Crime - Jeff the Fool
04:25 Saving Up - Dom Dolla
07:41 French Kiss - L.P. Rhythm
11:40 Disco Rocker - Murphy’s Law
"""

# Comment, "m:ss - Artist - Title" with unidentified "??" lines.
COMMENT_TIMED_UNKNOWN = """Incomplete Tracklist:

0:00 - Jonas Kopp - Code of Evolution
3:00 - Playmo - My Darknes
4:40 - Linear System - Hyacinthus
7:15 - Klint - K9
20:20 - ??
23:50 -  Krissfa - Sonic Surge
26:43 - ??
"""

# Comment, numbered "01. 0:00 |" prefix before the timecode.
COMMENT_NUMBERED_TIMECODE = """TRACKLIST :
01. 0:00 | David Guetta & MORTEN - Shock The System
02. 03:53 | MORTEN - Culture
03. 06:15 | MORTEN & David Guetta ft. Fedde Le Grand - Night In Detroit
04. 09:04 | David Guetta & MORTEN ft. Lanie Gardner - Dreams  PARLOPHONE (WARNER MUSIC)
05. 12:10 | The Weeknd & Playboi Carti - Timeless (MORTEN Remix) XO (REPUBLIC)
"""

# Comment, timecode at the END of the line (livestream chapters).
COMMENT_TRAILING_TC = """Timestamps for the whole livestream:
Intro - 0:00
1. "Trance Is Not Cool Anymore" Final Mix - 1:01:40
2. "Mix x RinseFM" - 2:02:40
3. "Bleep #100 Anniversary Mix" - 2:42:41
4. "Mix Struma+Iodine" - 3:39:06
End - 9:47:15
"""

# Comment, timecode RANGES "start-end - Title".
COMMENT_TC_RANGES = """Timestamps:

0:11-5:15 - Stella Maris
5:15-9:30 - Snowball
9:30-16:13 - Memory Gospel
16:13-20:45 - The Broken Places
20:45-27:30 - Separation
"""

# Comment, community list with "???" lines carrying a remark.
COMMENT_QUESTION_MARKS = """[ [ Tracklist ] ]
00:01 Decoy - Your Eyes
05:09 Silicon - G.I.T.M.
08:32 Exzakt - Sleeping With The Enemy
23:16 ??? (Dope track but don't know)
27:07 O-Wells - Park Jit [Die Orakel]
30:00 DJ Godfather featuring Parkhouse - Jit Or Die
"""

# Comment, trailing DURATIONS (not positions in the set) — non-increasing.
COMMENT_DURATIONS = """Joline Scheffler - Anisoptera (Franz Jäger Remix)(6:10)
Van Sorgen - Tanker(6:59)
Anml Mthr - Silent Void(5:47)
Volster - EXPOSITION L (Linear System Remix)(4:02)
Mac Declos - The Ritual(7:21)
Metapattern - Sel(3:15)
Ribé & Roll Dann - Tregua(6:40)
"""

# Comments that only chat about moments of the set.
COMMENT_CHAT = """Gonna need a tracklist pleaaaaase
ID - 30:00

39:50"""

# Description chapters with an impossible "10:90" timecode → only 4 timecodes.
DESC_CHAPTERS = """In this episode of MOVING DIFFERENTLY, I take you with us on the journey.

DON’T WAKE ME UP OUT NOW: https://jameshype.lnk.to/DWMU

0:00 - Intro
1:40 - La Nouba, Cyprus
7:25 - Kesslehaus, Germany
10:90 - Kiesgrube, Germany
17:42 - Hï Ibiza
"""


def _sides(lines):
    return [(line.left, line.right) for line in lines]


# ── extract_tracklist: nominal ───────────────────────────────────────────────


class TestExtractTimed:
    def test_description_timed_with_glued_separator(self):
        lines, mode = extract_tracklist(DESC_TIMED_AFRO)
        assert mode == "timed"
        assert len(lines) == 6
        assert [line.position for line in lines] == [1, 2, 3, 4, 5, 6]
        assert lines[0] == TracklistLine(
            position=1,
            timecode_ms=0,
            left="Afroloco",
            right="Baile",
            raw="Afroloco- Baile",
            kind="clean",
        )
        assert lines[1].timecode_ms == (1 * 60 + 51) * 1000
        assert lines[2].right == "Apaga la Luz (Pablo Fierro Raw Mix)"
        assert all(line.kind == "clean" for line in lines)

    def test_comment_bracketed_timecodes_and_id_lines(self):
        lines, mode = extract_tracklist(COMMENT_TIMED_LABELS)
        assert mode == "timed"
        assert len(lines) == 9
        assert lines[0].timecode_ms == 4 * 60 * 1000
        assert lines[-1].timecode_ms == (1 * 3600 + 4 * 60 + 50) * 1000
        assert lines[3].kind == "id"
        assert (lines[3].left, lines[3].right) == ("ID", "ID")
        # a timecode-looking token INSIDE a title is not mistaken for one
        assert lines[7].right == "What Is 6:23 [NITE GROOVES]"
        assert lines[1].raw == "Paul Cut - Else [POPCORN]"

    def test_dash_after_timecode_and_unknown_lines(self):
        lines, mode = extract_tracklist(COMMENT_TIMED_UNKNOWN)
        assert mode == "timed"
        assert _sides(lines)[0] == ("Jonas Kopp", "Code of Evolution")
        assert [line.kind for line in lines] == [
            "clean", "clean", "clean", "clean", "id", "clean", "id",
        ]
        assert lines[4].raw == "??"
        assert (lines[4].left, lines[4].right) == (None, None)

    def test_numbering_before_timecode(self):
        lines, mode = extract_tracklist(COMMENT_NUMBERED_TIMECODE)
        assert mode == "timed"
        assert lines[1].timecode_ms == (3 * 60 + 53) * 1000
        assert (lines[1].left, lines[1].right) == ("MORTEN", "Culture")

    def test_trailing_timecode(self):
        lines, mode = extract_tracklist(COMMENT_TRAILING_TC)
        assert mode == "timed"
        assert lines[0].raw == "Intro"
        assert lines[0].kind == "unsplit"
        assert lines[1].raw == '"Trance Is Not Cool Anymore" Final Mix'
        assert lines[1].timecode_ms == (1 * 3600 + 1 * 60 + 40) * 1000
        # a trailing-timecode body of <= 3 chars ("End") is too short to trust
        assert lines[-1].raw == '"Mix Struma+Iodine"'
        assert len(lines) == 5

    def test_timecode_range_keeps_only_the_title(self):
        lines, mode = extract_tracklist(COMMENT_TC_RANGES)
        assert mode == "timed"
        assert [line.raw for line in lines] == [
            "Stella Maris", "Snowball", "Memory Gospel", "The Broken Places", "Separation",
        ]
        assert lines[2].timecode_ms == (9 * 60 + 30) * 1000
        assert all(line.kind == "unsplit" for line in lines)

    def test_question_marks_with_remark_are_id(self):
        lines, _ = extract_tracklist(COMMENT_QUESTION_MARKS)
        unknown = lines[3]
        assert unknown.kind == "id"
        assert unknown.raw == "??? (Dope track but don't know)"
        # "O-Wells" is a hyphenated name, not a separator
        assert (lines[4].left, lines[4].right) == ("O-Wells", "Park Jit [Die Orakel]")

    def test_synthetic_number_and_bracketed_hms(self):
        text = "\n".join(
            f"{i}. [0{i}:02:03] Artist {i} - Title {i}" for i in range(1, 6)
        )
        lines, mode = extract_tracklist(text)
        assert mode == "timed"
        assert lines[0].timecode_ms == (1 * 3600 + 2 * 60 + 3) * 1000
        assert (lines[4].left, lines[4].right) == ("Artist 5", "Title 5")

    def test_parenthesised_mm_ss(self):
        text = "\n".join(f"({i:02d}:30) Artist {i} – Title {i}" for i in range(5))
        lines, mode = extract_tracklist(text)
        assert mode == "timed"
        assert lines[3].timecode_ms == (3 * 60 + 30) * 1000
        assert lines[3].left == "Artist 3"

    def test_url_does_not_break_a_line(self):
        text = "\n".join(
            f"{i}:00 Artist {i} - Title {i} https://example.com/t/{i}" for i in range(5)
        )
        lines, mode = extract_tracklist(text)
        assert mode == "timed"
        assert all(line.kind == "clean" for line in lines)
        assert lines[2].raw == "Artist 2 - Title 2"

    def test_emoji_tolerated(self):
        text = "\n".join(f"{i}:00 🔥 Artist {i} — Title {i} 🎉" for i in range(5))
        lines, mode = extract_tracklist(text)
        assert mode == "timed"
        assert lines[0].kind == "clean"
        assert lines[0].left == "🔥 Artist 0"


class TestExtractNumbered:
    def test_description_numbered(self):
        lines, mode = extract_tracklist(DESC_NUMBERED_DRUMCODE)
        assert mode == "numbered"
        assert len(lines) == 7
        assert all(line.timecode_ms is None for line in lines)
        assert lines[0] == TracklistLine(
            position=1,
            timecode_ms=None,
            left="Oliver Way",
            right="Rubber Band",
            raw="Oliver Way - Rubber Band",
            kind="clean",
        )

    def test_numbered_list_of_sentences_is_not_a_tracklist(self):
        manifesto = DESC_TITLE_ARTIST.split("Get Book Club Merch")[0]
        assert extract_tracklist(manifesto) == ([], None)

    def test_numbered_blocks_restarting_are_concatenated(self):
        block = "\n".join(f"{i}. Artist {i} - Title {i}" for i in range(1, 6))
        lines, mode = extract_tracklist(block + "\n\n" + block)
        assert mode == "numbered"
        assert len(lines) == 10
        assert [line.position for line in lines] == list(range(1, 11))

    def test_too_few_numbered_lines(self):
        text = "\n".join(f"{i}. Artist - Title" for i in range(1, MIN_TRACKLIST_LINES))
        assert extract_tracklist(text) == ([], None)


class TestExtractRejections:
    def test_title_artist_order_is_kept_as_written(self):
        # the manifesto block is dropped, the timed list wins as written
        lines, mode = extract_tracklist(DESC_TITLE_ARTIST)
        assert mode == "timed"
        assert len(lines) == 5
        assert _sides(lines)[2] == ("Saving Up", "Dom Dolla")

    def test_no_tracklist(self):
        assert extract_tracklist(COMMENT_CHAT) == ([], None)
        assert extract_tracklist("Great set, great DJ and great crowd") == ([], None)
        assert extract_tracklist("") == ([], None)
        assert extract_tracklist(None) == ([], None)

    def test_non_increasing_timecodes_rejected(self):
        assert extract_tracklist(COMMENT_DURATIONS) == ([], None)

    def test_impossible_timecode_is_not_a_timecode(self):
        # "10:90" is rejected → 4 chapters only, under the threshold
        assert extract_tracklist(DESC_CHAPTERS) == ([], None)

    def test_too_few_timed_lines(self):
        text = "\n".join(f"{i}:00 Artist - Title" for i in range(MIN_TRACKLIST_LINES - 1))
        assert extract_tracklist(text) == ([], None)

    def test_emoji_only_lines_ignored(self):
        text = "\n".join(f"{i}:00 ❤❤❤" for i in range(8))
        assert extract_tracklist(text) == ([], None)


# ── find_best_tracklist ──────────────────────────────────────────────────────


class TestFindBestTracklist:
    def test_description_wins(self):
        comments = [{"text": COMMENT_TIMED_LABELS, "published_at": "2024-03-14T02:06:57Z"}]
        tl = find_best_tracklist(DESC_NUMBERED_DRUMCODE, comments)
        assert tl.origin == "description"
        assert tl.mode == "numbered"
        assert tl.published_at is None
        assert isinstance(tl.lines, tuple)
        assert tl.clean_count == 7

    def test_falls_back_to_best_comment(self):
        comments = [
            {"text": COMMENT_CHAT, "published_at": "2023-12-22T07:49:53Z"},
            {"text": COMMENT_TIMED_UNKNOWN, "published_at": "2025-09-05T12:35:34Z"},
            {"text": COMMENT_TIMED_LABELS, "published_at": "2024-03-14T02:06:57Z"},
        ]
        tl = find_best_tracklist("No tracklist here, enjoy!", comments)
        assert tl.origin == "comment"
        assert tl.mode == "timed"
        assert tl.clean_count == 8  # LABELS (8 clean) beats UNKNOWN (5 clean)
        assert tl.published_at == datetime.datetime(
            2024, 3, 14, 2, 6, 57, tzinfo=datetime.timezone.utc
        )

    def test_clean_count_beats_line_count(self):
        many_ids = "\n".join(f"{i}:00 ID - ID" for i in range(10))
        fewer_clean = "\n".join(f"{i}:00 Artist {i} - Title {i}" for i in range(6))
        comments = [{"text": many_ids}, {"text": fewer_clean, "published_at": None}]
        tl = find_best_tracklist(None, comments)
        assert tl.clean_count == 6
        assert len(tl.lines) == 6
        assert tl.published_at is None

    def test_tie_on_clean_count_goes_to_more_lines(self):
        base = [f"{i}:00 Artist {i} - Title {i}" for i in range(5)]
        short = "\n".join(base)
        longer = "\n".join(base + ["9:00 ID - ID"])
        tl = find_best_tracklist("", [{"text": short}, {"text": longer}])
        assert len(tl.lines) == 6

    def test_invalid_published_at_is_none(self):
        tl = find_best_tracklist("", [{"text": DESC_NUMBERED_DRUMCODE, "published_at": "hier"}])
        assert tl.published_at is None

    def test_nothing_found(self):
        assert find_best_tracklist(None, []) is None
        assert find_best_tracklist("Hi", [{"text": COMMENT_CHAT}]) is None
        assert find_best_tracklist(None, None) is None


# ── is_better ────────────────────────────────────────────────────────────────


class TestIsBetter:
    @pytest.fixture
    def candidate(self):
        lines, mode = extract_tracklist(COMMENT_TIMED_LABELS)
        return Tracklist(origin="comment", mode=mode, lines=tuple(lines))

    def test_equal_is_not_better(self, candidate):
        assert candidate.clean_count == 8
        assert is_better(candidate, 8) is False

    def test_worse_is_not_better(self, candidate):
        assert is_better(candidate, 9) is False

    def test_strictly_more_is_better(self, candidate):
        assert is_better(candidate, 7) is True
        assert is_better(candidate, 0) is True


# ── candidate_pairs ──────────────────────────────────────────────────────────


def _clean_line(left, right):
    return TracklistLine(
        position=1, timecode_ms=None, left=left, right=right,
        raw=f"{left} - {right}", kind="clean",
    )


class TestCandidatePairs:
    def test_forward_then_reverse(self):
        lines, _ = extract_tracklist(DESC_TITLE_ARTIST)
        assert candidate_pairs(lines[2]) == [
            ("Saving Up", "Dom Dolla"),
            ("Dom Dolla", "Saving Up"),
        ]

    def test_label_in_final_square_brackets_dropped(self):
        lines, _ = extract_tracklist(COMMENT_TIMED_LABELS)
        assert candidate_pairs(lines[1])[0] == ("Paul Cut", "Else")
        assert candidate_pairs(lines[0])[0] == ("Sally C", "Let's Get This")

    def test_version_parentheses_kept_label_dropped(self):
        lines, _ = extract_tracklist(COMMENT_TIMED_LABELS)
        assert candidate_pairs(lines[6])[0] == (
            "Dred Stock",
            "Pump (Dress It) (Rah Freeze Mix)",
        )

    def test_version_square_brackets_kept(self):
        pairs = candidate_pairs(_clean_line("Run The Blank Heart", "Sleigh Bells [Paperdoll Flip]"))
        assert pairs[0] == ("Run The Blank Heart", "Sleigh Bells [Paperdoll Flip]")
        pairs = candidate_pairs(_clean_line("Artist", "Title (Black 8 Remix) [LABEL]"))
        assert pairs[0] == ("Artist", "Title (Black 8 Remix)")

    def test_url_emoji_and_uncertainty_removed(self):
        pairs = candidate_pairs(
            _clean_line("🔥 Bryan Zentz", "Empraxa (Original Mix)? https://x.y/z")
        )
        assert pairs[0] == ("Bryan Zentz", "Empraxa (Original Mix)")

    def test_non_clean_lines_give_nothing(self):
        lines, _ = extract_tracklist(COMMENT_TIMED_LABELS)
        assert lines[3].kind == "id"
        assert candidate_pairs(lines[3]) == []
        unsplit, _ = extract_tracklist(COMMENT_TC_RANGES)
        assert candidate_pairs(unsplit[0]) == []

    def test_side_empty_after_cleaning_gives_nothing(self):
        assert candidate_pairs(_clean_line("Artist", "[LABEL]")) == []


# ── version_compatible (C14.c L2, correctif 1) ───────────────────────────────
# Real pairs of the gate run (line TITLE side → platform hit full title).


@pytest.mark.parametrize(
    "line_title, matched_title",
    [
        # wrong version: the line asks for a named remix, the hit is the original
        ("Aria (Omiki Remix)", "Aria (Extended Mix)"),
        ("Let Me Love You (Zedd Remix)", "Let Me Love You (Original Mix)"),
        # an unreleased EDIT is not the released original (inline edit marker)
        ("Long season MG Edit (UR)", "Long Season (Original Mix)"),
        # another track altogether (base titles differ)
        ("Madman", "Frauds (Mall Grab Remix) (Original Mix)"),
        ("Love Yourself", "You (Original Mix)"),
        # plain line → a remix is another recording
        ("Consciousness", "Consciousness (Genix Extended Remix - Cosmic Gate Edit)"),
        ("Giv Me Luv", "Giv Me Luv (Jerome Isma-Ae Remix)"),
        # both remixes, but by different people
        ("Heaven Scent (Above & Beyond Remix)", "Heaven Scent (Marsh Remix)"),
        ("Habits (Stay High) (Bessey Remix)", "Habits (Stay High) (The Chainsmokers Extended Mix)"),
        # a remix asked, no version on the hit ("Dub Mix" is a version)
        ("Say Nothing (Dub Mix) (UR)", "Say Nothing (Original Mix)"),
        ("Without Me (Acappella)", "Without Me (Original Mix)"),
    ],
)
def test_version_compatible_rejects(line_title, matched_title):
    assert version_compatible(line_title, matched_title) is False


@pytest.mark.parametrize(
    "line_title, matched_title",
    [
        ("Demolition", "Demolition (Extended Mix)"),
        ("Tysha (DJ Dextro Remix)", "Tysha (DJ Dextro Remix)"),
        ("Je T'aime", "Je t'aime (Original Mix)"),
        ("Spirit Wave", "Spirit Wave"),
        # unreleased at set time, released since: same track (correctif 2)
        ("Marathon (UR)", "Marathon (Original Mix)"),
        ("Winter (UR)", "Winter (Original Mix)"),
        ("Make me wanna (unreleased)", "Make Me Wanna (Original Mix)"),
        # curly vs straight apostrophe (Deezer lower-cases some titles)
        ("I’m Still Jenny from the Block", "im still jenny from the block"),
        # name token shared, spelling differs ("DJ" is not a name)
        ("Hydraulix 13.1 B (Ant Remix)", "Hydraulix 13.1 B (DJ Ant Remix)"),
        # "<Name> Mix" is a version naming the same remixer
        ("Owe Me (Nicolas Jaar Remix)", "Owe Me (Nicolas Jaar Mix)"),
        ("20ms (Cristoph Remix)", "20ms (Cristoph Extended Mix)"),
        # inline marker → any version on the hit
        ("Flavours VIP", "Flavours (VIP)"),
        # neutral variants: Deezer dash segment, long / 12 inch / remastered
        ("Strobe", "Strobe - Radio Edit"),
        ("Inkas", "Inkas (Long Version)"),
        ("Train Of Thought", "Train Of Thought (12 Inch Mix)"),
        ("Depths (Original Mix)", "Depths (Original Mix)"),
        # non-version groups (label, year, catalogue) are ignored
        ("Park Jit [Die Orakel]", "Park Jit (Original Mix)"),
        ("The Crush (Techno 1996)", "The Crush (Original Mix)"),
        # one base title contained in the other
        ("Arcana 17 I", "Arcana 17 (Original Mix)"),
    ],
)
def test_version_compatible_accepts(line_title, matched_title):
    assert version_compatible(line_title, matched_title) is True


def test_version_compatible_empty_titles():
    assert version_compatible("", "Spirit Wave") is False
    assert version_compatible("Spirit Wave", "") is False
