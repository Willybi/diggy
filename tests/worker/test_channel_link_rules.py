"""Tests for the PURE C14.d decision module (workers/channel_link_rules, L4).

Table-driven: channel picking (Topic / VEVO / most subscribers), sets evidence
(exact / included / guards "Omar ؏" and "Mau P"), every rule a→g of
``decide_artist`` and ``decide_organizer``. No I/O.
"""
import os
import sys

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

import pytest  # noqa: E402
from workers.channel_link_rules import (  # noqa: E402
    classify_set_evidence,
    decide_artist,
    decide_organizer,
    is_vevo,
    pick_main_channel,
)

A, B, C, T, V = "UCmain", "UCother", "UCthird", "UCtopic", "UCvevo"

INFO = {
    A: {"title": "Artist", "subscribers": 1000, "video_count": 50},
    B: {"title": "Artist Live", "subscribers": 200, "video_count": 10},
    C: {"title": "Artist Archive", "subscribers": 200, "video_count": 5},
    T: {"title": "Artist - Topic", "subscribers": 99999, "video_count": 300},
    V: {"title": "ArtistVEVO", "subscribers": 50000, "video_count": 40},
}


# ── is_vevo / pick_main_channel ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "title,expected",
    [("ArtistVEVO", True), ("artist vevo", True), ("Artist", False), (None, False)],
)
def test_is_vevo(title, expected):
    assert is_vevo(title) is expected


class TestPickMainChannel:
    def test_topic_and_vevo_excluded_even_if_bigger(self):
        assert pick_main_channel([T, V, B], INFO) == B

    def test_most_subscribers(self):
        assert pick_main_channel([B, A], INFO) == A

    def test_tie_keeps_input_order(self):
        assert pick_main_channel([C, B], INFO) == C
        assert pick_main_channel([B, C], INFO) == B

    def test_unknown_ids_skipped(self):
        assert pick_main_channel(["UCgone", B], INFO) == B
        assert pick_main_channel(["UCgone"], INFO) is None

    def test_empty(self):
        assert pick_main_channel([], INFO) is None
        assert pick_main_channel(None, INFO) is None


# ── classify_set_evidence ─────────────────────────────────────────────────────


def _g(cid, name, n):
    return {"external_id": cid, "channel_name": name, "n_videos": n}


class TestClassifySetEvidence:
    def test_exact_picks_most_videos(self):
        groups = [_g("UC1", "Peggy Gou", 2), _g("UC2", "PEGGY GOU", 7), _g("UC3", "Boiler Room", 40)]
        out = classify_set_evidence("Peggy Gou", groups)
        assert out == {"exact": "UC2", "included": None, "guard": None}

    def test_exact_punctuation_insensitive(self):
        out = classify_set_evidence("Mr. Oizo", [_g("UC1", "Mr Oizo", 1)])
        assert out["exact"] == "UC1"

    def test_topic_never_exact(self):
        out = classify_set_evidence("Peggy Gou", [_g("UC1", "Peggy Gou - Topic", 9)])
        assert out["exact"] is None
        assert out["included"] is None

    def test_included_fallback(self):
        out = classify_set_evidence(
            "Amelie Lens", [_g("UC1", "Amelie Lens Official", 3), _g("UC2", "Other", 9)]
        )
        assert out == {"exact": None, "included": "UC1", "guard": None}

    def test_non_latin_guard(self):
        # "Omar ؏" folds to "omar" (exact match) but is NOT the artist Omar.
        out = classify_set_evidence("Omar", [_g("UC1", "Omar ؏", 4)])
        assert out["exact"] == "UC1"
        assert out["guard"] == "non_latin_title"

    def test_accents_do_not_trigger_guard(self):
        out = classify_set_evidence("Nick Leon", [_g("UC1", "Nick León", 4)])
        assert out == {"exact": "UC1", "included": None, "guard": None}

    def test_short_name_guard(self):
        out = classify_set_evidence("Mau P", [_g("UC1", "Mau P", 4)])
        assert out["exact"] == "UC1"
        assert out["guard"] == "short_name"

    def test_no_match(self):
        assert classify_set_evidence("Peggy Gou", [_g("UC1", "Boiler Room", 4)]) == {
            "exact": None,
            "included": None,
            "guard": None,
        }

    def test_blank_fold_artist(self):
        assert classify_set_evidence("東京", [_g("UC1", "東京", 4)])[
            "exact"
        ] is None


