"""C16 L5a — genre-classifier signals (workers/genre_signals) + the read-only export.

Small hand-built worlds on a sync SQLite session: one test per group (right genre on
the right key), the central leave-one-out property, masked / unlabeled / virtual /
unreliable exclusions, album label vs catalog.label, set neighbours, Deezer album
genres, KNN off on SQLite, batch == one-by-one, and the export script (3 populations,
keyset, zero write).
"""
import io
import itertools
import os
import sys
from argparse import Namespace

import pytest

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

import workers.genre_signals as gs  # noqa: E402
from models import (  # noqa: E402
    Album,
    Artist,
    CatalogAlbum,
    CatalogArtist,
    CatalogEntry,
    DJSet,
    RadarTrack,
    SetArtist,
    SetTrack,
    WatchedEntity,
)
from scripts.export_genre_signals import export, parse_ids  # noqa: E402
from sqlalchemy import select  # noqa: E402
from workers.genre_signals import GROUP_NAMES, collect_signals, norm_label  # noqa: E402

H, T, P = 1, 2, 3  # genre_taxonomy ids (FK not enforced on SQLite)
_seq = itertools.count(1)


def _track(s, genre=None, *, source="beatport", hidden=None, isrc=None, **kw):
    n = next(_seq)
    c = CatalogEntry(
        title=kw.pop("title", f"t{n}"),
        normalized_key=f"k{n}",
        genre_id=genre,
        genre_source=source if genre is not None else None,
        hidden_reason=hidden,
        isrc=isrc,
        **kw,
    )
    s.add(c)
    s.flush()
    return c


def _artist(s):
    n = next(_seq)
    a = Artist(name=f"a{n}", normalized_name=f"a{n}")
    s.add(a)
    s.flush()
    return a


def _credit(s, track, artist, position=0):
    s.add(CatalogArtist(catalog_id=track.id, artist_id=artist.id, position=position))


def _set(s, tracks, *, source="trackid", unreliable=False, channel=None, djs=()):
    st = DJSet(source=source, title=f"s{next(_seq)}", unreliable=unreliable,
               channel_canonical=channel)
    s.add(st)
    s.flush()
    for pos, t in enumerate(tracks, start=1):
        if t is not None:
            s.add(SetTrack(set_id=st.id, catalog_id=t.id, position=pos))
    for a in djs:
        s.add(SetArtist(set_id=st.id, artist_id=a.id, role="dj"))
    s.flush()
    return st


def _album(s, tracks, *, label=None, genres=None):
    al = Album(title=f"al{next(_seq)}", label=label, deezer_genres=genres)
    s.add(al)
    s.flush()
    for t in tracks:
        s.add(CatalogAlbum(catalog_id=t.id, album_id=al.id))
    s.flush()
    return al


def _playlist(s, tracks):
    n = next(_seq)
    we = WatchedEntity(external_id=f"pl{n}", source="deezer")
    s.add(we)
    s.flush()
    for i, t in enumerate(tracks):
        s.add(RadarTrack(watched_entity_id=we.id, external_track_id=f"{n}-{i}",
                         source="deezer", title="x", catalog_id=t.id))
    s.flush()
    return we


def _sig(s, track, **kw):
    return collect_signals(s, [track.id], **kw)[track.id]


# ── one test per group ─────────────────────────────────────────────────────


def test_artist_groups(sync_session):
    s = sync_session
    a, b = _artist(s), _artist(s)
    x = _track(s)
    _credit(s, x, a, 0)
    _credit(s, x, b, 1)
    for genre, art, pos in ((H, a, 0), (T, a, 1), (P, b, 1), (T, b, 0), (H, a, 0)):
        _credit(s, _track(s, genre), art, pos)
    s.flush()
    g = _sig(s, x)["groups"]
    assert g["artist"] == {H: 2, T: 2, P: 1}
    assert g["artist_main"] == {H: 2}
    assert g["artist_feat"] == {P: 1}


def test_album_and_album_label_reads_album_not_catalog_label(sync_session):
    s = sync_session
    x = _track(s)
    sib = _track(s, H, label="Leaky Beatport Label")
    _album(s, [x, sib], label="Foo Records")
    other = _track(s, T, label="Leaky Beatport Label")
    _album(s, [other], label="foo")  # same normalised label
    decoy = _track(s, P, label="Foo Records")  # catalog.label only, no album
    s.flush()
    g = _sig(s, x)["groups"]
    assert g["album"] == {H: 1}
    assert g["album_label"] == {H: 1, T: 1}
    assert P not in g["album_label"]
    assert decoy.id


