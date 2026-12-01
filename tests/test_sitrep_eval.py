"""
Tests for the SITREP eval harness (roadmap Phase 4).

Deterministic scoring: same input → same score, failing checks name the measured
value, and the CLI exit code can gate generation/CI.
"""

import json
import subprocess
import sys
from pathlib import Path

from sitrep_eval import harness

FIXTURES = Path(__file__).parent / "fixtures" / "sitreps"


def _artifact(**overrides):
    base = json.loads((FIXTURES / "good_report.json").read_text(encoding="utf-8"))
    base.update(overrides)
    return base


# ── Scoring ────────────────────────────────────────────────────────────────


def test_good_report_passes():
    report = harness.evaluate_file(str(FIXTURES / "good_report.json"))
    data = report.as_dict()
    assert data["passed"] is True, data
    assert data["score"] >= 70
    assert data["stats"]["sources_with_url"] == 5
    assert data["stats"]["markers"] >= 5


def test_bad_report_fails_with_actionable_checks():
    data = harness.evaluate_file(str(FIXTURES / "bad_report.json")).as_dict()
    assert data["passed"] is False
    failed = {c["name"] for c in data["checks"] if not c["ok"]}
    assert {"citations_present", "topic_coverage", "no_placeholders"} <= failed
    assert any("words" in c["detail"] for c in data["checks"] if c["name"] == "length_bounds")


def test_scoring_is_deterministic():
    first = harness.evaluate_file(str(FIXTURES / "good_report.json")).as_dict()
    second = harness.evaluate_file(str(FIXTURES / "good_report.json")).as_dict()
    assert first["score"] == second["score"]
    assert first["checks"] == second["checks"]


# ── Individual rules ───────────────────────────────────────────────────────


def test_unresolved_numeric_marker_detected():
    artifact = _artifact()
    artifact["narrative_sources"].pop("3")  # marker [3] no longer resolvable
    data = harness.evaluate(artifact).as_dict()
    check = next(c for c in data["checks"] if c["name"] == "citations_resolved")
    assert check["ok"] is False
    assert "3" in check["detail"]


def test_numeric_claim_without_citation_fails_grounding():
    artifact = _artifact(
        summary=(
            "Sudan has 8.9 million displaced people. The response plan requires USD 4.1 billion "
            "and partners reached 5.2 million people with food assistance. Conditions remain "
            "critical across all sectors and needs keep rising in Darfur and Kordofan. "
            "Access restrictions continue to hamper operations in several localities."
        ),
        narrative_sources={"0": {"title": "x", "url": "https://example.test/x"}},
    )
    data = harness.evaluate(artifact).as_dict()
    check = next(c for c in data["checks"] if c["name"] == "numeric_grounding")
    assert check["ok"] is False
    assert "0/" in check["detail"]


def test_sections_shape_is_supported():
    artifact = {
        "country": "Yemen",
        "sections": [
            {"title": "Situation", "body": "Displacement rose by 12,000 people [1]. Needs grew."},
            {"title": "Funding", "body": "The plan requires USD 3.1 billion [2] and is 40% funded."},
        ],
        "citations": [
            {"id": "1", "title": "OCHA", "url": "https://reliefweb.int/report/yemen/1"},
            {"id": "2", "title": "FTS", "url": "https://fts.unocha.org/yemen"},
        ],
    }
    data = harness.evaluate(artifact).as_dict()
    assert data["stats"]["markers"] == 2
    assert data["stats"]["sources_with_url"] == 2
    assert any(c["name"] == "citations_resolved" and c["ok"] for c in data["checks"])


def test_placeholders_are_flagged():
    artifact = _artifact(summary=_artifact()["summary"] + " TODO: verify numbers.")
    data = harness.evaluate(artifact).as_dict()
    check = next(c for c in data["checks"] if c["name"] == "no_placeholders")
    assert check["ok"] is False


def test_extract_text_prefers_summary_and_sections():
    assert "Sudan" in harness.extract_text(_artifact())
    assert harness.extract_text({"narrative_html": "<p>hello</p>"}) == "hello"


def test_extract_sources_ignores_cluster_titles():
    sources = harness.extract_sources(_artifact())
    assert set(sources) == {"0", "1", "2", "3", "4"}
    assert sources["0"]["url"].startswith("https://")


# ── Directory run ──────────────────────────────────────────────────────────


def test_evaluate_dir_aggregates():
    result = harness.evaluate_dir(str(FIXTURES), pattern="*_report.json")
    assert result["count"] == 2
    assert result["passed"] == 1
    assert 0 < result["mean_score"] < 100


# ── CLI ────────────────────────────────────────────────────────────────────


def _run(*args):
    return subprocess.run([sys.executable, "scripts/sitrep_eval.py", *args], capture_output=True, text=True)


def test_cli_exit_codes():
    good = _run("--file", str(FIXTURES / "good_report.json"), "--quiet")
    assert good.returncode == 0, good.stdout + good.stderr
    bad = _run("--file", str(FIXTURES / "bad_report.json"), "--quiet")
    assert bad.returncode == 1
    assert "FAIL" in bad.stdout


def test_cli_min_score_overrides_threshold():
    result = _run("--file", str(FIXTURES / "good_report.json"), "--min-score", "101", "--quiet")
    assert result.returncode == 1


def test_cli_dir_mode():
    result = _run("--dir", str(FIXTURES), "--quiet")
    assert result.returncode == 1  # one artifact fails
    assert "mean score" in result.stdout
