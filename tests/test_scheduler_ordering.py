"""Static contract for ``scripts/daily_scheduler.sh`` after the A04 reorder.

The scheduler is the only production trigger for the ingest steps, so its order
and its ``set -eu`` guards are load-bearing: a wrong order hides this week's
source outcomes from the weekly quality report, and a missing ``|| rc=$?``
guard either aborts the whole day or silences a failing source. These are
static assertions on the committed script (plus a shell syntax check); no
command from the script is executed.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

SCHEDULER = Path(__file__).resolve().parents[1] / "scripts" / "daily_scheduler.sh"
SOURCES = ("fts", "hdx_funding", "hdx", "unhcr", "idmc", "dtm")
SUNDAY_SOURCES = ("hdx", "unhcr", "idmc", "dtm")


def _lines() -> list[str]:
    return SCHEDULER.read_text(encoding="utf-8").splitlines()


def _text() -> str:
    return SCHEDULER.read_text(encoding="utf-8")


def _index(lines: list[str], needle: str, start: int = 0) -> int:
    for i in range(start, len(lines)):
        if needle in lines[i]:
            return i
    raise AssertionError(f"{needle!r} not found in {SCHEDULER.name}")


def _source_index(lines: list[str], source: str) -> int:
    """Line of `--source <source>` as a whole token (`hdx` must not match `hdx_funding`)."""
    pattern = re.compile(rf"--source {re.escape(source)}(\s|$)")
    for i, line in enumerate(lines):
        if pattern.search(line):
            return i
    raise AssertionError(f"--source {source!r} not found in {SCHEDULER.name}")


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


def test_weekly_quality_report_runs_after_every_sunday_source():
    block = _sunday_block(_lines())
    weekly = block.index("weekly_quality_report.py --write")
    for source in SUNDAY_SOURCES:
        assert block.index(f"--source {source}") < weekly, f"{source} must run before the weekly quality report"
    # DTM is the last (slowest) source and specifically must precede the report.
    assert block.index("--source dtm") < weekly
    # And the report is not in the middle of the source list.
    assert block.index("--source dtm") < block.index("--countries") < weekly


def test_each_source_exit_code_is_captured():
    lines = _lines()
    text = "\n".join(lines)
    assert text.startswith("#!/bin/sh\nset -eu")
    for source in SOURCES:
        idx = _source_index(lines, source)
        window = "\n".join(lines[idx : idx + 3])
        assert f"{source}_rc=0" in text, f"{source}: rc must be initialised to 0"
        assert f"{source}_rc=$?" in window, f"{source}: exit code not captured"
        # `|| true` hides the code and would defeat the ledger/quality signal.
        assert "|| true" not in window, f"{source}: failures must not be swallowed with || true"
    # The weekly report's own non-zero exit is captured too (non-fatal).
    assert "weekly_rc=0" in text and "weekly_rc=$?" in text
    assert "weekly_quality_report rc=$weekly_rc" in text


def test_one_failed_source_cannot_abort_the_day():
    lines = _lines()
    for source in SOURCES:
        idx = _source_index(lines, source)
        command = "\n".join(lines[idx : idx + 3])
        # Every source command must survive failure under `set -eu`.
        assert "||" in command and f"{source}_rc=$?" in command, f"{source} is unguarded"
    # The corpus ingest + purge steps still come after the source block.
    text = "\n".join(lines)
    assert _index(lines, "--source fts") < _index(lines, "if python scripts/daily_ingest.py --no-purge; then")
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
