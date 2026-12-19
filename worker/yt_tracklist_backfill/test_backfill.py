"""Unit tests for the PURE host-orchestrator logic (no network, no Docker).

Deliberately placed in the package, NOT under ``tests/``: CI must not depend on
this local-tooling package (``match_driver.py`` reuses the server code, only
present inside the container). Run standalone from the repo root:

    pytest worker/yt_tracklist_backfill/test_backfill.py -q

The container-side logic (``match_driver``: readers + per-line matching) is tested
in ``tests/worker/test_yt_tracklist_match_driver.py`` (it needs the server modules).
"""

import csv
import json

import pytest

from worker.yt_tracklist_backfill.backfill import (
    IMAGE,
    REVIEW_FIELDS,
    build_docker_run_cmd,
    build_parser,
    build_summary,
    load_corpus_info,
    parse_matches,
    regate_records,
    review_link,
    review_rows,
    sample_review,
    version_rejected_totals,
    write_matches,
    write_review_csv,
)


def _rec(set_id, position, status, kind="clean", **extra):
    rec = {
        "set_id": set_id,
        "video_id": f"v{set_id}",
        "group": "A" if set_id % 2 else "B",
        "origin": "description",
        "position": position,
        "raw": f"L{position} - R{position}",
        "left": f"L{position}",
        "right": f"R{position}",
        "kind": kind,
        "status": status,
        "orientation": None,
        "deezer_track_id": None,
        "beatport_id": None,
        "matched_artist": None,
        "matched_title": None,
        "beatport_tried": False,
    }
    rec.update(extra)
    return rec


def _population():
    recs = []
    for sid in range(1, 11):
        for pos in range(1, 31):
            recs.append(
                _rec(sid, pos, "deezer", deezer_track_id=str(sid * 1000 + pos), orientation="forward")
            )
        recs.append(_rec(sid, 31, "beatport", beatport_id=str(sid), beatport_tried=True))
    return recs


def test_sample_review_deterministic_and_order_insensitive():
    recs = _population()
    a = sample_review(recs, 200, 5, seed=14)
    b = sample_review(list(reversed(recs)), 200, 5, seed=14)
    assert a == b
    assert sum(r["status"] == "deezer" for r in a) == 200
    assert sum(r["status"] == "beatport" for r in a) == 5
    # Deezer first, then Beatport
    assert [r["status"] for r in a] == ["deezer"] * 200 + ["beatport"] * 5
    # no duplicate
    assert len({(r["set_id"], r["position"]) for r in a}) == 205


def test_sample_review_seed_changes_sample_and_caps_at_population():
    recs = _population()
    assert sample_review(recs, 50, 0, seed=1) != sample_review(recs, 50, 0, seed=2)
    capped = sample_review(recs, 10_000, 10_000)
    assert len(capped) == 300 + 10
    assert sample_review(recs, 0, 0) == []


def test_review_link():
    assert review_link({"status": "deezer", "deezer_track_id": "42"}) == "https://www.deezer.com/track/42"
    assert review_link({"status": "beatport", "beatport_id": "7"}) == "https://www.beatport.com/track/-/7"
    assert review_link({"status": "none"}) == ""


def test_write_review_csv_bom_and_columns(tmp_path):
    rows = review_rows(
        [_rec(1, 1, "deezer", deezer_track_id="9", matched_artist="Aphex Twin", matched_title="Xtal")],
        {1: "Set « été » — Live"},
    )
    path = tmp_path / "review.csv"
    write_review_csv(str(path), rows)
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM for Excel
    with open(path, encoding="utf-8-sig", newline="") as f:
        got = list(csv.DictReader(f, delimiter=";"))
    assert list(got[0].keys()) == REVIEW_FIELDS
    assert got[0]["set_title"] == "Set « été » — Live"
    assert got[0]["plateforme"] == "deezer"
    assert got[0]["lien"] == "https://www.deezer.com/track/9"
    assert got[0]["verdict"] == "" and got[0]["commentaire"] == ""


