"""Unit tests for the PURE host-orchestrator logic (no network, no ssh, no Docker).

Deliberately placed in the package, NOT under ``tests/``: CI must not depend on
this local-tooling package (and ``scrape_driver.py`` imports the server code, which
is only present inside the container). Run standalone from the repo root:

    pytest worker/beatport_backfill/test_backfill_beatport.py -q
"""

import json

import pytest

from worker.beatport_backfill import scrape_driver
from worker.beatport_backfill.backfill_beatport import (
    PRIORITY_BASELINE,
    STOP_EXIT_CODE,
    _docker_scrape,
    apply_or_plan,
    beatport_credentials_missing,
    beatport_env_flags,
    build_import_command,
    build_pull_query,
    filter_new,
    load_checkpoint,
    parse_candidates,
    parse_shard,
    summarize_matches,
)


def test_build_pull_query_defaults():
    sql = build_pull_query()
    assert "COPY (" in sql
    assert "FROM catalog c" in sql
    # fresh Tier-1 only — E1 retries stay on the VPS
    assert "c.beatport_id IS NULL" in sql
    assert "c.beatport_searched_at IS NULL" in sql
    # M2M artist aggregation + flat fallback
    assert "LEFT JOIN catalog_artists ca" in sql
    assert "LEFT JOIN artists a" in sql
    assert "string_agg(a.name, ', ' ORDER BY ca.position)" in sql
    assert "c.artist AS flat_artist" in sql
    assert "GROUP BY c.id" in sql
    # C12 priority ordering
    assert f"coalesce(c.enrich_priority, {PRIORITY_BASELINE}) DESC" in sql
    assert "c.id DESC" in sql
    # no windowing by default
    assert "LIMIT" not in sql
    assert "c.id >" not in sql
    assert "c.id %" not in sql


def test_build_pull_query_limit_after_id_shard():
    sql = build_pull_query(limit=20, after_id=1234, shard=(1, 4))
    assert "LIMIT 20" in sql
    assert "AND c.id > 1234" in sql
    assert "AND c.id % 4 = 1" in sql


def test_build_pull_query_rescan_days_default_is_fresh_only():
    # default (0) == current behaviour == fresh-only pull, byte-for-byte
    assert build_pull_query(rescan_days=0) == build_pull_query()
    sql = build_pull_query(rescan_days=0)
    assert "c.beatport_id IS NULL" in sql
    assert "c.beatport_searched_at IS NULL" in sql
    # no temporal widening
    assert "make_interval" not in sql
    assert "beatport_searched_at <" not in sql


def test_build_pull_query_rescan_days_widens_pull():
    sql = build_pull_query(rescan_days=90)
    assert "c.beatport_id IS NULL" in sql
    # the temporal OR clause: fresh OR searched more than N days ago
    assert "c.beatport_searched_at IS NULL" in sql
    assert "make_interval(days => 90)" in sql
    assert "c.beatport_searched_at < now() - make_interval(days => 90)" in sql


def test_parse_shard():
    assert parse_shard(None) is None
    assert parse_shard("") is None
    assert parse_shard("0/4") == (0, 4)
    assert parse_shard("3/4") == (3, 4)
    for bad in ("1", "1/2/3", "4/4", "5/4", "-1/4", "1/0", "a/2"):
        with pytest.raises(ValueError):
            parse_shard(bad)


def test_parse_candidates():
    rows = parse_candidates(
        "id,title,isrc,flat_artist,m2m_artists\n"
        "1,Glue,GB123,Bicep,Bicep\n"
        "2,Kerala,,Bonobo,\n"
    )
    assert rows == [
        {
            "id": "1", "title": "Glue", "isrc": "GB123",
            "flat_artist": "Bicep", "m2m_artists": "Bicep",
        },
        {
            "id": "2", "title": "Kerala", "isrc": "",
            "flat_artist": "Bonobo", "m2m_artists": "",
        },
    ]


def test_filter_new_skips_checkpointed():
    candidates = [{"id": "1"}, {"id": "2"}, {"id": "3"}]
    assert filter_new(candidates, {"2"}) == [{"id": "1"}, {"id": "3"}]
    assert filter_new(candidates, set()) == candidates


def _matches_ndjson():
    return "\n".join(
        [
            json.dumps({"catalog_id": 1, "status": "found", "bp_track": {"id": 9}}),
            json.dumps({"catalog_id": 2, "status": "not_found", "bp_track": None}),
            "{ this is not json",  # malformed line
            json.dumps({"catalog_id": True, "status": "found", "bp_track": {}}),  # bool id
            json.dumps({"status": "found", "bp_track": {}}),  # missing id
            json.dumps({"catalog_id": 5, "status": "weird"}),  # bad status
            "",  # blank line skipped, not counted
        ]
    )


def test_summarize_matches():
    processed, counts = summarize_matches(_matches_ndjson())
    assert processed == ["1", "2"]
    assert counts["found"] == 1
    assert counts["not_found"] == 1
    assert counts["malformed"] == 4  # bad json + bool id + missing id + bad status
    assert counts["total"] == 6  # 6 non-blank lines; blank line not counted


def test_build_import_command():
    assert build_import_command(False).endswith("import_beatport_matches.py")
    assert build_import_command(True).endswith("import_beatport_matches.py --apply")
    assert "docker compose exec -T api" in build_import_command(False)