@pytest.mark.parametrize(
    "raw,expected",
    [("Foo Records", "foo"), ("Foo  Recordings.", "foo"), ("records", "records"),
     ("  Bar Music Ltd ", "bar music"), (None, None), ("   ", None), ("Inc", "inc")],
)
def test_norm_label_python_mirror(raw, expected):
    assert norm_label(raw) == expected


def test_norm_label_sql_matches_python(sync_session):
    s = sync_session
    labels = ["Foo Records", "Foo  Recordings.", "records", "Bar Music Ltd", "X Digital."]
    xs = []
    for lab in labels:
        x = _track(s)
        _album(s, [x, _track(s, H)], label=lab)
        xs.append(x)
    # Each album's labeled sibling is counted under the key computed in SQL; two
    # labels normalising alike would share counts, so check via grouping.
    s.flush()
    out = collect_signals(s, [x.id for x in xs])
    keys = [norm_label(lab) for lab in labels]
    for x, k in zip(xs, keys):
        assert out[x.id]["groups"]["album_label"] == {H: keys.count(k)}


def test_isrc_registrant(sync_session):
    s = sync_session
    x = _track(s, isrc="frab12400001")
    _track(s, H, isrc="FRAB12400002")
    _track(s, T, isrc="FRAC12400003")
    blank = _track(s, P, isrc="")
    s.flush()
    assert _sig(s, x)["groups"]["isrc_reg"] == {H: 1}
    assert _sig(s, blank)["groups"]["isrc_reg"] == {}


def test_set_group_and_set_exclusions(sync_session):
    s = sync_session
    x = _track(s)
    _set(s, [x, _track(s, H), _track(s, T)])
    _set(s, [x, _track(s, P)], source="virtual")
    _set(s, [x, _track(s, P)], unreliable=True)
    s.flush()
    rec = _sig(s, x)
    assert rec["groups"]["set"] == {H: 1, T: 1}
    assert rec["n_sets"] == 1


def test_set_dj_and_channel(sync_session):
    s = sync_session
    dj = _artist(s)
    x = _track(s)
    _set(s, [x, _track(s, H)], djs=[dj], channel="Cercle")
    _set(s, [_track(s, T)], djs=[dj])  # same DJ, x absent
    _set(s, [_track(s, P)], channel="Cercle")  # same channel, x absent
    _set(s, [_track(s, P)], channel="Cercle", source="virtual")
    s.flush()
    g = _sig(s, x)["groups"]
    assert g["set_dj"] == {H: 1, T: 1}
    assert g["set_channel"] == {H: 1, P: 1}


def test_playlist(sync_session):
    s = sync_session
    x = _track(s)
    _playlist(s, [x, _track(s, H), _track(s, H)])
    _playlist(s, [_track(s, T)])
    s.flush()
    assert _sig(s, x)["groups"]["playlist"] == {H: 2}


def test_artist_as_dj_and_mates(sync_session):
    s = sync_session
    a = _artist(s)
    x = _track(s)
    _credit(s, x, a)
    other = _track(s, H)
    _credit(s, other, a)
    _set(s, [_track(s, T), _track(s, T)], djs=[a])  # a as DJ
    _set(s, [other, _track(s, P)])  # a's track played next to a P track
    s.flush()
    g = _sig(s, x)["groups"]
    assert g["artist_as_dj"] == {T: 2}
    assert g["artist_mates"] == {H: 1, P: 1}


def test_set_neighbours_weights_and_no_overflow(sync_session):
    s = sync_session
    x = _track(s)
    h, masked, t, p = _track(s, H), _track(s, H, hidden="farm_fort"), _track(s, T), _track(s, P)
    unlabeled = _track(s)
    _set(s, [h, masked, x, t, unlabeled, p])  # x at rank 3
    _set(s, [x, _track(s, H)])  # x first: nothing before it
    _set(s, [_track(s, T), _track(s, T)])  # an unrelated set right after
    s.flush()
    nb = _sig(s, x)["groups"]["set_neighbours"]
    assert nb[H] == pytest.approx(0.5 + 1.0)
    assert nb[T] == pytest.approx(1.0)
    assert nb[P] == pytest.approx(1 / 3)
    assert set(nb) == {H, T, P}