def test_parse_and_write_matches_ordered(tmp_path):
    text = "\n".join(
        [json.dumps(_rec(2, 1, "none")), "{bad", json.dumps(_rec(1, 2, "skipped")), "", json.dumps({"x": 1})]
    )
    records, malformed = parse_matches(text)
    assert len(records) == 2 and malformed == 2
    path = tmp_path / "matches.ndjson"
    write_matches(str(path), records)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [(r["set_id"], r["position"]) for r in lines] == [(1, 2), (2, 1)]
    assert list(lines[0].keys())[:3] == ["set_id", "video_id", "group"]


def test_build_summary_counts():
    corpus = load_corpus_info(
        "\n".join(json.dumps({"group": g, "set_id": i, "set_title": "t"}) for i, g in enumerate("AAB"))
    )
    recs = [
        _rec(1, 1, "deezer", orientation="forward", deezer_track_id="1"),
        _rec(1, 2, "deezer", orientation="reverse", deezer_track_id="2"),
        _rec(1, 3, "beatport", beatport_id="3", beatport_tried=True),
        _rec(1, 4, "none", beatport_tried=True),
        _rec(1, 5, "skipped"),  # clean but no searchable pair
        _rec(1, 6, "skipped", kind="id"),
        _rec(1, 7, "error", error="deezer"),
    ]
    text = build_summary(recs, corpus, {"beatport_enabled": True, "beatport_stop_reason": "rate_limited"})
    assert "Vidéos du corpus : 3 (A=2, B=1)" in text
    assert "Vidéos avec tracklist : 1" in text
    assert "clean=6, id=1, unsplit=0" in text
    assert "rattachées Deezer : 2" in text and "forward 1, reverse 1" in text
    assert "rattrapés par Beatport : 1 / 2" in text
    assert "aucun rattachement (none) : 1" in text
    assert "Erreurs (panne" in text and "deezer=1" in text
    assert "rate_limited" in text


def test_build_summary_without_beatport():
    text = build_summary([_rec(1, 1, "none")])
    assert "Beatport : non activé" in text


def test_build_docker_run_cmd_forwards_credentials_by_name_only():
    cmd = build_docker_run_cmd("/w", "gate", beatport=True, deezer_rate=1.0, deezer_concurrency=5)
    assert cmd[:4] == ["docker", "run", "--rm", "-i"]
    assert "BEATPORT_USERNAME" in cmd and "BEATPORT_PASSWORD" in cmd
    assert not any("BEATPORT_PASSWORD=" in c for c in cmd)
    assert "DEEZER_RATE=1.0" in cmd
    i = cmd.index(IMAGE)
    assert cmd[i + 1:i + 4] == ["python", "/work/match_driver.py", "gate"]
    assert cmd[-1] == "--beatport"

    plain = build_docker_run_cmd("/w", "gate", beatport=False, deezer_rate=1.0, deezer_concurrency=5)
    assert "BEATPORT_USERNAME" not in plain and "--beatport" not in plain


def test_parser_gate_defaults_and_lines_reserved():
    args = build_parser().parse_args(["gate", "--corpus", "c.ndjson"])
    assert (args.review, args.review_beatport, args.seed, args.beatport) == (200, 50, 14, False)
    args = build_parser().parse_args(["lines", "--input", "x.ndjson"])
    with pytest.raises(SystemExit):
        args.func(args)


# ── version guard: summary line + offline regate (correctif 1) ───────────────


def test_build_summary_version_rejected_line():
    recs = [
        _rec(1, 1, "deezer", version_rejected=1, version_rejected_by={"deezer": 1, "beatport": 0}),
        _rec(1, 2, "none", version_rejected=3, version_rejected_by={"deezer": 1, "beatport": 2}),
        _rec(1, 3, "none"),  # pre-guard record: counts 0
    ]
    assert version_rejected_totals(recs) == (2, 2)
    text = build_summary(recs)
    assert "hits écartés par le garde-fou de version : 4 (Deezer 2 / Beatport 2)" in text


def _linked(set_id, pos, left, right, status, matched_title, orientation="forward"):
    ids = {"deezer_track_id": f"d{pos}"} if status == "deezer" else {"beatport_id": f"b{pos}"}
    return _rec(
        set_id,
        pos,
        status,
        left=left,
        right=right,
        raw=f"{left} - {right}",
        orientation=orientation,
        matched_artist="X",
        matched_title=matched_title,
        **ids,
    )


