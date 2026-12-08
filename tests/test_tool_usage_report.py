"""Tests for scripts/tool_usage_report.py (local-first before/after measurement)."""

from __future__ import annotations

import json
import sqlite3

from scripts import tool_usage_report

NOW_TS = 1_800_000_000.0

_SCHEMA = """
CREATE TABLE tool_calls (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL DEFAULT 0,
    tool         TEXT NOT NULL DEFAULT '',
    group_name   TEXT NOT NULL DEFAULT '',
    server       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'ok',
    error_class  TEXT NOT NULL DEFAULT '',
    duration_ms  INTEGER NOT NULL DEFAULT 0,
    result_chars INTEGER NOT NULL DEFAULT 0,
    result_preview TEXT NOT NULL DEFAULT '',
    summary      TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL
);
"""


def _obs_db(tmp_path, rows):
    """rows: (tool, status, duration_ms, preview, age_s); created_at = NOW_TS - age_s."""
    db = tmp_path / "obs.db"
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.executemany(
        "INSERT INTO tool_calls (turn_id, tool, status, duration_ms, result_preview, created_at) "
        "VALUES ('t', ?, ?, ?, ?, ?)",
        [(tool, status, dur, preview, NOW_TS - age) for tool, status, dur, preview, age in rows],
    )
    conn.commit()
    conn.close()
    return db


def _rows_by_tool(result):
    return {row["tool"]: row for row in result["tools"]}


def test_report_counts_local_share_and_percentiles(tmp_path):
    db = _obs_db(
        tmp_path,
        [  # (tool, status, duration_ms, preview, age_s)
            ("hdx_get_idps", "ok", 20, '{"served_from":"local","tool":"hdx_get_idps"}', 60),
            ("hdx_get_idps", "ok", 40, '{"served_from":"local_stale"}', 60),
            ("hdx_get_idps", "ok", 4000, '{"success":true}', 60),
            ("hdx_get_idps", "error", 9000, "Error: timeout", 60),
            ("search_sitreps", "ok", 300, "[]", 60),
            ("hdx_get_idps", "ok", 1, '{"served_from":"local"}', 10 * 86400),  # outside 7 d window
        ],
    )
    r = tool_usage_report.report(str(db), days=7, now=NOW_TS)
    idps = r["tools"][0]
    assert (idps["tool"], idps["calls"], idps["errors"], idps["local_calls"]) == ("hdx_get_idps", 4, 1, 2)
    assert (idps["p50_ms"], idps["p95_ms"], idps["local_share"], idps["error_rate"]) == (40, 9000, 0.5, 0.25)


def test_report_tool_filter(tmp_path):
    db = _obs_db(
        tmp_path,
        [
            ("hdx_get_idps", "ok", 20, '{"served_from":"local"}', 60),
            ("search_sitreps", "ok", 300, "[]", 60),
        ],
    )
    r = tool_usage_report.report(str(db), days=7, tools=("search_sitreps",), now=NOW_TS)
    assert [row["tool"] for row in r["tools"]] == ["search_sitreps"]
    assert r["tools"][0]["calls"] == 1


def test_report_missing_db_never_raises(tmp_path):
    missing = tmp_path / "none.db"
    r = tool_usage_report.report(str(missing))
    assert r["tools"] == [] and r["error"]
    assert not missing.exists(), "read-only open must not create the DB file"


def test_report_missing_table_never_raises(tmp_path):
    db = tmp_path / "obs.db"
    sqlite3.connect(db).close()  # empty database, no tool_calls table
    r = tool_usage_report.report(str(db), now=NOW_TS)
    assert r["tools"] == [] and r["error"] == "OperationalError"


def test_report_percentiles_nearest_rank(tmp_path):
    db = _obs_db(
        tmp_path,
        [("unhcr_population", "ok", d, "{}", 60) for d in range(1, 11)],  # durations 1..10
    )
    row = _rows_by_tool(tool_usage_report.report(str(db), days=7, now=NOW_TS))["unhcr_population"]
    assert (row["p50_ms"], row["p95_ms"]) == (5, 10)


def test_report_no_calls_gives_none_percentiles(tmp_path):
    db = _obs_db(tmp_path, [("hdx_get_idps", "ok", 20, "{}", 10 * 86400)])  # outside window
    r = tool_usage_report.report(str(db), days=7, now=NOW_TS)
    assert r["tools"] == []
    assert r["window_days"] == 7


def test_report_orders_by_calls_then_tool(tmp_path):
    db = _obs_db(
        tmp_path,
        [
            ("idmc_displacement", "ok", 10, "{}", 60),
            ("hdx_get_refugees", "ok", 10, "{}", 60),
            ("hdx_get_refugees", "ok", 10, "{}", 60),
            ("unhcr_population", "ok", 10, "{}", 60),
        ],
    )
    names = [row["tool"] for row in tool_usage_report.report(str(db), now=NOW_TS)["tools"]]
    assert names == ["hdx_get_refugees", "idmc_displacement", "unhcr_population"]


def test_report_rounds_rates_to_three_decimals(tmp_path):
    db = _obs_db(
        tmp_path,
        [
            ("hdx_get_ipc_phases", "ok", 10, '{"served_from":"local"}', 60),
            ("hdx_get_ipc_phases", "ok", 10, "{}", 60),
            ("hdx_get_ipc_phases", "error", 10, "{}", 60),
        ],
    )
    row = _rows_by_tool(tool_usage_report.report(str(db), now=NOW_TS))["hdx_get_ipc_phases"]
    assert row["local_share"] == 0.333
    assert row["error_rate"] == 0.333


def test_cli_json(tmp_path, capsys):
    db = _obs_db(tmp_path, [("hdx_get_idps", "ok", 20, '{"served_from":"local"}', 60)])
    assert tool_usage_report.main(["--db", str(db), "--json", "--days", "7"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window_days"] == 7
    assert payload["tools"][0]["tool"] == "hdx_get_idps"


def test_cli_text_table(tmp_path, capsys):
    db = _obs_db(tmp_path, [("hdx_get_idps", "ok", 20, '{"served_from":"local"}', 60)])
    assert tool_usage_report.main(["--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "tool" in out and "hdx_get_idps" in out and "local_share" in out
