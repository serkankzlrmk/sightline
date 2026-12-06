#!/usr/bin/env python3
"""Exercise full-role capture and automatic/manual rollback without Docker."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[1]
HELPER = REPO / "deploy" / "full_role_release.sh"
ROLES = {"sightline": "web", "sightline-daily-ingest": "ingest", "sightline-mcp": "mcp"}
IMAGES = {letter: f"sha256:{letter.lower() * 64}" for letter in "ABC"}
REBUILT_C_ID = "sha256:" + "d" * 64
SHAS = {letter: letter.lower() * 40 for letter in "ABC"}

FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
root=pathlib.Path(os.environ["SIM_DIR"]); p=root/"state.json"; log=root/"docker.log"; s=json.loads(p.read_text()); a=sys.argv[1:]
def save(): p.write_text(json.dumps(s))
def rec():
 with log.open("a") as f: f.write("docker "+" ".join(a)+"\n")
def image_arg():
 for x in a:
  if x in s["image_labels"]: return x
 return ""
cmd=a[0]
if cmd=="inspect":
 name=a[-1]
 if name not in s["containers"]: sys.exit(1)
 c=s["containers"][name]; fmt=a[2] if len(a)>2 and a[1]=="--format" else ""
 if ".State.Status" in fmt and ".State.Health" in fmt:
  seq=s.get("health_sequences",{}).get(name,[])
  n=s.setdefault("health_reads",{}).get(name,0)
  if seq:
   c["health"]=seq[min(n,len(seq)-1)]; s["health_reads"][name]=n+1; save()
  print(c["status"]+"|"+c["health"])
 elif ".State.Status" in fmt: print(c["status"])
 elif ".State.Health" in fmt: print(c["health"])
 elif ".Image" in fmt: print(c["image"])
 elif ".Config.Env" in fmt and "json" in fmt: print(json.dumps(c["env"]))
 elif ".Config.Env" in fmt: print("".join(x+"\n" for x in c["env"]))
 else: print(c["id"])
 sys.exit(0)
if cmd=="image" and a[1]=="inspect":
 ref=a[-1]; ident=s["images"].get(ref,ref)
 if ident not in s["image_labels"]: sys.exit(1)
 fmt=a[3] if len(a)>3 and a[2]=="--format" else ""
 print(ident if ".Id" in fmt else s["image_labels"][ident]); sys.exit(0)
if a[:2]==["image","ls"]:
 repo=a[-1]
 for tag,ident in s["images"].items():
  if tag.startswith(repo+":"): print(tag,ident)
 sys.exit(0)
if a[:2]==["image","rm"]:
 rec(); tag=a[-1]; ident=s["images"].pop(tag)
 if not any(v==ident and k!=ident for k,v in s["images"].items()):
  s["image_labels"].pop(ident,None)
 save(); sys.exit(0)
if cmd=="run":
 rec(); name=a[a.index("--name")+1]; ident=image_arg()
 sha=next((x.split("=",1)[1] for x in a if x.startswith("RELEASE_SHA=")),s["image_labels"][ident])
 health=s.get("run_health",{}).get(name,"healthy")
 s["containers"][name]={"id":"container-"+name+"-"+sha[:8],"image":ident,"status":"running","health":health,"env":["RELEASE_SHA="+sha],"sha":sha}; save(); print("ok"); sys.exit(0)
if cmd in ("stop","rm"):
 rec()
 for name in a[1:]:
  name=name.removeprefix("-f")
  if name in s["containers"]:
   if cmd=="stop": s["containers"][name]["status"]="exited"
   else: del s["containers"][name]
 save(); sys.exit(0)
if cmd in ("create","cp","restart"):
 rec(); print("ok"); sys.exit(0)
rec(); sys.exit(0)
"""

FAKE_CURL = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
s=json.loads((pathlib.Path(os.environ["SIM_DIR"])/"state.json").read_text())
if "5001" in sys.argv[-1]:
 c=s["containers"].get("sightline")
 if not c or c["status"]!="running": sys.exit(22)
 print('{"ok":true,"release":"'+c["sha"]+'"}')
elif "8000" in sys.argv[-1]:
 c=s["containers"].get("sightline-mcp")
 if not c or c["status"]!="running": sys.exit(22)