_REGATE_FIXTURE = [
    _linked(1, 1, "Argy", "Aria (Omiki Remix)", "beatport", "Aria (Extended Mix)"),
    _linked(1, 2, "DJ Snake", "Let Me Love You (Zedd Remix)", "beatport", "Let Me Love You (Original Mix)"),
    _linked(1, 3, "Kalkbrenner", "Demolition", "deezer", "Demolition (Extended Mix)"),
    # reverse: the title side is LEFT
    _linked(1, 4, "Tysha (DJ Dextro Remix)", "Someone", "beatport", "Tysha (DJ Dextro Remix)", orientation="reverse"),
    _linked(1, 5, "Spirit Wave", "Someone", "deezer", "Spirit Wave", orientation="reverse"),
    _linked(1, 6, "Cosmic Gate", "Consciousness", "deezer", "Consciousness (Genix Extended Remix - Cosmic Gate Edit)"),
    _rec(1, 7, "none"),
    _rec(1, 8, "skipped", kind="id"),
]


def test_regate_records_rejects_wrong_versions_only():
    out, rejected = regate_records(_REGATE_FIXTURE)
    by_pos = {r["position"]: r for r in out}
    assert rejected == {"beatport": 2, "deezer": 1}
    for pos in (1, 2, 6):
        r = by_pos[pos]
        assert r["status"] == "none" and r["orientation"] is None
        assert r["deezer_track_id"] is None and r["beatport_id"] is None and r["matched_title"] is None
        assert r["version_rejected"] == 1
        assert r["version_rejected_link"]["status"] in ("deezer", "beatport")
    assert by_pos[1]["version_rejected_by"] == {"deezer": 0, "beatport": 1}
    assert by_pos[6]["version_rejected_link"]["deezer_track_id"] == "d6"
    assert by_pos[4]["status"] == "beatport" and by_pos[4]["beatport_id"] == "b4"
    for pos in (3, 5):
        assert by_pos[pos]["status"] == "deezer" and "version_rejected_link" not in by_pos[pos]
    assert by_pos[7]["status"] == "none" and by_pos[8]["status"] == "skipped"
    # input records never mutated
    assert _REGATE_FIXTURE[0]["status"] == "beatport"


