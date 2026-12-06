from __future__ import annotations

import subprocess
from pathlib import Path

from scripts.classify_release_impact import changed_paths, classify


def _commit(repo: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", message], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def _repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "release-test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Release test"], check=True)
    return path


def test_rename_from_shared_code_to_ui_keeps_both_paths(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    (repo / "blueprints").mkdir()
    shared = repo / "blueprints" / "shared.py"
    shared.write_text("def shared_contract(): return True\n")
    baseline = _commit(repo, "shared baseline")

    target = repo / "static" / "shared.py"
    target.parent.mkdir()
    shared.rename(target)
    moved = _commit(repo, "move shared file into UI")

    monkeypatch.chdir(repo)
    paths = changed_paths(baseline, moved)
    assert "blueprints/shared.py" in paths
    assert "static/shared.py" in paths
    mode, _ = classify(baseline, moved, "auto")
    assert mode == "full"


def test_ui_change_after_skipped_document_commit_stays_web_only_from_live_sha(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    (repo / "static").mkdir()
    ui = repo / "static" / "app.js"
    ui.write_text("const version = 'A';\n")
    baseline = _commit(repo, "deployed baseline")

    ui.write_text("const version = 'B';\n")
    deployed_ui = _commit(repo, "UI B")

    docs = repo / "docs"
    docs.mkdir()
    (docs / "release.md").write_text("Release rehearsal notes\n")
    skipped_doc_sha = _commit(repo, "documentation only; deploy path ignored")

    ui.write_text("const version = 'C';\n")
    current = _commit(repo, "UI C")

    monkeypatch.chdir(repo)
    mode, paths = classify(deployed_ui, current, "auto")
    assert mode == "web-only"
    assert paths == ["docs/release.md", "static/app.js"]
    assert skipped_doc_sha != baseline


def test_unpublished_shared_change_before_ui_change_selects_full_release(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    (repo / "static").mkdir()
    ui = repo / "static" / "app.js"
    ui.write_text("const version = 'B';\n")
    deployed = _commit(repo, "deployed B")

    shared = repo / "config.py"
    shared.write_text("SHARED = True\n")
    skipped_shared = _commit(repo, "unpublished shared change")
    ui.write_text("const version = 'C';\n")
    current = _commit(repo, "UI C")

    monkeypatch.chdir(repo)
    mode, paths = classify(deployed, current, "auto")
    assert mode == "full"
    assert "config.py" in paths
    assert skipped_shared != deployed
