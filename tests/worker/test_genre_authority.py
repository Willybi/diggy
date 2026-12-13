"""Tests for the canonical-genre authority rule (workers/genre_authority, C16 L1)."""

import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from workers.genre_authority import (  # noqa: E402
    SOURCE_RANK,
    apply_genre,
    can_write,
    genre_precedence,
)

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
EARLIER = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _entry(**fields):
    base = dict(
        genre_id=None,
        sub_genre_id=None,
        genre_family=None,
        genre_detail=None,
        genre_source=None,
        genre_confidence=None,
        genre_forced=False,
        genre_set_at=None,
    )
    base.update(fields)
    return SimpleNamespace(**base)


def _apply(entry, source, *, genre_id=5, confidence=0.7, forced=False, now=NOW):
    return apply_genre(
        entry,
        source=source,
        genre_id=genre_id,
        sub_genre_id=None,
        family="House",
        detail=None,
        confidence=confidence,
        forced=forced,
        now=now,
    )


# ── can_write: full truth table ────────────────────────────────────────────


def test_source_rank_order():
    assert SOURCE_RANK["beatport"] > SOURCE_RANK["admin"] > SOURCE_RANK["model"]


@pytest.mark.parametrize("new", ["model", "admin", "beatport"])
def test_no_current_genre_anyone_writes(new):
    assert can_write(None, False, new) is True


@pytest.mark.parametrize(
    "current,new,expected",
    [
        ("model", "model", True),
        ("model", "admin", True),
        ("model", "beatport", True),
        ("admin", "model", False),
        ("admin", "admin", True),
        ("admin", "beatport", True),
        ("beatport", "model", False),
        ("beatport", "admin", False),
        ("beatport", "beatport", True),
    ],
)
def test_rank_rule_not_forced(current, new, expected):
    assert can_write(current, False, new) is expected


@pytest.mark.parametrize("current", ["model", "admin", "beatport"])
def test_admin_force_writes_over_anything(current):
    assert can_write(current, False, "admin", force=True) is True
    assert can_write(current, True, "admin", force=True) is True


def test_forced_genre_only_admin_may_write():
    assert can_write("admin", True, "beatport") is False
    assert can_write("admin", True, "model") is False
    assert can_write("admin", True, "admin") is True


def test_force_flag_ignored_for_non_admin():
    assert can_write("beatport", False, "model", force=True) is False
    assert can_write("admin", True, "beatport", force=True) is False


def test_unknown_new_source_raises():
    with pytest.raises(ValueError):
        can_write(None, False, "spotify")
    with pytest.raises(ValueError):
        can_write("model", False, "spotify")


def test_unknown_current_source_raises():
    with pytest.raises(ValueError):
        can_write("spotify", False, "model")


# ── apply_genre ────────────────────────────────────────────────────────────


def test_initial_write_by_model():
    e = _entry()
    assert _apply(e, "model", confidence=0.82) is True
    assert e.genre_id == 5
    assert e.genre_family == "House"
    assert e.genre_source == "model"
    assert e.genre_confidence == 0.82
    assert e.genre_forced is False
    assert e.genre_set_at == NOW


def test_lower_source_refused_and_nothing_changes():
    e = _entry(genre_id=1, genre_source="beatport", genre_set_at=EARLIER)
    assert _apply(e, "model", genre_id=9) is False
    assert e.genre_id == 1
    assert e.genre_source == "beatport"
    assert e.genre_set_at == EARLIER


def test_model_rewrites_model():
    e = _entry(genre_id=1, genre_source="model", genre_confidence=0.5)
    assert _apply(e, "model", genre_id=2, confidence=0.9) is True
    assert e.genre_id == 2
    assert e.genre_confidence == 0.9


def test_beatport_rewrites_beatport():
    e = _entry(genre_id=1, genre_source="beatport")
    assert _apply(e, "beatport", genre_id=3) is True
    assert e.genre_id == 3


def test_forced_admin_blocks_beatport_and_model():
    e = _entry(genre_id=7, genre_source="admin", genre_forced=True)
    assert _apply(e, "beatport", genre_id=3) is False
    assert _apply(e, "model", genre_id=4) is False
    assert e.genre_id == 7
    assert e.genre_forced is True


def test_admin_force_over_beatport():
    e = _entry(genre_id=1, genre_source="beatport")
    assert _apply(e, "admin", genre_id=8, forced=True) is True
    assert e.genre_id == 8
    assert e.genre_source == "admin"
    assert e.genre_forced is True


def test_admin_without_force_refused_over_beatport():
    e = _entry(genre_id=1, genre_source="beatport")
    assert _apply(e, "admin", genre_id=8) is False
    assert e.genre_id == 1


def test_forced_only_set_for_admin():
    e = _entry()
    assert _apply(e, "model", forced=True) is True
    assert e.genre_forced is False
    e = _entry()
    assert _apply(e, "beatport", forced=True) is True
    assert e.genre_forced is False


def test_confidence_reset_for_beatport_and_admin():
    e = _entry(genre_id=1, genre_source="model", genre_confidence=0.6)
    assert _apply(e, "beatport", confidence=0.99) is True
    assert e.genre_confidence is None
    e = _entry(genre_id=1, genre_source="model", genre_confidence=0.6)
    assert _apply(e, "admin", confidence=0.99) is True
    assert e.genre_confidence is None


def test_identical_values_return_false_and_keep_timestamp():
    e = _entry()
    assert _apply(e, "model", confidence=0.7, now=EARLIER) is True
    assert _apply(e, "model", confidence=0.7, now=NOW) is False
    assert e.genre_set_at == EARLIER


def test_unknown_source_raises_on_apply():
    with pytest.raises(ValueError):
        _apply(_entry(), "spotify")


# ── genre_precedence ───────────────────────────────────────────────────────


def test_precedence_order():
    assert genre_precedence(None, False) < genre_precedence("model", False)
    assert genre_precedence("model", False) < genre_precedence("admin", False)
    assert genre_precedence("admin", False) < genre_precedence("beatport", False)
    assert genre_precedence("beatport", False) < genre_precedence("admin", True)