def test_set_neighbours_gap_in_positions_uses_ranks(sync_session):
    s = sync_session
    x, h = _track(s), _track(s, H)
    st = DJSet(source="trackid", title="gap")
    s.add(st)
    s.flush()
    s.add(SetTrack(set_id=st.id, catalog_id=x.id, position=1))
    s.add(SetTrack(set_id=st.id, catalog_id=None, position=2, raw_title="unlinked"))
    s.add(SetTrack(set_id=st.id, catalog_id=h.id, position=10))
    s.flush()
    assert _sig(s, x)["groups"]["set_neighbours"] == {H: 1.0}


# ── exclusions ─────────────────────────────────────────────────────────────


def test_masked_and_unlabeled_never_counted(sync_session):
    s = sync_session
    a = _artist(s)
    x = _track(s)
    _credit(s, x, a)
    for t in (_track(s, H, hidden="farm_fort"), _track(s), _track(s, T, source="model")):
        _credit(s, t, a)
    _credit(s, _track(s, P), a)
    s.flush()
    assert _sig(s, x)["groups"]["artist"] == {P: 1}


def test_masked_input_returned_but_not_counted(sync_session):
    s = sync_session
    a = _artist(s)
    m = _track(s, H, hidden="farm_fort")
    y = _track(s)
    _credit(s, m, a)
    _credit(s, y, a)
    _credit(s, _track(s, T), a)
    s.flush()
    out = collect_signals(s, [m.id, y.id, 999999])
    assert set(out) == {m.id, y.id}
    assert out[m.id]["groups"]["artist"] == {T: 1}
    assert out[m.id]["label"] == {"genre_id": H, "sub_genre_id": None}
    assert out[y.id]["groups"]["artist"] == {T: 1}


# ── central leave-one-out property ─────────────────────────────────────────


def _rich_world(s):
    a, b, dj = _artist(s), _artist(s), _artist(s)
    tracks = [_track(s, g, isrc=f"FRAB1240{i:04d}") for i, g in
              enumerate((H, H, T, P, H, T, None, H))]
    x = tracks[0]
    _credit(s, x, a, 0)
    _credit(s, x, b, 1)
    for t in tracks[1:4]:
        _credit(s, t, a, 0)
    _credit(s, tracks[4], b, 1)
    _credit(s, tracks[5], a, 1)
    _album(s, tracks[:3], label="Foo Records", genres=["Dance"])
    _album(s, [tracks[3]], label="foo")
    _set(s, tracks[:6], djs=[dj], channel="Cercle")
    _set(s, [tracks[2], x, tracks[7]], djs=[a], channel="Cercle")
    _set(s, [x, tracks[4]], djs=[dj])
    _set(s, [tracks[6], tracks[1]], djs=[b])
    _playlist(s, [x, tracks[1], tracks[5]])
    s.flush()
    return tracks


def test_leave_one_out_label_never_seen(sync_session):
    s = sync_session
    tracks = _rich_world(s)
    for t in tracks:
        if t.genre_id is None:
            continue
        before = _sig(s, t)
        assert before["label"] is not None
        saved = t.genre_source
        t.genre_source = "model"
        s.flush()
        after = _sig(s, t)
        t.genre_source = saved
        s.flush()
        assert after["label"] is None
        assert before["groups"] == after["groups"], t.id
        assert before["n_sets"] == after["n_sets"]
    # sanity: the rich world does feed every group for the first track
    g = _sig(s, tracks[0])["groups"]
    assert all(g[name] for name in GROUP_NAMES), {k: v for k, v in g.items() if not v}


# ── misc fields ────────────────────────────────────────────────────────────


def test_deezer_album_genres(sync_session):
    s = sync_session
    none_x, empty_x, union_x, noalb = _track(s), _track(s), _track(s), _track(s)
    _album(s, [none_x], genres=None)
    _album(s, [empty_x], genres=[])
    _album(s, [empty_x], genres=None)
    _album(s, [union_x], genres=["Dance", "Electro"])
    _album(s, [union_x], genres=None)
    _album(s, [union_x], genres=["Electro", "Pop"])
    s.flush()
    out = collect_signals(s, [none_x.id, empty_x.id, union_x.id, noalb.id])
    assert out[none_x.id]["deezer_album_genres"] is None
    assert out[empty_x.id]["deezer_album_genres"] == []
    assert out[union_x.id]["deezer_album_genres"] == ["Dance", "Electro", "Pop"]
    assert out[noalb.id]["deezer_album_genres"] is None


