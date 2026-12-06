"""Tests for A09 M4 versioned publication snapshots (reproducibility, reruns, late corrections)."""

from __future__ import annotations

from sitrep.snapshot import SnapshotRegistry, build_sitrep_snapshot, compute_input_digest


def test_input_digest_is_order_independent():
    d1 = compute_input_digest(
        "sitrep:sudan:2026-11-01:2026-12-01", [101, 202, 101], ["fts:req:2026-11-15", "dtm:idp:2026-11-10"]
    )
    d2 = compute_input_digest(
        "sitrep:sudan:2026-11-01:2026-12-01", ["202", "101"], ["dtm:idp:2026-11-10", "fts:req:2026-11-15"]
    )
    assert d1 == d2
    assert len(d1) == 16


def test_rerun_with_identical_inputs_skips_duplicate(tmp_path):
    reg = SnapshotRegistry(tmp_path / "snapshots")
    s1 = build_sitrep_snapshot(
        country="Sudan",
        date_from="2026-11-01",
        date_to="2026-12-01",
        evidence_report_ids=[1001, 1002],
        indicator_keys=["iom_dtm:dtm_idp_caseload:2026-11-15"],
        artifact_paths={"json": "output/reports/sudan.json"},
    )
    rec1, dup1 = reg.record_draft(s1)
    assert dup1 is False
    assert rec1.revision == 1
    assert rec1.status == "draft"
    assert (tmp_path / "snapshots" / "drafts" / f"{rec1.snapshot_id}.json").exists()

    # Exact rerun with reordered IDs must be idempotent (zero duplicate)
    s2 = build_sitrep_snapshot(
        country="Sudan",
        date_from="2026-11-01",
        date_to="2026-12-01",
        evidence_report_ids=[1002, 1001],
        indicator_keys=["iom_dtm:dtm_idp_caseload:2026-11-15"],
    )
    rec2, dup2 = reg.record_draft(s2)
    assert dup2 is True
    assert rec2.snapshot_id == rec1.snapshot_id
    assert len(reg.list_by_key(rec1.publication_key)) == 1


def test_late_correction_bumps_revision_and_promote_separates_draft_from_published(tmp_path):
    reg = SnapshotRegistry(tmp_path / "snapshots")

    # Rev 1 draft -> promote to published
    s1 = build_sitrep_snapshot(
        country="Sudan",
        date_from="2026-11-01",
        date_to="2026-12-01",
        evidence_report_ids=[1001, 1002],
    )
    rec1, _ = reg.record_draft(s1)
    pub1 = reg.promote_to_published(rec1.snapshot_id)
    assert pub1.status == "published"
    assert not (tmp_path / "snapshots" / "drafts" / f"{rec1.snapshot_id}.json").exists()
    assert (tmp_path / "snapshots" / "published" / f"{rec1.snapshot_id}.json").exists()

    # Late correction arrives (report 1003 added) -> new draft rev 2 superseding rev 1
    s2 = build_sitrep_snapshot(
        country="Sudan",
        date_from="2026-11-01",
        date_to="2026-12-01",
        evidence_report_ids=[1001, 1002, 1003],
        correction_note="Added late OCHA flash update #1003",
    )
    rec2, dup2 = reg.record_draft(s2)
    assert dup2 is False
    assert rec2.revision == 2
    assert rec2.supersedes_snapshot_id == rec1.snapshot_id
    assert rec2.status == "draft"
    # Rev 1 stays published while Rev 2 is still in draft
    assert reg.get(rec1.snapshot_id).status == "published"

    # Promote Rev 2 -> Rev 1 marked superseded (historical file preserved!), Rev 2 published
    pub2 = reg.promote_to_published(rec2.snapshot_id)
    assert pub2.status == "published"
    old_after = reg.get(rec1.snapshot_id)
    assert old_after is not None and old_after.status == "superseded"
    assert (tmp_path / "snapshots" / "published" / f"{rec1.snapshot_id}.json").exists()
    assert (tmp_path / "snapshots" / "published" / f"{rec2.snapshot_id}.json").exists()