def test_apply_or_plan_dry_run_calls_ops_without_apply_and_no_checkpoint(tmp_path):
    path = tmp_path / "cp.txt"
    calls = []

    def runner(ndjson_text, apply):
        calls.append((ndjson_text, apply))
        return "=== DRY-RUN ===\nRead 2 NDJSON record(s)\n"

    counts = apply_or_plan(
        _matches_ndjson(), apply=False, checkpoint_path=str(path), runner=runner
    )
    assert len(calls) == 1
    assert calls[0][1] is False  # OPS invoked WITHOUT --apply
    assert counts["found"] == 1
    # dry-run checkpoints NOTHING (nothing was written)
    assert load_checkpoint(str(path)) == set()


def test_apply_or_plan_apply_calls_ops_with_apply_and_checkpoints(tmp_path):
    path = tmp_path / "cp.txt"
    calls = []

    def runner(ndjson_text, apply):
        calls.append((ndjson_text, apply))
        return "=== APPLY ===\nDone.\n"

    counts = apply_or_plan(
        _matches_ndjson(), apply=True, checkpoint_path=str(path), runner=runner
    )
    assert len(calls) == 1
    assert calls[0][1] is True  # OPS invoked WITH --apply
    assert counts["not_found"] == 1
    # every processed (found/not_found) id checkpointed after a successful apply
    assert load_checkpoint(str(path)) == {"1", "2"}


def test_apply_or_plan_empty_ndjson_short_circuits(tmp_path):
    path = tmp_path / "cp.txt"
    calls = []

    def runner(ndjson_text, apply):
        calls.append((ndjson_text, apply))
        return ""

    counts = apply_or_plan("\n  \n", apply=True, checkpoint_path=str(path), runner=runner)
    assert calls == []  # OPS never invoked on an empty NDJSON
    assert counts["total"] == 0
    assert load_checkpoint(str(path)) == set()


# ── E3: run-wide Beatport stop (API v4) ──


class BeatportHTTPError(Exception):
    """Stand-in for workers.async_http.BeatportHTTPError (no server import)."""

    def __init__(self, status_code, path="/x"):
        self.status_code = status_code
        self.path = path
        super().__init__(f"fake beatport {status_code}")


class BeatportStopError(BeatportHTTPError):
    reason = "stopped"


class BeatportRateLimited(BeatportStopError):
    reason = "rate_limited"


class BeatportAuthUnavailable(BeatportStopError):
    reason = "auth_unavailable"


class BeatportDailyCapReached(BeatportStopError):
    reason = "daily_cap"


def test_scrape_driver_stop_reason_classifies_the_three_stop_errors():
    assert scrape_driver.beatport_stop_reason(BeatportRateLimited(429)) == "rate_limited"
    assert (
        scrape_driver.beatport_stop_reason(BeatportAuthUnavailable(401))
        == "auth_unavailable"
    )
    assert scrape_driver.beatport_stop_reason(BeatportDailyCapReached(0)) == "daily_cap"
    assert scrape_driver.beatport_stop_reason(BeatportHTTPError(403)) is None
    assert scrape_driver.beatport_stop_reason(ValueError("x")) is None
    # Every stop reason has an operator hint.
    for reason in ("rate_limited", "auth_unavailable", "daily_cap"):
        assert reason in scrape_driver.STOP_HINTS


def test_scrape_driver_other_errors_keep_historical_classification():
    assert scrape_driver.classify_beatport_error(404) == "not_found"
    assert scrape_driver.classify_beatport_error(403) == "outage"
    assert scrape_driver.classify_beatport_error(503) == "outage"


def test_stop_exit_code_mirrors_the_driver():
    assert STOP_EXIT_CODE == scrape_driver.STOP_EXIT_CODE


def test_beatport_env_flags_forward_names_never_values():
    flags = beatport_env_flags()
    assert flags == [
        "-e", "BEATPORT_USERNAME",
        "-e", "BEATPORT_PASSWORD",
        "-e", "BEATPORT_DAILY_REQUEST_CAP",
    ]
    assert not any("=" in f for f in flags)


def test_beatport_credentials_missing():
    assert beatport_credentials_missing({}) == ["BEATPORT_USERNAME", "BEATPORT_PASSWORD"]
    assert beatport_credentials_missing(
        {"BEATPORT_USERNAME": "u", "BEATPORT_PASSWORD": "p"}
    ) == []


class _Proc:
    def __init__(self, returncode):
        self.returncode = returncode


def _scrape_with_exit(tmp_path, returncode):
    seen = {}

    def runner(cmd, check):
        seen["cmd"] = cmd
        seen["check"] = check
        return _Proc(returncode)

    result = _docker_scrape(str(tmp_path), 1.0, 6, None, runner=runner)
    return result, seen


def test_docker_scrape_forwards_credentials_by_name(tmp_path):
    stopped, seen = _scrape_with_exit(tmp_path, 0)
    assert stopped is False
    cmd = seen["cmd"]
    for name in ("BEATPORT_USERNAME", "BEATPORT_PASSWORD", "BEATPORT_DAILY_REQUEST_CAP"):
        i = cmd.index(name)
        assert cmd[i - 1] == "-e"
    assert not any(a.startswith("BEATPORT_PASSWORD=") for a in cmd)


def test_docker_scrape_stop_exit_code_is_reported_not_raised(tmp_path):
    stopped, _ = _scrape_with_exit(tmp_path, STOP_EXIT_CODE)
    assert stopped is True


def test_docker_scrape_other_failure_raises(tmp_path):
    import subprocess

    with pytest.raises(subprocess.CalledProcessError):
        _scrape_with_exit(tmp_path, 1)