def test_raw_label_and_knn_none_on_sqlite(sync_session):
    from datetime import date

    s = sync_session
    x = _track(s, H, bpm=124.0, bpm_source="beatport", duration_ms=360000,
               release_date=date(2024, 5, 1), deezer_id="12345", title="Song")
    y = _track(s, deezer_id="NOT_FOUND")
    s.flush()
    out = collect_signals(s, [x.id, y.id], with_knn=True)
    assert out[x.id]["knn"] is None
    assert out[x.id]["raw"] == {
        "bpm": 124.0, "bpm_source": "beatport", "duration_ms": 360000,
        "release_date": "2024-05-01", "title": "Song", "has_deezer": True,
        "has_embedding": False,
    }
    assert out[x.id]["label"] == {"genre_id": H, "sub_genre_id": None}
    assert out[y.id]["raw"]["has_deezer"] is False
    assert out[y.id]["label"] is None


def test_batch_equals_one_by_one(sync_session, monkeypatch):
    s = sync_session
    tracks = _rich_world(s)
    ids = [t.id for t in tracks]
    one = {i: collect_signals(s, [i])[i] for i in ids}
    assert collect_signals(s, ids) == one
    monkeypatch.setattr(gs, "CHUNK_SIZE", 3)
    assert collect_signals(s, ids) == one


# ── export script ──────────────────────────────────────────────────────────


def _args(**kw):
    base = dict(population=None, ids_file=None, sample=None, seed=0, after_id=0,
                limit=None, knn=False, batch_size=2)
    base.update(kw)
    return Namespace(**base)


def _snapshot(s):
    return [
        sorted((tuple(r) for r in s.execute(select(*m.__table__.c)).all()), key=repr)
        for m in (CatalogEntry, CatalogArtist, Album, CatalogAlbum, DJSet, SetTrack,
                  SetArtist, RadarTrack)
    ]


def _lines(buf):
    import json

    return [json.loads(line) for line in buf.getvalue().splitlines()]


def test_export_populations_keyset_and_no_write(sync_session, tmp_path):
    s = sync_session
    tracks = _rich_world(s)
    hidden = _track(s, H, hidden="farm_fort")
    s.commit()
    before = _snapshot(s)
    labeled = [t.id for t in tracks if t.genre_id is not None]
    target = [t.id for t in tracks if t.genre_id is None]

    buf = io.StringIO()
    export(s, buf, _args(population="beatport"), progress=io.StringIO())
    assert [r["catalog_id"] for r in _lines(buf)] == labeled
    assert hidden.id not in labeled

    buf = io.StringIO()
    export(s, buf, _args(population="beatport", sample=3, seed=7), progress=io.StringIO())
    got = [r["catalog_id"] for r in _lines(buf)]
    buf2 = io.StringIO()
    export(s, buf2, _args(population="beatport", sample=3, seed=7), progress=io.StringIO())
    assert got == [r["catalog_id"] for r in _lines(buf2)]
    assert len(got) == 3 and set(got) <= set(labeled)

    buf = io.StringIO()
    export(s, buf, _args(population="target"), progress=io.StringIO())
    assert [r["catalog_id"] for r in _lines(buf)] == target

    extra = [_track(s) for _ in range(4)]
    s.commit()
    before = _snapshot(s)
    all_target = target + [t.id for t in extra]
    buf = io.StringIO()
    stats = export(s, buf, _args(population="target", after_id=all_target[0], limit=3),
                   progress=io.StringIO())
    assert [r["catalog_id"] for r in _lines(buf)] == all_target[1:4]
    assert stats["tracks"] == 3

    ids_file = tmp_path / "ids.txt"
    ids_file.write_text(f"{tracks[0].id}, {hidden.id}\n{extra[0].id} junk", encoding="utf-8")
    buf = io.StringIO()
    export(s, buf, _args(ids_file=str(ids_file)), progress=io.StringIO())
    recs = {r["catalog_id"]: r for r in _lines(buf)}
    assert set(recs) == {tracks[0].id, hidden.id, extra[0].id}
    assert recs[tracks[0].id]["groups"]["artist"]  # JSON keys are strings
    assert all(isinstance(k, str) for k in recs[tracks[0].id]["groups"]["artist"])

    assert _snapshot(s) == before


def test_parse_ids():
    assert parse_ids("3, 1\n2;x 3") == [1, 2, 3]
