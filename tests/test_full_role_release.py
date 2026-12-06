import json
from pathlib import Path

from scripts.rehearse_full_role_release import (
    IMAGES,
    ROLES,
    SHAS,
    call,
    deploy_health_gate_scenarios,
    identity_scenario,
    no_change_then_failed_external_check,
    scenario,
    setup,
    versions,
)


def test_failed_full_deploy_restores_mixed_per_role_images(tmp_path: Path):
    scenario(tmp_path, "automatic-failure", manual=False)


def test_manual_full_rollback_restores_mixed_per_role_images(tmp_path: Path):
    scenario(tmp_path, "operator-rollback", manual=True)


def test_full_rollback_waits_for_three_starting_roles(tmp_path: Path):
    scenario(tmp_path, "rollback-starting-to-healthy", manual=True, health_mode="starting-to-healthy")


def test_full_rollback_times_out_when_a_role_stays_starting(tmp_path: Path):
    scenario(tmp_path, "rollback-timeout", manual=True, health_mode="timeout")


def test_full_rollback_rejects_unhealthy_mcp_even_when_http_responds(tmp_path: Path):
    scenario(tmp_path, "rollback-mcp-unhealthy-http-ok", manual=True, health_mode="mcp-unhealthy-http-ok")


def test_deploy_health_gate_waits_and_fails_closed(tmp_path: Path):
    deploy_health_gate_scenarios(tmp_path)


def test_same_sha_with_new_image_id_is_not_treated_as_current(tmp_path: Path):
    identity_scenario(tmp_path)


def test_failed_external_check_does_not_rollback_a_noop_run(tmp_path: Path):
    no_change_then_failed_external_check(tmp_path)


def test_cleanup_before_aborted_backup_preserves_operator_rollback(tmp_path):
    root, release, env = setup(tmp_path, "cleanup")
    assert call("capture", env=env).returncode == 0  # saved web B, ingest/MCP A
    state_file = root / "state.json"
    state = json.loads(state_file.read_text())
    repository = "ghcr.io/serkankzlrmk/sightline"
    for name in ROLES:
        state["containers"][name].update(image=IMAGES["C"], env=["RELEASE_SHA=" + SHAS["C"]], sha=SHAS["C"])
    for letter, image in IMAGES.items():
        state["images"][f"{repository}:{letter}"] = image
    for tag, digit in (("candidate", "d"), ("legacy", "e"), ("old", "f")):
        image = "sha256:" + digit * 64
        state["images"][f"{repository}:{tag}"] = image
        state["image_labels"][image] = digit * 40
    state_file.write_text(json.dumps(state))
    assert call("promote", SHAS["C"], "live-run", env=env).returncode == 0
    legacy = release / "previous_web_image"
    legacy.write_text("unresolvable-tag")
    assert call("clean-images", repository + ":candidate", env=env).returncode != 0
    assert json.loads(state_file.read_text()) == state

    legacy.write_text(repository + ":legacy")
    result = call("clean-images", repository + ":candidate", env=env)
    assert result.returncode == 0, result.stderr
    remaining = json.loads(state_file.read_text())["images"]
    assert set(state["images"]) - set(remaining) == {repository + ":old"}
    # Backup gate stops this candidate before capture. Use the previous live release's rollback.
    rollback = call("rollback-previous", env=env)
    assert rollback.returncode == 0, rollback.stderr
    assert versions(root) == {"web": "B", "ingest": "A", "mcp": "A"}