"""
FAKE_SLEEP = "#!/bin/sh\nexit 0\n"


def setup(base: pathlib.Path, suffix: str):
    root = base / suffix
    (root / "bin").mkdir(parents=True)
    release = root / "release"
    (release / "data").mkdir(parents=True)
    (release / "current" / "static").mkdir(parents=True)
    proposal = release / "current" / "proposal"
    proposal.mkdir(parents=True)
    (proposal / "README").write_text("synthetic proposal mount\n")
    subprocess.run(["git", "init", "-q", str(proposal)], check=True)
    subprocess.run(["git", "-C", str(proposal), "config", "user.email", "release-sim@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(proposal), "config", "user.name", "Release rehearsal"], check=True)
    subprocess.run(["git", "-C", str(proposal), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(proposal), "commit", "-qm", "fixture"], check=True)
    (release / "data" / ".env").write_text("SYNTHETIC=1\n")
    (release / "data" / "firebase-service-account.json").write_text('{"synthetic":true}\n')
    (release / "current" / "static" / "firebase-config.js").write_text("synthetic\n")
    (release / "current" / "Caddyfile").write_text("synthetic\n")
    images = {ident: ident for ident in IMAGES.values()}
    state = {
        "images": images,
        "image_labels": {IMAGES[k]: SHAS[k] for k in IMAGES},
        "containers": {},
    }
    state["image_labels"][REBUILT_C_ID] = SHAS["C"]
    state["images"]["ghcr.io/sim/sightline:rebuilt-same-sha"] = REBUILT_C_ID
    for name, role in ROLES.items():
        version = "B" if role == "web" else "A"
        state["containers"][name] = {
            "id": f"container-{role}-{version}",
            "image": IMAGES[version],
            "status": "running",
            "health": "healthy",
            "env": ["RELEASE_SHA=" + SHAS[version]],
            "sha": SHAS[version],
        }
    (root / "state.json").write_text(json.dumps(state))
    (root / "docker.log").write_text("")
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL), ("sleep", FAKE_SLEEP)):
        path = root / "bin" / name
        path.write_text(body)
        path.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {"PATH": str(root / "bin") + ":" + env["PATH"], "SIM_DIR": str(root), "SIGHTLINE_RELEASE_ROOT": str(release)}
    )
    return root, release, env


def call(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(HELPER), *args], env=env, text=True, capture_output=True, check=False)


def versions(root: pathlib.Path) -> dict[str, str]:
    state = json.loads((root / "state.json").read_text())
    return {
        ROLES[name]: state["image_labels"][container["image"]][0].upper()
        for name, container in state["containers"].items()
        if name in ROLES
    }


def scenario(base: pathlib.Path, name: str, manual: bool, health_mode: str = "healthy") -> None:
    root, release, env = setup(base, name)
    captured = call("capture", env=env)
    assert captured.returncode == 0, captured.stdout + captured.stderr
    state = json.loads((root / "state.json").read_text())
    for service in ROLES:
        role = ROLES[service]
        state["containers"][service].update(
            image=IMAGES["C"], sha=SHAS["C"], env=["RELEASE_SHA=" + SHAS["C"]], id=f"container-{role}-C"
        )
    (root / "state.json").write_text(json.dumps(state))
    if manual:
        promoted = call("promote", SHAS["C"], "full-run-control", env=env)
        assert promoted.returncode == 0, promoted.stdout + promoted.stderr
        state = json.loads((root / "state.json").read_text())
        if health_mode == "starting-to-healthy":
            state["run_health"] = {
                "sightline": "healthy",
                "sightline-daily-ingest": "starting",
                "sightline-mcp": "starting",
            }
            state["health_sequences"] = {
                "sightline": ["healthy"],
                "sightline-daily-ingest": ["starting", "healthy"],
                "sightline-mcp": ["starting", "healthy"],
            }
        elif health_mode == "timeout":
            state["run_health"] = {
                "sightline": "healthy",
                "sightline-daily-ingest": "starting",
                "sightline-mcp": "starting",
            }
            state["health_sequences"] = {
                "sightline": ["healthy"],
                "sightline-daily-ingest": ["starting"],
                "sightline-mcp": ["starting"],
            }
        elif health_mode == "mcp-unhealthy-http-ok":
            state["run_health"] = {**{role: "healthy" for role in ROLES}, "sightline-mcp": "unhealthy"}
        (root / "state.json").write_text(json.dumps(state))
        result = call("rollback-if-promoted", "full-run-control", env=env)
    else:
        state = json.loads((root / "state.json").read_text())
        state["containers"]["sightline-mcp"]["health"] = "unhealthy"
        (root / "state.json").write_text(json.dumps(state))
        deploy_gate = call("wait-healthy", SHAS["C"], env=env)
        assert deploy_gate.returncode != 0, "unhealthy candidate MCP should fail the deployment health gate"
        result = call("restore-previous", env=env)
    should_succeed = health_mode in ("healthy", "starting-to-healthy")
    assert (result.returncode == 0) == should_succeed, result.stdout + result.stderr
    expected = {"web": "B", "ingest": "A", "mcp": "A"}
    actual = versions(root)
    assert actual == expected, f"{name}: expected {expected}, got {actual}"
    state = json.loads((root / "state.json").read_text())
    log = (root / "docker.log").read_text()
    assert all(state["containers"][role]["status"] == "running" for role in ROLES)
    before = release / "release-state" / "full-previous.env"
    recorded = before.read_text()
    saved = "C" if manual and result.returncode == 0 else "B"
    saved_ingest = "C" if manual and result.returncode == 0 else "A"
    assert f"web_image={IMAGES[saved]}" in recorded
    assert f"ingest_image={IMAGES[saved_ingest]}" in recorded
    assert f"mcp_image={IMAGES[saved_ingest]}" in recorded
    stopped = "docker stop sightline sightline-daily-ingest sightline-mcp" in log
    started = all(f"--name {service}" in log for service in ROLES)
    print(
        f"{name}: deploy_gate_rc={deploy_gate.returncode if not manual else 0}; rollback_rc={result.returncode}; serving_web=B/{SHAS['B'][:8]} ingest=A/{SHAS['A'][:8]} mcp=A/{SHAS['A'][:8]}; per_role_stop={stopped}; per_role_start={started}; health_mode={health_mode}"
    )


def no_change_then_failed_external_check(base: pathlib.Path) -> None:
    root, release, env = setup(base, "healthy-noop-external-failure")
    state = json.loads((root / "state.json").read_text())
    for name in ROLES:
        state["containers"][name].update(image=IMAGES["C"], sha=SHAS["C"], env=["RELEASE_SHA=" + SHAS["C"]])
    (root / "state.json").write_text(json.dumps(state))
    proposal = release / "current" / "proposal"
    proposal_sha = subprocess.check_output(["git", "-C", str(proposal), "rev-parse", "HEAD"], text=True).strip()
    config_data = (
        subprocess.check_output(
            [
                "sha256sum",
                str(release / "data" / ".env"),
                str(release / "data" / "firebase-service-account.json"),
                str(release / "current" / "static" / "firebase-config.js"),
            ],
            text=True,
        )
        + f"proposal={proposal_sha}\n"
    )
    config = hashlib.sha256(config_data.encode()).hexdigest()
    state_dir = release / "release-state"
    state_dir.mkdir()
    (state_dir / "last-full-deploy-sha").write_text(SHAS["C"] + "\n")
    (state_dir / "runtime-config.sha256").write_text(config + "\n")
    (state_dir / "last-full-promotion-id").write_text("prior-run\n")
    no_op = subprocess.run(
        ["bash", str(HELPER), "already-current", IMAGES["C"], SHAS["C"]], env=env, text=True, capture_output=True
    )
    assert no_op.returncode == 0, no_op.stdout + no_op.stderr

    # Run the actual public verifier against an intentionally unreachable URL,
    # then exercise the workflow's rollback entry point.
    external = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "post_deploy_verify.py"),
            "--base-url",
            "http://127.0.0.1:1",
            "--json",
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    assert external.returncode == 1, external.stdout + external.stderr

    # The actual rollback entry point must gate on this attempt's promotion marker.
    external = subprocess.run(
        ["bash", str(HELPER), "rollback-if-promoted", "this-run"], env=env, text=True, capture_output=True
    )
    assert external.returncode == 0, external.stdout + external.stderr
    assert "skipping automatic rollback" in external.stdout
    assert "docker stop" not in (root / "docker.log").read_text()
    assert versions(root) == {"web": "C", "ingest": "C", "mcp": "C"}
    print(
        "healthy no-op + actual public verifier unreachable: verifier_rc=1; workflow_failure=1; web/ingest/MCP=C; role_stops=0"
    )


def deploy_health_gate_scenarios(base: pathlib.Path) -> None:
    root, _, env = setup(base, "deploy-health-starting")
    state = json.loads((root / "state.json").read_text())
    state["health_sequences"] = {
        "sightline": ["healthy"],
        "sightline-daily-ingest": ["starting", "healthy"],
        "sightline-mcp": ["starting", "healthy"],
    }
    (root / "state.json").write_text(json.dumps(state))
    result = call("wait-healthy", SHAS["B"], env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "attempt 3/30" in result.stdout
    print("deploy health (web ready; ingest/MCP starting→healthy): passed on attempt 3/30")

    root, _, env = setup(base, "deploy-health-timeout")
    state = json.loads((root / "state.json").read_text())
    state["health_sequences"] = {
        "sightline": ["healthy"],
        "sightline-daily-ingest": ["starting"],
        "sightline-mcp": ["starting"],
    }
    (root / "state.json").write_text(json.dumps(state))
    result = call("wait-healthy", SHAS["B"], env=env)
    assert result.returncode != 0, "three roles stuck at starting must time out"
    assert "health timed out" in result.stderr
    print("deploy health timeout: failed closed after 30/30 polls")

    root, _, env = setup(base, "deploy-mcp-unhealthy-http-ok")
    state = json.loads((root / "state.json").read_text())
    state["containers"]["sightline-mcp"]["health"] = "unhealthy"
    (root / "state.json").write_text(json.dumps(state))
    http = subprocess.run([str(root / "bin" / "curl"), "-sf", "http://127.0.0.1:8000/healthz"], env=env)
    assert http.returncode == 0, "fixture ensures the MCP endpoint responds over HTTP"
    result = call("wait-healthy", SHAS["B"], env=env)
    assert result.returncode != 0, "HTTP success must not override unhealthy Docker state"
    print("deploy MCP unhealthy + HTTP 200: failed closed")


def identity_scenario(base: pathlib.Path) -> None:
    root, release, env = setup(base, "same-sha-new-image")
    proposal = release / "current" / "proposal"
    proposal_sha = subprocess.check_output(["git", "-C", str(proposal), "rev-parse", "HEAD"], text=True).strip()
    config_data = (
        subprocess.check_output(
            [
                "sha256sum",
                str(release / "data" / ".env"),
                str(release / "data" / "firebase-service-account.json"),
                str(release / "current" / "static" / "firebase-config.js"),
            ],
            text=True,
        )
        + f"proposal={proposal_sha}\n"
    )
    config = hashlib.sha256(config_data.encode()).hexdigest()
    state = json.loads((root / "state.json").read_text())
    for name in ROLES:
        state["containers"][name].update(image=IMAGES["C"], sha=SHAS["C"], env=["RELEASE_SHA=" + SHAS["C"]])
    (root / "state.json").write_text(json.dumps(state))
    state_dir = release / "release-state"
    state_dir.mkdir()
    (state_dir / "last-full-deploy-sha").write_text(SHAS["C"] + "\n")
    (state_dir / "runtime-config.sha256").write_text(config + "\n")

    same_artifact = subprocess.run(
        ["bash", str(HELPER), "already-current", IMAGES["C"], SHAS["C"]], env=env, text=True, capture_output=True
    )
    assert same_artifact.returncode == 0, same_artifact.stdout + same_artifact.stderr
    log_before = (root / "docker.log").read_text()

    rebuilt = subprocess.run(
        ["bash", str(HELPER), "already-current", "ghcr.io/sim/sightline:rebuilt-same-sha", SHAS["C"]],
        env=env,
        text=True,
        capture_output=True,
    )
    assert rebuilt.returncode != 0, "new image identity with same Git SHA must not be treated as a no-op"
    state = json.loads((root / "state.json").read_text())
    state["containers"]["sightline-mcp"]["health"] = "unhealthy"
    (root / "state.json").write_text(json.dumps(state))
    unhealthy_mcp = subprocess.run(
        ["bash", str(HELPER), "already-current", IMAGES["C"], SHAS["C"]], env=env, text=True, capture_output=True
    )
    assert unhealthy_mcp.returncode != 0, "unhealthy MCP must prevent an already-current decision"
    assert (root / "docker.log").read_text() == log_before, "no-op checks must not mutate any role"
    print(
        f"same-sha identity: same image {IMAGES['C'][-8:]} stayed current; rebuilt image {REBUILT_C_ID[-8:]} was not skipped; unhealthy MCP blocked no-op"
    )


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="a00-full-role-") as temp:
        base = pathlib.Path(temp)
        scenario(base, "automatic-failed-C", manual=False)
        scenario(base, "manual-rollback-C", manual=True)
        scenario(base, "rollback-starting-to-healthy", manual=True, health_mode="starting-to-healthy")
        scenario(base, "rollback-health-timeout", manual=True, health_mode="timeout")
        scenario(base, "rollback-mcp-unhealthy-http-ok", manual=True, health_mode="mcp-unhealthy-http-ok")
        deploy_health_gate_scenarios(base)
        no_change_then_failed_external_check(base)
        identity_scenario(base)


if __name__ == "__main__":
    main()