def test_cmd_regate_writes_new_files_and_keeps_review(tmp_path):
    matches = tmp_path / "matches.ndjson"
    write_matches(str(matches), _REGATE_FIXTURE)
    (tmp_path / "review.csv").write_text("hand verdicts", encoding="utf-8")
    (tmp_path / "corpus_gate.ndjson").write_text(
        json.dumps({"group": "A", "set_id": 1, "set_title": "Set 1"}) + "\n", encoding="utf-8"
    )
    args = build_parser().parse_args(["regate", "--matches", str(matches)])
    args.func(args)

    assert (tmp_path / "review.csv").read_text(encoding="utf-8") == "hand verdicts"
    regated, malformed = parse_matches((tmp_path / "matches_regated.ndjson").read_text(encoding="utf-8"))
    assert malformed == 0 and len(regated) == len(_REGATE_FIXTURE)
    assert sum(r["status"] == "none" for r in regated) == 4
    summary = (tmp_path / "summary_regated.txt").read_text(encoding="utf-8")
    assert "hits écartés par le garde-fou de version : 3 (Deezer 1 / Beatport 2)" in summary
    assert "regate hors ligne" in summary
    with open(tmp_path / "review_regated.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    # only KEPT links are sampled: positions 3, 5 (Deezer) and 4 (Beatport)
    assert sorted(r["matched_title"] for r in rows) == [
        "Demolition (Extended Mix)",
        "Spirit Wave",
        "Tysha (DJ Dextro Remix)",
    ]
    assert all(r["set_title"] == "Set 1" for r in rows)



# ── lines (stock catch-up, L5b) ───────────────────────────────────────────────

from worker.yt_tracklist_backfill import backfill as bf  # noqa: E402


def _norm_sql(sql):
    return " ".join(sql.split())


def test_lines_pull_query_mirrors_task_criteria():
    sql = _norm_sql(bf.build_lines_pull_query())
    assert "s.tracklist_source = 'community'" in sql
    assert "st.catalog_id IS NULL" in sql
    assert "st.is_id IS NOT TRUE" in sql
    assert "st.raw_artist IS NOT NULL" in sql
    assert (
        "(st.match_attempted_at IS NULL OR st.match_attempted_at < now() - interval '365 days')"
        in sql
    )
    assert "st.id AS set_track_id, st.set_id, st.position, st.raw_artist, st.raw_title" in sql
    assert "ORDER BY st.set_id, st.position, st.id" in sql
    assert r"NULL '\N'" in sql
    # read-only: a COPY TO STDOUT, nothing else
    assert sql.startswith("COPY (") and "TO STDOUT" in sql
    for verb in ("UPDATE", "INSERT", "DELETE"):
        assert verb not in sql.upper()


def test_lines_pull_query_window_shard_and_limit():
    sql = _norm_sql(bf.build_lines_pull_query(limit=500, after_set_id=42, shard=(1, 4)))
    assert "AND st.set_id > 42" in sql
    assert "AND st.set_id % 4 = 1" in sql
    # limit counts lines but is rounded up to whole sets
    assert "WHERE p.before < 500" in sql
    assert "sum(count(*)) OVER (ORDER BY set_id)" in sql
    assert "LIMIT" not in sql


def test_parse_shard():
    assert bf.parse_shard(None) is None
    assert bf.parse_shard("2/4") == (2, 4)
    for bad in ("4/4", "1", "a/b", "-1/3"):
        with pytest.raises(ValueError):
            bf.parse_shard(bad)


def test_parse_pull_csv_null_vs_empty():
    text = (
        "set_track_id,set_id,position,raw_artist,raw_title\n"
        '10,1,1,Bicep,Glue\n'
        "11,1,2,Floating Points,\\N\n"
        '12,2,\\N,"A, B",""\n'
    )
    rows = bf.parse_pull_csv(text)
    assert rows[0] == {"set_track_id": 10, "set_id": 1, "position": 1,
                       "raw_artist": "Bicep", "raw_title": "Glue"}
    assert rows[1]["raw_title"] is None
    assert rows[2]["position"] is None
    assert rows[2]["raw_artist"] == "A, B" and rows[2]["raw_title"] == ""


def test_lines_pull_uses_read_channel_and_writes_ndjson(tmp_path):
    seen = {}

    def fake_ssh(remote_cmd, sql):
        seen["cmd"], seen["sql"] = remote_cmd, sql
        return "set_track_id,set_id,position,raw_artist,raw_title\n5,3,1,A,B\n"

    records = bf.lines_pull(str(tmp_path), limit=0, shard=(0, 2), runner=fake_ssh)
    assert seen["cmd"] == bf.REMOTE_PSQL_PULL and "postgres" in seen["cmd"]
    assert "st.set_id % 2 = 0" in seen["sql"]
    assert records == [{"set_track_id": 5, "set_id": 3, "position": 1,
                        "raw_artist": "A", "raw_title": "B"}]
    assert bf.read_ndjson(str(tmp_path / bf.LINES_PULL_FILE)) == records


def test_build_lines_docker_cmd_and_import_command():
    cmd = bf.build_docker_run_cmd("/w", "lines", beatport=False, deezer_rate=1.0,
                                  deezer_concurrency=5, stats_file=bf.LINES_STATS_FILE)
    assert cmd[-4:] == ["/work/match_driver.py", "lines", "--stats",
                        f"/work/{bf.LINES_STATS_FILE}"]
    assert bf.build_import_command(False).endswith("scripts/import_community_matches.py")
    assert bf.build_import_command(True).endswith("import_community_matches.py --apply")


def _pull(set_id, st_id):
    return {"set_track_id": st_id, "set_id": set_id, "position": st_id,
            "raw_artist": f"A{st_id}", "raw_title": f"T{st_id}"}


class _Args:
    beatport = False
    deezer_rate = 1.0
    deezer_concurrency = 5
    limit = 0


def test_lines_match_checkpoint_and_resume(tmp_path):
    workdir = str(tmp_path)
    pull_path = tmp_path / "pull.ndjson"
    bf.write_ndjson(str(pull_path), [_pull(1, 10), _pull(1, 11), _pull(2, 20)])
    sent = []

    def driver_round1(wd, input_path, args):
        batch = bf.read_ndjson(input_path)
        sent.append([r["set_track_id"] for r in batch])
        out = []
        for r in batch:
            status = "error" if r["set_track_id"] == 20 else "none"
            out.append({**r, "status": status})
        raw = tmp_path / bf.LINES_RAW_FILE
        bf.write_ndjson(str(raw), out)
        return str(raw)

    summary = bf.lines_match(workdir, str(pull_path), _Args(), driver=driver_round1)
    assert sent == [[10, 11, 20]]
    assert bf.load_checkpoint(str(tmp_path / bf.LINES_CHECKPOINT_FILE)) == {1}
    assert "checkpointés : 1" in summary

    def driver_round2(wd, input_path, args):
        batch = bf.read_ndjson(input_path)
        sent.append([r["set_track_id"] for r in batch])
        raw = tmp_path / bf.LINES_RAW_FILE
        bf.write_ndjson(str(raw), [{**r, "status": "deezer"} for r in batch])
        return str(raw)

    bf.lines_match(workdir, str(pull_path), _Args(), driver=driver_round2)
    # set 1 checkpointed → skipped; only the error line of set 2 is retried
    assert sent[1] == [20]
    assert bf.load_checkpoint(str(tmp_path / bf.LINES_CHECKPOINT_FILE)) == {1, 2}
    matches = bf.read_ndjson(str(tmp_path / bf.LINES_MATCHES_FILE))
    assert [r["set_track_id"] for r in matches] == [10, 11, 20, 20]

    # third run: nothing left
    calls = []
    out = bf.lines_match(workdir, str(pull_path), _Args(),
                         driver=lambda *a: calls.append(a))
    assert calls == [] and "Rien à chercher" in out


def test_lines_match_partial_set_not_checkpointed_and_limit(tmp_path):
    pull_path = tmp_path / "pull.ndjson"
    bf.write_ndjson(str(pull_path), [_pull(1, 10), _pull(1, 11), _pull(2, 20)])

    def driver(wd, input_path, args):
        batch = bf.read_ndjson(input_path)
        raw = tmp_path / bf.LINES_RAW_FILE
        bf.write_ndjson(str(raw), [{**r, "status": "none"} for r in batch])
        return str(raw)

    args = _Args()
    args.limit = 1  # the salvo stops mid-set
    bf.lines_match(str(tmp_path), str(pull_path), args, driver=driver)
    assert bf.load_checkpoint(str(tmp_path / bf.LINES_CHECKPOINT_FILE)) == set()
    args.limit = 0
    bf.lines_match(str(tmp_path), str(pull_path), args, driver=driver)
    assert bf.load_checkpoint(str(tmp_path / bf.LINES_CHECKPOINT_FILE)) == {1, 2}
    ids = [r["set_track_id"] for r in bf.read_ndjson(str(tmp_path / bf.LINES_MATCHES_FILE))]
    assert ids == [10, 11, 20]  # line 10 never searched twice


def test_parser_lines_pull_and_input_exclusive():
    args = build_parser().parse_args(["lines", "--pull", "--shard", "1/3", "--limit", "9"])
    assert (args.pull, args.shard, args.limit, args.input) == (True, "1/3", 9, None)
    with pytest.raises(SystemExit):
        build_parser().parse_args(["lines", "--pull", "--input", "x.ndjson"])


def test_export_import_records_excludes_none_by_default():
    recs = [{"set_track_id": i, "status": s}
            for i, s in enumerate(["deezer", "beatport", "skipped", "none", "error"])]
    assert [r["status"] for r in bf.export_import_records(recs)] == ["deezer", "beatport", "skipped"]
    assert [r["status"] for r in bf.export_import_records(recs, include_none=True)] == [
        "deezer", "beatport", "skipped", "none"]


def test_cmd_lines_export_writes_import_file(tmp_path):
    bf.write_ndjson(str(tmp_path / bf.LINES_MATCHES_FILE),
                    [{"set_track_id": 1, "status": "deezer"}, {"set_track_id": 2, "status": "none"}])
    args = build_parser().parse_args(["--workdir", str(tmp_path), "lines", "--export"])
    args.func(args)
    out = bf.read_ndjson(str(tmp_path / bf.LINES_IMPORT_FILE))
    assert [r["set_track_id"] for r in out] == [1]
    with pytest.raises(SystemExit):
        build_parser().parse_args(["lines", "--export", "--pull"])
