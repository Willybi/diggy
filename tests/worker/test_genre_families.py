"""Tests for the pure C16 genre-family table (workers/genre_families)."""
import os
import sys

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from workers import genre_families as gf  # noqa: E402

_EXPECTED_OPEN_FORMAT = {107, 105, 109, 108, 103, 106, 102, 101, 104}


def test_47_genres_mapped():
    assert len(gf.GENRE_FAMILY) == 47


def test_open_format_ids():
    assert gf.OPEN_FORMAT_GENRE_IDS == _EXPECTED_OPEN_FORMAT
    assert all(gf.GENRE_FAMILY[g] == gf.OTHER for g in _EXPECTED_OPEN_FORMAT)


def test_every_family_has_label_and_order():
    families = set(gf.GENRE_FAMILY.values())
    assert families <= set(gf.FAMILY_LABELS)
    assert families <= set(gf.FAMILY_ORDER)
    assert set(gf.FAMILY_ORDER) == set(gf.FAMILY_LABELS)
    assert len(gf.FAMILY_ORDER) == len(set(gf.FAMILY_ORDER))
    assert gf.FAMILY_ORDER[0] == gf.HOUSE and gf.FAMILY_ORDER[-1] == gf.OTHER
    assert gf.FAMILY_LABELS[gf.OTHER] == "Autre"


def test_family_counts():
    counts = {}
    for family in gf.GENRE_FAMILY.values():
        counts[family] = counts.get(family, 0) + 1
    assert counts == {
        "house": 15,
        "techno": 4,
        "trance": 3,
        "bass": 7,
        "hard": 2,
        "mainstage": 2,
        "electronica": 3,
        "dj_tools": 2,
        "other": 9,
    }


def test_family_for_genre():
    assert gf.family_for_genre(5) == "house"
    assert gf.family_for_genre("6") == "techno"
    assert gf.family_for_genre(2) == "hard"
    assert gf.family_for_genre(110) == "dj_tools"
    assert gf.family_for_genre(9999) is None
    assert gf.family_for_genre(None) is None
    assert gf.family_for_genre("abc") is None
    assert gf.family_for_genre(True) is None


def test_category_for_genre():
    assert gf.category_for_genre(107) == "open_format"
    assert gf.category_for_genre(5) == "electronic"
    assert gf.category_for_genre(16) == "electronic"
    assert gf.category_for_genre(9999) is None
    assert gf.category_for_genre(None) is None
