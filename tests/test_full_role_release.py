from pathlib import Path

from scripts.rehearse_full_role_release import (
    deploy_health_gate_scenarios,
    identity_scenario,
    no_change_then_failed_external_check,
    scenario,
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
