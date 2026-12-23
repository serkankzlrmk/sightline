"""Static contract for ``scripts/daily_scheduler.sh`` after the A04 reorder.

The scheduler is the only production trigger for the ingest steps, so its order
and its ``set -eu`` guards are load-bearing: a wrong order hides this week's
source outcomes from the weekly quality report, and a missing ``|| rc=$?``
guard either aborts the whole day or silences a failing source. These are
static assertions on the committed script (plus a shell syntax check); no
command from the script is executed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

SCHEDULER = Path(__file__).resolve().parents[1] / "scripts" / "daily_scheduler.sh"


def _lines() -> list[str]:
    return SCHEDULER.read_text(encoding="utf-8").splitlines()


def _text() -> str:
    return SCHEDULER.read_text(encoding="utf-8")


def _index(lines: list[str], needle: str, start: int = 0) -> int:
    for i in range(start, len(lines)):
        if needle in lines[i]:
            return i
    raise AssertionError(f"{needle!r} not found in {SCHEDULER.name}")


def _sunday_block(lines: list[str]) -> str:
    """The body of the Sunday-only ``if [ "$(date +%u)" = "7" ]`` block."""
    start = _index(lines, 'if [ "$(date +%u)" = "7" ]; then')
    for i in range(start + 1, len(lines)):
        if lines[i].strip() == "fi":
            return "\n".join(lines[start : i + 1])
    raise AssertionError("unterminated Sunday block in daily_scheduler.sh")


def test_scheduler_shell_syntax_is_valid():
    result = subprocess.run(["sh", "-n", str(SCHEDULER)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_indicator_feeds_run_through_the_per_source_scheduler():
    text = _text()
    # No fixed per-source slots remain: the scheduler owns every indicator feed.
    for source in ("fts", "hdx_funding", "hdx", "unhcr", "idmc", "dtm", "wfp_prices"):
        assert f"--source {source}" not in text, f"{source} must be run by datasources.scheduler"
    assert "datasources.ipc_hapi --refresh" not in text
    # The daily cycle waits for the sync loop and runs anything still due.
    assert "python -m datasources.scheduler run-due --wait || sync_rc=$?" in text


def test_weekly_quality_report_runs_after_the_daily_sync_on_sundays():
    block = _sunday_block(_lines())
    assert "weekly_quality_report.py --write || weekly_rc=$?" in block
    text = _text()
    assert text.index("scheduler run-due --wait") < text.index("weekly_quality_report.py --write")
    assert "weekly_quality_report rc=$weekly_rc" in text


def test_sync_loop_runs_in_the_background_and_survives_failures():
    text = _text()
    assert "SYNC_INTERVAL_S=${SYNC_INTERVAL_S:-900}" in text
    assert "''|*[!0-9]*) SYNC_INTERVAL_S=900 ;;" in text
    loop = text.index("sync_loop() {")
    main_loop = text.index("while :; do\n  today=$(date -u +%F)")
    assert loop < main_loop
    body = text[loop : text.index("\n}\n", loop)]
    assert "python -m datasources.scheduler run-due || sync_rc=$?" in body
    assert 'sleep "$SYNC_INTERVAL_S"' in body
    assert "  sync_loop &\n" in text


def test_daily_sync_failure_cannot_abort_the_day():
    lines = _lines()
    text = "\n".join(lines)
    assert text.startswith("#!/bin/sh\nset -eu")
    assert "sync_rc=0" in text
    assert (
        "|| true" not in text[text.index("scheduler run-due --wait") - 80 : text.index("scheduler run-due --wait") + 80]
    )
    # The corpus ingest + purge steps still come after the indicator sync.
    assert _index(lines, "scheduler run-due --wait") < _index(
        lines, "if python scripts/daily_ingest.py --no-purge; then"
    )
    assert "ingest_status=ok" in text
    assert "ingest_status=failed" in text
    assert "[daily] sleeping 300s before retry" in text


def test_last_daily_run_marker_logic_is_intact():
    text = _text()
    assert "LAST_RUN_FILE=/app/data/.last_daily_run" in text
    assert "[ -w /app/data ] || LAST_RUN_FILE=/tmp/sightline-last-run-date" in text
    # Scheduled ingest uses the high-water-mark window, never a fixed date.
    assert "if python scripts/daily_ingest.py --no-purge; then" in text
    assert "daily_ingest.py --date" not in text
    # Marker written only after a successful corpus ingest (same-day dedupe).
    assert 'echo "$(date -u +%F)" > "$LAST_RUN_FILE"' in text
    assert "catch-up" in text
    assert "mkdir /tmp/sightline-daily-ingest.lock" in text
    assert "rmdir /tmp/sightline-daily-ingest.lock" in text


def test_fts_run_outcomes_are_documented_as_ledger_recorded():
    text = _text()
    assert "datasources/source_runs.py" in text
    assert "run ledger" in text


def test_hazards_refresh_runs_on_an_hourly_background_loop():
    text = _text()
    assert "HAZARDS_REFRESH_INTERVAL_S=${HAZARDS_REFRESH_INTERVAL_S:-3600}" in text
    loop = text.index("hazards_loop() {")
    main_loop = text.index("while :; do\n  today=$(date -u +%F)")
    assert loop < main_loop, "the hazards loop must start before the daily loop blocks"
    body = text[loop : text.index("\n}\n", loop)]
    assert "python -m datasources.hazards --refresh || hazards_rc=$?" in body
    assert 'sleep "$HAZARDS_REFRESH_INTERVAL_S"' in body
    assert "  hazards_loop &\n" in text


def test_daily_hazards_step_only_runs_when_hourly_loop_is_disabled():
    text = _text()
    guard = text.index('if [ "$HAZARDS_REFRESH_INTERVAL_S" -le 0 ]; then\n      hazards_rc=0')
    daily_refresh = text.index("python -m datasources.hazards --refresh", guard)
    assert daily_refresh - guard < 120


def test_hazards_interval_is_sanitised_to_an_integer():
    text = _text()
    assert "''|*[!0-9]*) HAZARDS_REFRESH_INTERVAL_S=3600 ;;" in text


def test_table_ingest_runs_on_its_own_loop_without_the_ingest_lock():
    text = _text()
    assert "TABLES_INTERVAL_S=${TABLES_INTERVAL_S:-3600}" in text
    assert "''|*[!0-9]*) TABLES_INTERVAL_S=3600 ;;" in text
    loop = text.index("tables_loop() {")
    main_loop = text.index("while :; do\n  today=$(date -u +%F)")
    assert loop < main_loop, "the tables loop must start before the daily loop blocks"
    body = text[loop : text.index("\n}\n", loop)]
    assert "python scripts/ingest_tables.py || tables_rc=$?" in body
    assert 'sleep "$TABLES_INTERVAL_S"' in body
    assert "ingest.lock" not in body
    assert "  tables_loop &\n" in text
