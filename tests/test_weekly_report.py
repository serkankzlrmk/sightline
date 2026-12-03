"""Weekly quality report: composition, markdown and exit code."""

import json


def test_weekly_report_combines_signals(monkeypatch, tmp_path):
    import scripts.weekly_quality_report as wr

    monkeypatch.setattr(
        wr,
        "build_weekly_report",
        lambda: {
            "date": "2026-12-03",
            "gates": {"ok": True, "passed": 12, "total": 12, "failed": []},
            "scorecard": {
                "overall": {"score": 84.8, "grade": "B", "sources": 4},
                "sources": [
                    {
                        "source": "fts",
                        "grade": "A",
                        "score": 89.5,
                        "priority_coverage_pct": 70.0,
                        "fresh": True,
                        "duplicates": 0,
                    }
                ],
                "gaps": ["iom_dtm: covers 12/30 priority countries"],
            },
            "sitrep_quality": {"submissions": 2, "average_score": 53.2, "pass_rate": 0.5, "uncited_sentences": 2},
            "access_requests": {"count": 1},
            "failures": 0,
        },
    )
    assert wr.main(["--write", "--out-dir", str(tmp_path)]) == 0
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["weekly_2026-12-03.json", "weekly_2026-12-03.md"]
    payload = json.loads((tmp_path / "weekly_2026-12-03.json").read_text())
    assert payload["scorecard"]["overall"]["grade"] == "B"
    markdown = (tmp_path / "weekly_2026-12-03.md").read_text()
    assert "Data quality gates" in markdown
    assert "Source scorecard" in markdown
    assert "SITREP drafts" in markdown
    assert "Access requests" in markdown


def test_weekly_report_fails_when_gates_or_grade_fail(monkeypatch):
    import scripts.weekly_quality_report as wr

    monkeypatch.setattr(
        wr,
        "build_weekly_report",
        lambda: {
            "date": "2026-12-03",
            "gates": {"ok": False, "passed": 10, "total": 12, "failed": ["x"]},
            "scorecard": {"overall": {"grade": "A", "score": 90}, "sources": [], "gaps": []},
            "sitrep_quality": {},
            "access_requests": {},
            "failures": 1,
        },
    )
    assert wr.main([]) == 1


def test_build_weekly_report_tolerates_missing_stores(monkeypatch):
    import scripts.weekly_quality_report as wr

    # Force every collector to fail; the report must still assemble.
    class Boom(Exception):
        pass

    import datasources.quality as quality

    monkeypatch.setattr(quality, "report", lambda *a, **k: (_ for _ in ()).throw(Boom("no db")))
    report = wr.build_weekly_report()
    assert "gates" in report and "scorecard" in report
    assert report["gates"]["ok"] is False


def test_build_weekly_report_embeds_real_snapshot(monkeypatch):
    """gates.snapshot must carry the corpus/indicators facts quality.report()
    returns (the old code read a nonexistent "snapshot" key and stored {})."""
    import datasources.quality as quality
    import scripts.weekly_quality_report as wr

    monkeypatch.setattr(
        quality,
        "report",
        lambda *a, **k: {
            "ok": True,
            "checks": [{"name": "corpus_present", "ok": True, "detail": "5 reports"}],
            "corpus": {"reports": 5, "publishers": 3},
            "indicators": {"points": 42, "countries": 9},
        },
    )
    report = wr.build_weekly_report()
    snap = report["gates"]["snapshot"]
    assert snap["corpus"]["reports"] == 5
    assert snap["indicators"]["points"] == 42