# ── decide_artist ─────────────────────────────────────────────────────────────

NO_SETS = {"exact": None, "included": None, "guard": None}


def _sets(exact=None, included=None, guard=None):
    return {"exact": exact, "included": included, "guard": guard}


@pytest.mark.parametrize(
    "kwargs,decision,channel,kind,reason",
    [
        # (b) existing links
        (
            dict(wikidata=[A], existing={"external_id": T, "title": "Artist - Topic"}),
            "review", A, "replace", "existing_topic_vevo",
        ),
        (
            dict(musicbrainz=[A], existing={"external_id": V, "title": "ArtistVEVO"}),
            "review", A, "replace", "existing_topic_vevo",
        ),
        (
            dict(wikidata=[A], existing={"external_id": "UCx", "title": "Somebody"}),
            "review", A, "replace", "existing_disagrees",
        ),
        (
            # existing appears in a raw source list (Discogs) → left alone
            dict(wikidata=[A], discogs=["UCx"], existing={"external_id": "UCx", "title": "S"}),
            "none", None, "link", "already_linked",
        ),
        (
            dict(wikidata=[A], existing={"external_id": A, "title": "Artist"}),
            "none", None, "link", "already_linked",
        ),
        (
            # no official pick → never contest an existing link
            dict(discogs=[B], existing={"external_id": T, "title": "Artist - Topic"}),
            "none", None, "link", "already_linked",
        ),
        # (c) official sources
        (dict(wikidata=[A]), "auto", A, "link", "official"),
        (dict(wikidata=[A, T], musicbrainz=[V, A], discogs=[A], sets=_sets(exact=A)),
         "auto", A, "link", "official"),
        (dict(musicbrainz=[A]), "auto", A, "link", "official"),
        (dict(wikidata=[A], musicbrainz=[B]), "review", A, "link", "sources_disagree"),
        (dict(musicbrainz=[A], discogs=[B]), "review", A, "link", "sources_disagree"),
        (dict(wikidata=[A], sets=_sets(exact=B)), "review", A, "link", "sources_disagree"),
        # an included-only set match does not contradict an official pick
        (dict(wikidata=[A], sets=_sets(included=B)), "auto", A, "link", "official"),
        # (d) Discogs
        (dict(discogs=[B], sets=_sets(exact=B)), "auto", B, "link", "discogs_sets_agree"),
        # Discogs alone links automatically (operator decision 2026-12-11)
        (dict(discogs=[B]), "auto", B, "link", "discogs_only"),
        # ... but a set channel naming ANOTHER channel is a disagreement
        (dict(discogs=[B], sets=_sets(exact=A)), "review", B, "link",
         "discogs_sets_disagree"),
        # (e) sets exact
        (dict(sets=_sets(exact=A)), "auto", A, "link", "sets_exact"),
        (dict(sets=_sets(exact=A, guard="non_latin_title")),
         "review", A, "link", "sets_exact_non_latin_title"),
        (dict(sets=_sets(exact=A, guard="short_name")),
         "review", A, "link", "sets_exact_short_name"),
        # (f) sets included
        (dict(sets=_sets(included=B)), "review", B, "link", "sets_included"),
        # (g) nothing
        (dict(), "none", None, "link", "no_evidence"),
        # Topic/VEVO-only official lists give no pick → falls through
        (dict(wikidata=[T], musicbrainz=[V]), "none", None, "link", "no_evidence"),
    ],
)
def test_decide_artist(kwargs, decision, channel, kind, reason):
    out = decide_artist("Artist", info=INFO, **kwargs)
    assert out == {
        "decision": decision,
        "channel_id": channel,
        "proposal_kind": kind,
        "reason": reason,
    }


def test_decide_artist_without_info_has_no_picks():
    # Ids unknown to channels.list (deleted) are not picks.
    out = decide_artist("Artist", wikidata=[A], info={}, sets=NO_SETS)
    assert out["reason"] == "no_evidence"


# ── decide_organizer ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "n,share,expected",
    [(10, 0.6, "review"), (25, 0.9, "review"), (9, 0.9, "none"), (30, 0.5, "none")],
)
def test_decide_organizer(n, share, expected):
    assert decide_organizer(n, share) == expected


def test_decide_organizer_custom_thresholds():
    assert decide_organizer(3, 0.4, min_artists=3, min_share=0.4) == "review"
