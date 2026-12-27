"""Static contract tests for the A03 deploy/recovery wiring (no shell execution).

These tests only read the deploy artifacts as text and assert the contracts from
``audit/A03/REMEDIATION_DESIGN.md`` section 5:

* B13 — ``deploy.yml`` ships every required host-side deploy artifact from the
  release image, strictly (no ``|| true``), makes them executable and refreshes
  the host cron file;
* B7 — a verified backup runs before the image is pulled / containers are
  replaced, with a timeout large enough for it;
* the host backup cron is the only cron installed (no archived content-product
  jobs, no duplicate ingest cron);
* ``deploy/rollback.sh`` keeps parity with ``deploy.yml`` container flags and
  never overwrites the host deploy artifacts;
* ``deploy/cleanup-env-copies.sh`` is a dry-run-by-default, operator-run helper
  that requires ``--delete --force`` and a fresh successful backup manifest.

No subprocesses, no shell execution of the workflows and no network: a
regression in any of these files must fail this suite.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_YML_PATH = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
ROLLBACK_YML_PATH = REPO_ROOT / ".github" / "workflows" / "rollback.yml"
ROLLBACK_SH_PATH = REPO_ROOT / "deploy" / "rollback.sh"
FULL_ROLE_RELEASE_PATH = REPO_ROOT / "deploy" / "full_role_release.sh"
SETUP_CRONS_PATH = REPO_ROOT / "deploy" / "setup-crons-docker.sh"
CLEANUP_ENV_PATH = REPO_ROOT / "deploy" / "cleanup-env-copies.sh"

HOST_DEPLOY_DIR = "/opt/reliefagent/current/deploy"
LIVE_ENV_PATH = "/opt/reliefagent/data/.env"
BACKUP_MANIFEST_PATH = "/opt/reliefagent/backups/latest.json"

# Contract from REMEDIATION_DESIGN.md section 5: release-image path -> host file.
REQUIRED_HOST_ARTIFACTS = {
    "deploy/backup.sh": "backup.sh",
    "scripts/backup_run.py": "backup_run.py",
    "scripts/backup_offsite.py": "backup_offsite.py",
    "scripts/restore_backup.py": "restore_backup.py",
    "scripts/backup_status.py": "backup_status.py",
    "deploy/rollback.sh": "rollback.sh",
    "deploy/setup-crons-docker.sh": "setup-crons-docker.sh",
}

# Standalone containers deploy.yml manages; rollback.sh must use identical flags.
MANAGED_CONTAINERS = ("sightline", "sightline-daily-ingest", "sightline-mcp")

# Job names that must never appear in the host cron file (archived products).
CONTENT_PRODUCT_CRON_MARKERS = (
    "daily_ingest",
    "generate_bulletin",
    "generate_country_summaries",
    "deep_dive",
    "newsletter",
    "search_console",
)


def read(path: Path) -> str:
    """Read a contract file, failing the test (not collection) when absent."""
    assert path.is_file(), f"missing contract file: {path}"
    return path.read_text(encoding="utf-8")


def deploy_yml() -> str:
    return read(DEPLOY_YML_PATH)


def _first_container_stop(text: str) -> int:
    """Index where the first (normal) container replacement starts."""
    assert "docker stop sightline" in text
    return text.index("docker stop sightline")


# ── B13: strict host-artifact shipping ───────────────────────────────────────


def test_deploy_ships_every_required_host_artifact():
    """Every required deploy artifact is copied from the release image to the host."""
    text = deploy_yml()
    for source, name in REQUIRED_HOST_ARTIFACTS.items():
        pattern = re.compile(
            rf"docker\s+cp\s+caddyfile-src:/app/{re.escape(source)}"
            rf"\s+{re.escape(HOST_DEPLOY_DIR)}/{re.escape(name)}\b"
        )
        assert pattern.search(text), (
            f"deploy.yml no longer copies {source} -> {HOST_DEPLOY_DIR}/{name}; "
            "the host will keep a stale or missing copy (B13)"
        )

    # The shipped list is fixed: nothing missing, nothing silently dropped.
    shipped_targets = re.findall(
        rf"docker\s+cp\s+caddyfile-src:/app/\S+\s+{re.escape(HOST_DEPLOY_DIR)}/([A-Za-z0-9_.-]+)",
        text,
    )
    required_targets = set(REQUIRED_HOST_ARTIFACTS.values())
    assert required_targets <= set(shipped_targets), (
        f"deploy.yml no longer ships: {sorted(required_targets - set(shipped_targets))}"
    )
    assert len(shipped_targets) == len(set(shipped_targets)), (
        f"deploy.yml ships a host artifact more than once: {shipped_targets}"
    )

    # All copies happen after the pull (so they come from THIS release image)
    # and before the running containers are touched (so a bad release fails
    # with the old app still serving).
    pull = text.index('docker pull "$RELEASE_IMAGE"')
    first_stop = _first_container_stop(text)
    copy_positions = [
        m.start()
        for source in REQUIRED_HOST_ARTIFACTS
        for m in re.finditer(rf"docker\s+cp\s+caddyfile-src:/app/{re.escape(source)}", text)
    ]
    assert copy_positions, "no host-artifact copies found in deploy.yml"
    assert min(copy_positions) > pull, "host artifacts are copied before the release image is pulled"
    assert max(copy_positions) < first_stop, "host artifacts are copied after the containers are stopped/replaced"


def test_shipped_artifacts_are_strict_and_executable():
    """No ``|| true`` on the required copies/chmods; failures abort the deploy."""
    text = deploy_yml()

    for source, name in REQUIRED_HOST_ARTIFACTS.items():
        strict_copy = re.compile(
            rf"if\s+!\s+docker\s+cp\s+caddyfile-src:/app/{re.escape(source)}"
            rf"\s+{re.escape(HOST_DEPLOY_DIR)}/{re.escape(name)}\s*;\s*then\s*\n"
            r"\s*echo\s+\"ERROR:[^\n]*\"\s*\n"
            r"\s*exit\s+1\s*\n"
            r"\s*fi"
        )
        assert strict_copy.search(text), (
            f"copy of {name} is not a strict error-and-exit-1 block "
            "(a swallowed copy failure ships a broken host artifact)"
        )

    # No fail-open `|| true` anywhere on the required copy/chmod machinery.
    for line in text.splitlines():
        if "caddyfile-src:/app/" in line:
            assert "|| true" not in line, f"`|| true` on a strict artifact copy line: {line.strip()}"
        if HOST_DEPLOY_DIR in line and ("docker cp" in line or "chmod" in line):
            assert "|| true" not in line, f"`|| true` on a required copy/chmod line: {line.strip()}"

    # Executable bits are part of the contract (cron and rollback invoke them).
    chmod_start = text.index("chmod +x")
    chmod_end = text.index("fi", chmod_start)
    chmod_block = text[chmod_start:chmod_end]
    assert "|| true" not in chmod_block, "chmod +x for host artifacts must be strict"
    for name in REQUIRED_HOST_ARTIFACTS.values():
        assert f"{HOST_DEPLOY_DIR}/{name}" in chmod_block, f"{name} is not chmod +x'd"
    assert "exit 1" in chmod_block, "chmod failure must abort the deploy"

    # A verification loop must assert every artifact is executable before the swap.
    loop = re.search(r"for\s+f\s+in\s+([^;]*backup\.sh[^;]*);\s*do", text)
    assert loop, "missing the [ -x ... ] verification loop over host artifacts"
    looped = set(loop.group(1).split())
    assert looped == set(REQUIRED_HOST_ARTIFACTS.values()), (
        f"[ -x ] loop does not cover every required artifact: {sorted(looped)}"
    )
    assert re.search(rf"\[\s*!\s*-x\s+\"{re.escape(HOST_DEPLOY_DIR)}/\$f\"\s*\]", text), (
        "the verification loop must test [ ! -x ... ] (not just -f)"
    )


def test_caddyfile_copy_is_strict_and_precedes_container_swap():
    """A missing/empty Caddyfile fails the deploy before containers are replaced."""
    text = deploy_yml()

    # Stage next to the target first so a failed deploy never overwrites the
    # live Caddyfile with a missing/empty one.
    staged = "/opt/reliefagent/current/.Caddyfile.deploy"
    strict_caddyfile = re.compile(
        r"if\s+!\s+docker\s+cp\s+caddyfile-src:/app/Caddyfile"
        rf"\s+{re.escape(staged)}\s*;\s*then\s*\n"
        r"\s*echo\s+\"ERROR:[^\n]*\"\s*\n"
        r"\s*exit\s+1\s*\n"
        r"\s*fi"
    )
    match = strict_caddyfile.search(text)
    assert match, "Caddyfile copy is not strict (missing/expired Caddyfile must fail the deploy)"

    for line in text.splitlines():
        if "caddyfile-src:/app/Caddyfile" in line:
            assert "|| true" not in line, f"`|| true` on the Caddyfile copy: {line.strip()}"

    assert re.search(rf"\[\s*!\s*-s\s+{re.escape(staged)}\s*\]", text), (
        "an empty Caddyfile is not rejected (and not removed) before activation"
    )
    assert re.search(
        rf"if\s+!\s+mv\s+-f\s+{re.escape(staged)}\s+/opt/reliefagent/current/Caddyfile\s*;\s*then",
        text,
    ), "the staged Caddyfile is not activated with a strict mv"
    assert match.start() < _first_container_stop(text), (
        "Caddyfile copy happens after the containers are stopped/replaced"
    )


def test_single_throwaway_source_container_is_cleaned_up():
    """The copies use one `docker create` source container (caddyfile-src pattern)."""
    text = deploy_yml()
    creates = re.findall(r"docker\s+create\s+--name\s+caddyfile-src\b", text)
    assert len(creates) == 1, f"expected exactly one source container (caddyfile-src), found {len(creates)}"
    for line in text.splitlines():
        if "docker create --name caddyfile-src" in line:
            assert "|| true" not in line, "source-container creation must fail the deploy"
    assert re.search(r"docker\s+rm\s+-f\s+caddyfile-src", text), "the throwaway source container is never removed"


# ── B7: pre-deploy backup gate ──────────────────────────────────────────────


def test_pre_deploy_backup_gate_runs_before_anything_is_replaced():
    """The host backup wrapper runs and its non-zero exit aborts the deploy."""
    text = deploy_yml()

    assert f"bash {HOST_DEPLOY_DIR}/backup.sh" in text, (
        "the pre-deploy backup gate does not run the host backup wrapper"
    )
    assert "sudo env RELEASE_SHA=" in text and f"bash {HOST_DEPLOY_DIR}/backup.sh" in text, (
        "the backup gate must run as root with RELEASE_SHA for manifest provenance"
    )
    gate = re.compile(
        rf"if\s+!\s+sudo\s+env\s+RELEASE_SHA=[^;]*?\s+bash\s+{re.escape(HOST_DEPLOY_DIR)}/backup\.sh\s+--no-offsite\s*;\s*then\s*\n"
        r"(?:\s*echo\s+\"[^\n]*\"\s*\n)+\s*exit\s+1\s*\n\s*fi"
    )
    match = gate.search(text)
    assert match, "the backup gate must exit 1 when backup.sh fails (no fail-open gate)"

    pull = text.index('docker pull "$RELEASE_IMAGE"')
    first_stop = _first_container_stop(text)
    assert match.start() > pull, (
        "backup gate runs before the release image is pulled: the new runner is "
        "shipped from that image, so the gate must run afterwards (first-deploy fix)"
    )
    assert match.start() < first_stop, "backup gate runs after the containers are stopped"

    # The gate must run AFTER the strict host-artifact shipping block, otherwise
    # it would execute last release's (potentially broken) backup.sh — exactly
    # the script whose failure this fix exists to stop.
    verification_loop = re.search(r"for\s+f\s+in\s+([^;]*backup\.sh[^;]*);\s*do", text)
    assert verification_loop and verification_loop.start() < match.start(), (
        "backup gate runs before the host artifacts are shipped/verified"
    )

    # Fresh-host skip is keyed to the volume, not to a missing wrapper: after
    # shipping the wrapper always exists.
    assert "reliefweb_db/_data/reliefweb.db" in text, (
        "fresh-host detection must check the actual DB file, not just the volume "
        "(an existing-but-empty volume would otherwise deadlock every deploy)"
    )
    assert re.search(
        r"WARNING:[^\n]*first deploy|WARNING:[^\n]*fresh host",
        text,
        re.IGNORECASE,
    ), "first-deploy skip path must print an explicit warning"
    assert f"sudo python3 {HOST_DEPLOY_DIR}/backup_status.py" in text, (
        "the deploy must surface backup health via the shipped backup_status.py"
    )
    for line in text.splitlines():
        if f"bash {HOST_DEPLOY_DIR}/backup.sh" in line:
            assert "|| true" not in line, f"backup gate is fail-open: {line.strip()}"


def test_deploy_script_timeout_covers_the_backup():
    """The backup takes minutes; the SSH script timeout must exceed 120s."""
    text = deploy_yml()
    matches = re.findall(r"script_timeout:\s*(\d+)\s*s", text)
    assert matches, "deploy.yml must set script_timeout explicitly"
    assert all(int(value) >= 900 for value in matches), (
        f"script_timeout must be >= 900s (backup takes 1-3 min); got {matches}"
    )


# ── Cron refresh and the host cron contract ─────────────────────────────────


def test_deploy_refreshes_host_cron_file():
    """deploy.yml re-runs setup-crons-docker.sh before replacing containers."""
    text = deploy_yml()
    invocation = re.compile(r"sudo\s+bash\s+/opt/reliefagent/current/deploy/setup-crons-docker\.sh")
    match = invocation.search(text)
    assert match, "deploy.yml does not refresh /etc/cron.d/reliefagent-backup"
    assert match.start() < _first_container_stop(text), "cron refresh happens after the containers are stopped/replaced"
    for line in text.splitlines():
        if "setup-crons-docker.sh" in line and "sudo bash" in line:
            assert "|| true" not in line, f"cron refresh is fail-open: {line.strip()}"


def _cron_heredoc_body(setup_text: str) -> str:
    match = re.search(
        r"cat\s*>\s*/etc/cron\.d/reliefagent-backup\s*<<\s*'EOF'\s*\n(.*?)\nEOF",
        setup_text,
        re.DOTALL,
    )
    assert match, "setup-crons-docker.sh must write /etc/cron.d/reliefagent-backup"
    return match.group(1)


def test_setup_crons_installs_exactly_one_backup_cron():
    """Only the 03:00 UTC backup cron is installed — no content-product jobs."""
    text = read(SETUP_CRONS_PATH)
    body = _cron_heredoc_body(text)

    entries = [
        line.strip()
        for line in body.splitlines()
        if line.strip()
        and not line.lstrip().startswith("#")
        and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", line.strip())
    ]
    assert len(entries) == 1, f"expected exactly one cron entry, got: {entries}"

    expected = (
        r"^0\s+3\s+\*\s+\*\s+\*\s+root\s+/opt/reliefagent/current/deploy/backup\.sh"
        r"\s+>>\s+/var/log/reliefagent/backup\.log\s+2>&1$"
    )
    assert re.match(expected, entries[0]), (
        f"backup cron is not 03:00 UTC -> host backup.sh with a logrotate-friendly log: {entries[0]}"
    )
    for marker in CONTENT_PRODUCT_CRON_MARKERS:
        assert marker not in entries[0], f"content-product job in the cron entry: {entries[0]}"
    assert "docker exec" not in body, "host cron must not `docker exec` a duplicated ingest run (container owns ingest)"

    # Only one cron.d file is ever written by this script.
    cron_files = set(re.findall(r"/etc/cron\.d/[A-Za-z0-9_.-]+", text))
    assert cron_files == {"/etc/cron.d/reliefagent-backup"}, (
        f"setup-crons-docker.sh writes unexpected cron files: {sorted(cron_files)}"
    )
    assert len(re.findall(r"^\s*\d+\s+\d+\s+\*\s+\*\s+\*\s+root\s+", text, re.MULTILINE)) == 1, (
        "more than one root cron line found in setup-crons-docker.sh"
    )


def test_setup_crons_documents_manifest_and_inline_offsite():
    """The update note: backup_run.py writes latest.json; offsite runs in-job."""
    text = read(SETUP_CRONS_PATH)
    assert "latest.json" in text, "setup-crons-docker.sh must document the backup manifest"
    assert re.search(
        r"offsite[^\n]*(same job|same invocation|no separate|no second)",
        text,
        re.IGNORECASE,
    ), "setup-crons-docker.sh must state that offsite runs inside the same backup job"


# ── rollback parity / recovery contract ─────────────────────────────────────


def _logical_commands(text: str) -> list[str]:
    """Join backslash-continued shell lines into single logical commands."""
    commands: list[str] = []
    current = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if current:
            current = f"{current} {stripped.rstrip(chr(92)).strip()}"
            if not stripped.endswith(chr(92)):
                commands.append(current)
                current = ""
            continue
        if stripped.startswith("docker run "):
            if stripped.endswith(chr(92)):
                current = stripped.rstrip(chr(92)).strip()
            else:
                commands.append(stripped)
    return commands


def _docker_run_specs(text: str) -> list[dict]:
    specs = []
    for command in _logical_commands(text):
        name = re.search(r"--name\s+(\S+)", command)
        if not name:
            continue
        env_file = re.search(r"--env-file\s+(\S+)", command)
        volumes = tuple(re.findall(r"(?:^|\s)-v\s+(\S+)", command))
        specs.append(
            {
                "name": name.group(1),
                "env_file": env_file.group(1) if env_file else None,
                "volumes": volumes,
            }
        )
    return specs


def test_rollback_uses_the_same_container_flags_as_deploy():
    """The per-role helper used by rollback recreates each deployed container."""
    deploy_main: dict[str, dict] = {}
    # deploy.yml runs each container twice: the normal run first, then the
    # failure-path rollback run (from $PREV_TAG). The first occurrence is the
    # normal deploy contract that rollback.sh must mirror.
    for spec in _docker_run_specs(deploy_yml()):
        deploy_main.setdefault(spec["name"], spec)

    rollback_text = read(FULL_ROLE_RELEASE_PATH)
    rollback_specs = {spec["name"]: spec for spec in _docker_run_specs(rollback_text)}

    for container in MANAGED_CONTAINERS:
        assert container in deploy_main, f"deploy.yml does not run {container}"
        assert container in rollback_specs, f"rollback.sh does not re-create {container}"

        expected = deploy_main[container]
        actual = rollback_specs[container]
        actual_env_file = LIVE_ENV_PATH if actual["env_file"] == '"$ENV_FILE"' else actual["env_file"]
        assert actual_env_file == expected["env_file"] == LIVE_ENV_PATH, (
            f"{container}: full-role rollback --env-file differs from deploy.yml"
        )
        actual_volumes = {
            volume.replace('"$FIREBASE_ACCOUNT"', "/opt/reliefagent/data/firebase-service-account.json")
            .replace('"$FIREBASE_CONFIG"', "/opt/reliefagent/current/static/firebase-config.js")
            .replace('"$PROPOSAL_DIR"', "/opt/reliefagent/current/proposal")
            for volume in actual["volumes"]
        }
        assert actual_volumes == set(expected["volumes"]), (
            f"{container}: rollback.sh volume set differs from deploy.yml — "
            f"missing={sorted(set(expected['volumes']) - actual_volumes)} "
            f"extra={sorted(actual_volumes - set(expected['volumes']))}"
        )


def test_rollback_never_overwrites_host_deploy_artifacts():
    """Rollback delegates to the helper and does not overwrite host tooling."""
    text = read(ROLLBACK_SH_PATH)
    helper = read(FULL_ROLE_RELEASE_PATH)
    assert "set -euo pipefail" in text and 'full_role_release.sh" rollback-previous' in text

    copy_commands = re.findall(r"docker cp[^\n]*", helper)
    assert copy_commands, "rollback.sh no longer restores its Caddyfile"
    for command in copy_commands:
        assert HOST_DEPLOY_DIR not in command, (
            f"rollback.sh copies into the host deploy dir (would undo B13): {command.strip()}"
        )

    combined = text + "\n" + helper
    assert "restore_backup.py" in combined, "rollback.sh must document that data restore is a separate procedure"
    assert re.search(r"does NOT restore|data restore is (a )?separate", combined, re.IGNORECASE), (
        "rollback.sh must state it does not restore data (recovery contract)"
    )


def test_rollback_workflow_calls_the_shipped_host_script():
    """rollback.yml calls the host rollback.sh that deploy.yml ships and guards absence."""
    text = read(ROLLBACK_YML_PATH)
    assert f"sudo bash {HOST_DEPLOY_DIR}/rollback.sh" in text, (
        "rollback.yml does not call the shipped host rollback script"
    )
    assert re.search(
        rf"\[\s*!\s*-f\s+{re.escape(HOST_DEPLOY_DIR)}/rollback\.sh\s*\]",
        text,
    ), "rollback.yml does not fail clearly when the host script is missing"


# ── B14: operator cleanup helper ────────────────────────────────────────────


def test_cleanup_env_copies_is_operator_run_and_dry_run_by_default():
    """The helper lists by default; nothing is deleted without the explicit flags."""
    text = read(CLEANUP_ENV_PATH)
    assert "OPERATOR-RUN" in text, "cleanup-env-copies.sh must document that it is operator-run"
    assert re.search(r"NOT part of the deploy", text), (
        "cleanup-env-copies.sh must document that it is not part of deploy"
    )
    assert "DRY-RUN (default)" in text, "cleanup-env-copies.sh must default to dry-run"
    assert "dry-run by default" in text.lower()

    # Delete mode is gated behind two flags; dry-run exits before any rm.
    assert re.search(r"DELETE=0", text) and re.search(r"FORCE=0", text)
    assert re.search(r'if \[ "\$DELETE" -eq 0 \]; then', text), "missing default dry-run branch"
    dry_run_exit = re.search(r'if \[ "\$DELETE" -eq 0 \]; then(.*?)exit 0', text, re.DOTALL)
    assert dry_run_exit, "the default dry-run branch must exit 0 without deleting"

    # Exactly one `rm` lives inside the guarded delete helper.
    rm_lines = [line for line in text.splitlines() if re.search(r"\brm\s+-f\b", line)]
    assert len(rm_lines) == 1, f"expected a single guarded rm, found: {rm_lines}"
    delete_helper = re.search(r"delete_candidates\(\)\s*\{(.*?)\n\}", text, re.DOTALL)
    assert delete_helper, "missing the delete_candidates helper"
    assert "rm -f" in delete_helper.group(1), "the guarded rm must live inside delete_candidates"
    force_guard = text.index('if [ "$FORCE" -eq 0 ]')
    assert force_guard < text.rindex("delete_candidates"), "delete_candidates runs before the --force guard"


def test_cleanup_env_copies_requires_delete_and_force_and_a_fresh_backup():
    """Deletion needs --delete --force and a fresh successful manifest (no jq)."""
    text = read(CLEANUP_ENV_PATH)
    assert "--delete" in text and "--force" in text
    assert re.search(
        r"--delete (alone never deletes|requires --force)|refusing to delete without --force",
        text,
    ), "--delete without --force must be refused"
    assert re.search(r'if \[ "\$FORCE" -eq 0 \]; then', text), "missing --force requirement"

    # Manifest gate: literal path, parsed by python3, no jq on the host.
    assert BACKUP_MANIFEST_PATH in text
    assert "python3 -c" in text, "manifest must be parsed with `python3 -c`"
    assert "finished_at" in text and "status" in text
    assert "fromisoformat" in text, "manifest freshness must be computed from finished_at"
    assert not re.search(r"(?:^|[|;(]|&&|\|\|)\s*jq\b", text, re.MULTILINE), (
        "no jq dependency is allowed on the production host"
    )

    # Fresh (<24 h) and successful (ok/warn) are both enforced.
    assert re.search(r"MAX_MANIFEST_AGE_HOURS=24", text)
    assert re.search(r'status not in \("ok", "warn"\)', text), "a failed backup must block deletion"
    assert re.search(r"age_hours\s*>=\s*max_age_hours", text), "the 24 h freshness window is not enforced"

    # --force may only relax the age window, never a missing/failed manifest.
    assert re.search(r"does NOT override a failed backup|never overrides a missing", text), (
        "document that --force must not override a missing/failed manifest"
    )
    assert re.search(r"overrides ONLY the 24 h freshness window", text), (
        "document that --force only relaxes the freshness window"
    )


def test_cleanup_env_copies_never_deletes_the_live_env():
    """Only .env* copies are listed/deleted; the live .env is untouchable."""
    text = read(CLEANUP_ENV_PATH)
    assert '"/opt/reliefagent/data"' in text, "must operate on /opt/reliefagent/data"
    assert '"$DATA_DIR"/.env*' in text, "must glob .env* under the data dir"
    assert 'LIVE_ENV="$DATA_DIR/.env"' in text
    assert 'if [ "$candidate" = "$LIVE_ENV" ]' in text, "the live .env is not excluded while collecting candidates"
    assert 'if [ "$file" = "$LIVE_ENV" ]' in text, "the delete path does not refuse the live .env (belt-and-braces)"
    assert re.search(r"live .*never (listed|deleted|touched)", text, re.IGNORECASE)


def test_cleanup_helper_is_not_executed_by_deploy_or_cron():
    """B14 cleanup is manual-only: deploy/cron must never invoke the helper."""
    for text, label in (
        (deploy_yml(), "deploy.yml"),
        (read(SETUP_CRONS_PATH), "setup-crons-docker.sh"),
    ):
        assert not re.search(r"(?:bash|sh)\s+[^\n]*cleanup-env-copies", text), (
            f"{label} executes cleanup-env-copies.sh; it is an operator-run helper"
        )
        assert not re.search(r"^\s*\d+\s+\d+\s+\*\s+\*\s+\*[^\n]*cleanup-env-copies", text, re.MULTILINE), (
            f"{label} installs cleanup-env-copies.sh as a cron"
        )


def test_contract_files_exist():
    """All contract files referenced above are present in the repository."""
    for path in (
        DEPLOY_YML_PATH,
        ROLLBACK_YML_PATH,
        ROLLBACK_SH_PATH,
        SETUP_CRONS_PATH,
        CLEANUP_ENV_PATH,
    ):
        assert path.is_file(), f"missing contract file: {path}"


if __name__ == "__main__":  # pragma: no cover - convenience for manual runs
    raise SystemExit(pytest.main([__file__, "-q"]))
