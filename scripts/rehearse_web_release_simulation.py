import json
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(tempfile.mkdtemp(prefix="a00-web-release-sim-"))
REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from classify_release_impact import classify_paths  # noqa: E402

OLD_SHA = "a" * 40
NEW_SHA = "b" * 40
OTHER_SHA = "c" * 40
OLD_ID = "sha256:" + "1" * 64
OLDER_ID = "sha256:" + "2" * 64
NEW_ID = "sha256:" + "3" * 64
OTHER_ID = "sha256:" + "4" * 64
FULL_ID = "run-100-1-" + OLD_SHA

DOCKER = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
root=pathlib.Path(os.environ['SIM_DIR'])
statefile=root/'state.json'; log=root/'docker.log'
s=json.loads(statefile.read_text())
def save(): statefile.write_text(json.dumps(s))
def record(*args):
 with log.open('a') as f: f.write('docker '+' '.join(args)+'\n')
a=sys.argv[1:]
if not a: sys.exit(2)
cmd=a[0]
if cmd=='inspect':
 fmt=a[2] if a[1]=='--format' else ''
 name=a[-1]
 if name not in s['containers']: sys.exit(1)
 c=s['containers'][name]
 if '.Id' in fmt: print(c['id'])
 elif '.Image' in fmt: print(c['image'])
 elif '.State.Status' in fmt and '.State.Health' in fmt: print(c['status']+'|'+c['health'])
 elif '.State.Status' in fmt: print(c['status'])
 elif '.State.Health' in fmt: print(c['health'])
 elif '.RestartCount' in fmt: print(c['restarts'])
 elif '.Mounts' in fmt: print('reliefweb_db|/app/data|true|volume;chroma_data|/app/reliefweb_chroma|true|volume;')
 elif '.Config.Env' in fmt and 'json' in fmt: print(json.dumps(c['env']))
 elif '.Config.Env' in fmt: print(''.join(x+'\n' for x in c['env']))
 elif '.Config.Entrypoint' in fmt: print('null|["sh","/app/scripts/daily_scheduler.sh"]' if name=='sightline-daily-ingest' else 'null|["gunicorn"]')
 else: print('')
 sys.exit(0)
if cmd=='image' and len(a)>1 and a[1]=='inspect':
 ref=a[-1]
 images=s['images']; ident=images.get(ref, ref if ref in images else None)
 if not ident or ident not in s['image_labels']: sys.exit(1)
 fmt=a[3] if len(a)>3 and a[2]=='--format' else ''
 if '.Id' in fmt: print(ident)
 elif 'org.opencontainers.image.revision' in fmt: print(s['image_labels'][ident])
 sys.exit(0)
if cmd=='run':
 record(*a)
 if '--rm' in a:
  sys.exit(0)
 if '--name' not in a: sys.exit(2)
 name=a[a.index('--name')+1]; ref=a[-1]
 ident=s['images'].get(ref, ref)
 if name=='sightline' and ref==os.environ.get('SIM_CANDIDATE_REF') and os.environ.get('SIM_SCENARIO')=='candidate-start-fails':
  sys.exit(17)
 sha=s['image_labels'].get(ident, 'unknown')
 s['containers'][name]={'id':'container-'+name+'-'+sha[:8], 'image':ident, 'status':'running','health':'healthy','restarts':'0','env':['RELEASE_SHA='+sha], 'sha':sha}
 save(); print('container-'+name+'-'+sha[:8]); sys.exit(0)
if cmd in ('stop','rm','start','restart'):
 name=a[-1]; record(*a)
 if name in s['containers']:
  if cmd=='stop': s['containers'][name]['status']='exited'
  if cmd=='start': s['containers'][name]['status']='running'
  if cmd=='rm': del s['containers'][name]
  save()
 sys.exit(0)
record(*a)
sys.exit(0)
"""
CURL = r"""#!/usr/bin/env python3
import json, os, pathlib
s=json.loads((pathlib.Path(os.environ['SIM_DIR'])/'state.json').read_text())
c=s['containers'].get('sightline')
if not c: raise SystemExit(22)
print(json.dumps({'ok':True,'release':c['sha']}))
"""
SLEEP = "#!/bin/sh\nexit 0\n"


def run(cmd, env, timeout=20):
    return subprocess.run(cmd, cwd=REPO, env=env, text=True, capture_output=True, timeout=timeout)


def setup(case, scenario=""):
    root = HERE / case
    if root.exists():
        import shutil

        shutil.rmtree(root)
    (root / "bin").mkdir(parents=True)
    rel = root / "reliefagent"
    (rel / "data").mkdir(parents=True)
    (rel / "current/static").mkdir(parents=True)
    (rel / "current/proposal").mkdir(parents=True)
    (rel / "release-state").mkdir(parents=True)
    (rel / "data/.env").write_text("SECRET_KEY=synthetic\nRELIEFWEB_APPNAME=rehearsal\n")
    (rel / "data/firebase-service-account.json").write_text('{"synthetic":true}\n')
    (rel / "current/static/firebase-config.js").write_text("window.firebaseConfig={synthetic:true};\n")
    proposal = rel / "current/proposal"
    subprocess.run(["git", "init", "-q", str(proposal)], check=True)
    subprocess.run(
        ["git", "-C", str(proposal), "config", "user.email", "release-rehearsal@example.invalid"], check=True
    )
    subprocess.run(["git", "-C", str(proposal), "config", "user.name", "Release rehearsal"], check=True)
    (proposal / "README").write_text("synthetic proposal mount\n")
    subprocess.run(["git", "-C", str(proposal), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(proposal), "commit", "-qm", "fixture"], check=True)
    psha = subprocess.check_output(["git", "-C", str(proposal), "rev-parse", "HEAD"], text=True).strip()
    seed = (
        subprocess.check_output(
            [
                "sha256sum",
                str(rel / "data/.env"),
                str(rel / "data/firebase-service-account.json"),
                str(rel / "current/static/firebase-config.js"),
            ],
            text=True,
        )
        + f"proposal={psha}\n"
    ).encode()
    import hashlib

    fp = hashlib.sha256(seed).hexdigest()
    (rel / "release-state/runtime-config.sha256").write_text(fp + "\n")
    (rel / "release-state/full-deploy-id").write_text(FULL_ID + "\n")
    (rel / "previous_web_image").write_text(OLDER_ID + "\n")

    def meta(path, ident, sha):
        (rel / "release-state" / path).write_text(
            f"role=web\nimage_id={ident}\nrelease_sha={sha}\nconfig_version={fp}\nfull_deploy_id={FULL_ID}\nschema_compat=unchanged-by-web-only-allowlist\n"
        )

    meta("web-current.env", OLD_ID, OLD_SHA)
    meta("web-previous.env", OLDER_ID, OTHER_SHA)
    images = {
        OLD_ID: OLD_ID,
        OLDER_ID: OLDER_ID,
        NEW_ID: NEW_ID,
        OTHER_ID: OTHER_ID,
        "ghcr.io/sim/sightline:sha-" + NEW_SHA: NEW_ID,
        "ghcr.io/sim/sightline:sha-" + OLD_SHA: OLD_ID,
        "ghcr.io/sim/sightline:sha-" + OTHER_SHA: OTHER_ID,
    }
    containers = {
        "sightline": {
            "id": "container-web-old",
            "image": OLD_ID,
            "status": "running",
            "health": "healthy",
            "restarts": "0",
            "env": ["RELEASE_SHA=" + OLD_SHA],
            "sha": OLD_SHA,
        },
        "sightline-daily-ingest": {
            "id": "container-ingest-live",
            "image": OLD_ID,
            "status": "running",
            "health": "healthy",
            "restarts": "2",
            "env": ["DESKTOP_MODE=false", "SKIP_DIGESTS=1"],
            "sha": OLD_SHA,
        },
        "sightline-mcp": {
            "id": "container-mcp-live",
            "image": OLD_ID,
            "status": "running",
            "health": "healthy",
            "restarts": "0",
            "env": [],
            "sha": OLD_SHA,
        },
    }
    state = {
        "images": images,
        "image_labels": {OLD_ID: OLD_SHA, OLDER_ID: OTHER_SHA, NEW_ID: NEW_SHA, OTHER_ID: OTHER_SHA},
        "containers": containers,
    }
    (root / "state.json").write_text(json.dumps(state))
    (root / "docker.log").write_text("")
    (root / "bin/docker").write_text(DOCKER)
    (root / "bin/curl").write_text(CURL)
    (root / "bin/sleep").write_text(SLEEP)
    for f in (root / "bin/docker", root / "bin/curl", root / "bin/sleep"):
        f.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "PATH": str(root / "bin") + ":" + env["PATH"],
            "SIM_DIR": str(root),
            "SIM_SCENARIO": scenario,
            "SIM_CANDIDATE_REF": "ghcr.io/sim/sightline:sha-" + NEW_SHA,
            "SIGHTLINE_RELEASE_ROOT": str(rel),
        }
    )
    return root, rel, env, fp


def show(case, label, code, root, detail=""):
    state = json.loads((root / "state.json").read_text())
    web = state["containers"].get("sightline")
    served = web["sha"] if web else "(down)"
    scheduler = state["containers"]["sightline-daily-ingest"]
    logs = (root / "docker.log").read_text().splitlines()
    ingest_mut = [
        x
        for x in logs
        if any(
            op in x
            for op in (
                " stop sightline-daily-ingest",
                " start sightline-daily-ingest",
                " restart sightline-daily-ingest",
                " rm sightline-daily-ingest",
            )
        )
    ]
    assert not ingest_mut, f"ingest was mutated: {ingest_mut}"
    print(
        f"{label}: exit={code}; served_web_sha={served}; ingest_id={scheduler['id']}; ingest_image={scheduler['image']}; ingest_mutations={len(ingest_mut)}; {detail}"
    )
    if ingest_mut:
        print("  ingest commands:", *ingest_mut, sep="\n    ")
    return logs


def simulate_main_impact_classifier():
    repo = HERE / "impact-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "release-rehearsal@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release rehearsal"], check=True)
    (repo / "static/js").mkdir(parents=True)
    (repo / "static/js/app.js").write_text("const release = 'A';\n")
    subprocess.run(["git", "-C", str(repo), "add", "static/js/app.js"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "A baseline"], check=True)
    sha_a = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    (repo / "static/js/app.js").write_text("const release = 'B';\n")
    (repo / "templates").mkdir()
    (repo / "templates/app.html").write_text("<!-- B UI -->\n")
    subprocess.run(["git", "-C", str(repo), "add", "static/js/app.js", "templates/app.html"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "B UI only"], check=True)
    sha_b = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    docs = repo / "docs"
    docs.mkdir()
    (docs / "release.md").write_text("Unpublished documentation-only commit\n")
    subprocess.run(["git", "-C", str(repo), "add", "docs/release.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "unpublished docs D"], check=True)
    sha_docs = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    (repo / "static/js/app.js").write_text("const release = 'C';\n")
    subprocess.run(["git", "-C", str(repo), "add", "static/js/app.js"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "UI C"], check=True)
    sha_c = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    classifier = str(REPO / "scripts/classify_release_impact.py")
    b = subprocess.run(
        [sys.executable, classifier, "--base-sha", sha_a, "--target-sha", sha_b, "--requested-mode", "auto"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "release_mode=web-only" in b.stdout
    print(f"main classifier A→B: {sha_a[:8]}→{sha_b[:8]} release_mode=web-only")
    c_ui = subprocess.run(
        [sys.executable, classifier, "--base-sha", sha_b, "--target-sha", sha_c, "--requested-mode", "auto"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "release_mode=web-only" in c_ui.stdout
    print(
        f"live B → skipped docs D → UI C: classifier={c_ui.stdout.splitlines()[0]}; base={sha_b[:8]}; target={sha_c[:8]}"
    )

    (repo / "requirements.txt").write_text("shared-dependency==1\n")
    (repo / "datasources").mkdir()
    (repo / "datasources/ingest.py").write_text("# provider/source code\n")
    subprocess.run(["git", "-C", str(repo), "add", "requirements.txt", "datasources/ingest.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "unpublished shared D"], check=True)
    sha_shared = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    shared = subprocess.run(
        [sys.executable, classifier, "--base-sha", sha_b, "--target-sha", sha_shared, "--requested-mode", "auto"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "release_mode=full" in shared.stdout
    print(f"live B → skipped shared-code change: classifier={shared.stdout.splitlines()[0]}; full deploy selected")
    return repo, sha_a, sha_b, sha_docs, sha_c


def simulate_web_after_skipped_docs(sha_a, sha_b, sha_docs, sha_c):
    root, rel, env, fp = setup("live-B-after-docs")
    candidate_id = "sha256:" + "5" * 64
    candidate_ref = "ghcr.io/sim/sightline:sha-" + sha_c
    state = json.loads((root / "state.json").read_text())
    state["images"][candidate_ref] = candidate_id
    state["image_labels"][candidate_id] = sha_c
    state["containers"]["sightline"].update(id="container-web-B", image=NEW_ID, env=["RELEASE_SHA=" + sha_b], sha=sha_b)
    (root / "state.json").write_text(json.dumps(state))
    (rel / "previous_web_image").write_text(OLD_ID + "\n")
    (rel / "release-state/web-current.env").write_text(
        f"role=web\nimage_id={NEW_ID}\nrelease_sha={sha_b}\nconfig_version={fp}\nfull_deploy_id={FULL_ID}\n"
        "schema_compat=unchanged-by-web-only-allowlist\n"
    )
    (rel / "release-state/web-previous.env").write_text(
        f"role=web\nimage_id={OLD_ID}\nrelease_sha={sha_a}\nconfig_version={fp}\nfull_deploy_id={FULL_ID}\n"
        "schema_compat=unchanged-by-web-only-allowlist\n"
    )
    result = run(["bash", str(REPO / "deploy/web_release.sh"), candidate_ref, sha_c, sha_b, "doc-gap-run"], env)
    show(
        "live-B-after-docs",
        "web_release after skipped docs commit",
        result.returncode,
        root,
        f"classifier base={sha_b[:8]} (D={sha_docs[:8]} skipped); candidate={sha_c[:8]}",
    )
    state = json.loads((root / "state.json").read_text())
    log = (root / "docker.log").read_text()
    assert result.returncode == 0, result.stdout + result.stderr
    assert state["containers"]["sightline"]["sha"] == sha_c
    assert state["containers"]["sightline-daily-ingest"]["id"] == "container-ingest-live"
    assert state["containers"]["sightline-daily-ingest"]["image"] == OLD_ID
    assert "docker stop sightline-daily-ingest" not in log
    print(
        f"actual web entrypoint: serving web=C/{sha_c[:8]}, ingest=A/{OLD_SHA[:8]} id=container-ingest-live, MCP=A/{OLD_SHA[:8]}, ingest_stops=0"
    )


def simulate_same_sha_new_web_image_refused():
    root, rel, env, fp = setup("same-web-sha-new-image")
    candidate_id = "sha256:" + "6" * 64
    candidate_ref = "ghcr.io/sim/sightline:rebuilt-same-sha"
    state = json.loads((root / "state.json").read_text())
    state["images"][candidate_ref] = candidate_id
    state["image_labels"][candidate_id] = NEW_SHA
    state["containers"]["sightline"].update(
        id="container-web-B", image=NEW_ID, env=["RELEASE_SHA=" + NEW_SHA], sha=NEW_SHA
    )
    (root / "state.json").write_text(json.dumps(state))
    (rel / "previous_web_image").write_text(OLD_ID + "\n")
    (rel / "release-state/web-current.env").write_text(
        f"role=web\nimage_id={NEW_ID}\nrelease_sha={NEW_SHA}\nconfig_version={fp}\nfull_deploy_id={FULL_ID}\n"
        "schema_compat=unchanged-by-web-only-allowlist\n"
    )
    (rel / "release-state/web-previous.env").write_text(
        f"role=web\nimage_id={OLD_ID}\nrelease_sha={OLD_SHA}\nconfig_version={fp}\nfull_deploy_id={FULL_ID}\n"
        "schema_compat=unchanged-by-web-only-allowlist\n"
    )
    result = run(
        ["bash", str(REPO / "deploy/web_release.sh"), candidate_ref, NEW_SHA, NEW_SHA, "same-sha-rebuild"], env
    )
    stops = (root / "docker.log").read_text().count("docker stop sightline\n")
    show(
        "same-web-sha-new-image",
        "web same-SHA image rebuild",
        result.returncode,
        root,
        f"candidate_image={candidate_id}; web_stop_count={stops}; policy=fail-closed",
    )
    state = json.loads((root / "state.json").read_text())
    assert result.returncode != 0
    assert state["containers"]["sightline"]["image"] == NEW_ID
    assert state["containers"]["sightline"]["sha"] == NEW_SHA
    assert state["containers"]["sightline-daily-ingest"]["image"] == OLD_ID
    assert stops == 0


def simulate_same_sha_main_repeat_from_live_sha():
    repo = HERE / "same-sha-main-repeat-impact"
    if repo.exists():
        import shutil

        shutil.rmtree(repo)
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "release-rehearsal@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release rehearsal"], check=True)
    (repo / "static").mkdir()
    (repo / "static/app.js").write_text("const release = 'B';\n")
    subprocess.run(["git", "-C", str(repo), "add", "static/app.js"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "B UI release"], check=True)
    sha_b = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    classifier = str(REPO / "scripts/classify_release_impact.py")

    def classify(mode):
        return subprocess.run(
            [sys.executable, classifier, "--base-sha", sha_b, "--target-sha", sha_b, "--requested-mode", mode],
            cwd=repo,
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    automatic_mode = classify("auto")
    assert "release_mode=web-only" in automatic_mode

    root, rel, env, _fp = setup("same-sha-main-repeat-runtime")
    state = json.loads((root / "state.json").read_text())
    candidate_ref = "ghcr.io/sim/sightline:sha-" + sha_b
    state["images"][candidate_ref] = NEW_ID
    state["image_labels"][NEW_ID] = sha_b
    state["containers"]["sightline"].update(id="container-web-B", image=NEW_ID, env=["RELEASE_SHA=" + sha_b], sha=sha_b)
    (root / "state.json").write_text(json.dumps(state))
    (rel / "release-state/web-current.env").write_text(
        f"role=web\nimage_id={NEW_ID}\nrelease_sha={sha_b}\nconfig_version={_fp}\nfull_deploy_id={FULL_ID}\n"
        "schema_compat=unchanged-by-web-only-allowlist\n"
    )
    (rel / "release-state/web-previous.env").write_text(
        f"role=web\nimage_id={OLD_ID}\nrelease_sha={OLD_SHA}\nconfig_version={_fp}\nfull_deploy_id={FULL_ID}\n"
        "schema_compat=unchanged-by-web-only-allowlist\n"
    )

    # This is the exact workflow branch: web-only classification invokes the
    # web entrypoint with the live web SHA as BASE_SHA.
    repeated = run(["bash", str(REPO / "deploy/web_release.sh"), candidate_ref, sha_b, sha_b, "main-retry"], env)
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    state = json.loads((root / "state.json").read_text())
    log = (root / "docker.log").read_text()
    assert state["containers"]["sightline"]["sha"] == sha_b
    assert state["containers"]["sightline-daily-ingest"]["id"] == "container-ingest-live"
    assert state["containers"]["sightline-daily-ingest"]["image"] == OLD_ID
    assert state["containers"]["sightline-mcp"]["image"] == OLD_ID
    assert "docker stop " not in log
    print(
        f"main same-SHA retry: live/base={sha_b[:8]} target={sha_b[:8]} classifier=web-only; "
        f"web/ingest/MCP={sha_b[:8]}/{OLD_SHA[:8]}/{OLD_SHA[:8]}; stops=0/0/0"
    )

    # A rebuilt image for the same commit is an explicit safe failure through
    # the selected web entrypoint; it must not cascade into the full path.
    rebuilt_id = "sha256:" + "6" * 64
    rebuilt_ref = "ghcr.io/sim/sightline:rebuilt-same-sha-" + sha_b
    state["images"][rebuilt_ref] = rebuilt_id
    state["image_labels"][rebuilt_id] = sha_b
    (root / "state.json").write_text(json.dumps(state))
    rebuilt = run(["bash", str(REPO / "deploy/web_release.sh"), rebuilt_ref, sha_b, sha_b, "main-retry-rebuilt"], env)
    assert rebuilt.returncode != 0
    assert "same Git SHA has a different image identity" in rebuilt.stderr
    assert "docker stop " not in (root / "docker.log").read_text()
    state = json.loads((root / "state.json").read_text())
    assert state["containers"]["sightline"]["sha"] == sha_b
    assert state["containers"]["sightline-daily-ingest"]["id"] == "container-ingest-live"
    print(f"same-SHA rebuilt image: web_release exit={rebuilt.returncode}; B/A/A retained; stops=0/0/0")

    # Explicit operator intent bypasses automatic no-change classification and
    # remains on the full-role path; capture proves the full entrypoint is live.
    explicit_full = classify("full")
    assert "release_mode=full" in explicit_full
    capture = run(["bash", str(REPO / "deploy/full_role_release.sh"), "capture"], env)
    assert capture.returncode == 0, capture.stdout + capture.stderr
    saved = (rel / "release-state/full-previous.env").read_text()
    assert f"web_image={NEW_ID}" in saved
    assert f"ingest_image={OLD_ID}" in saved
    assert f"mcp_image={OLD_ID}" in saved
    print("explicit release_mode=full: classifier=full; full-role capture accepted B/A/A baseline")


def main():
    script = str(REPO / "deploy/web_release.sh")
    rollback = str(REPO / "deploy/rollback.sh")
    _, sha_a, sha_b, sha_docs, sha_c = simulate_main_impact_classifier()
    simulate_web_after_skipped_docs(sha_a, sha_b, sha_docs, sha_c)
    simulate_same_sha_new_web_image_refused()
    simulate_same_sha_main_repeat_from_live_sha()
    # Normal main flow: A -> UI-only B deploys the web role.
    mode = classify_paths(["static/js/app.js", "templates/app.html"], "auto")
    assert mode == "web-only"
    print(f"main impact A→B: release_mode={mode}")
    root, rel, env, fp = setup("success")
    r = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-main-B-1"], env)
    show("success", "web update", r.returncode, root)
    if r.returncode:
        print("STDOUT:", r.stdout, "STDERR:", r.stderr)
    assert (
        r.returncode == 0 and json.loads((root / "state.json").read_text())["containers"]["sightline"]["sha"] == NEW_SHA
    )
    stops_before = (root / "docker.log").read_text().count("docker stop sightline\n")
    marker_before = (rel / "release-state/last-web-promotion-id").read_text().strip()
    repeated = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-main-B-2"], env)
    stops_after = (root / "docker.log").read_text().count("docker stop sightline\n")
    marker_after = (rel / "release-state/last-web-promotion-id").read_text().strip()
    show(
        "success",
        "duplicate B main run",
        repeated.returncode,
        root,
        f"web stop count before={stops_before}, after={stops_after}; MCP state checked; promotion marker={marker_after}",
    )
    assert repeated.returncode == 0 and stops_before == stops_after and marker_before == marker_after
    state = json.loads((root / "state.json").read_text())
    state["containers"]["sightline-mcp"]["health"] = "unhealthy"
    (root / "state.json").write_text(json.dumps(state))
    unhealthy_mcp = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-main-B-3"], env)
    stops_after_unhealthy = (root / "docker.log").read_text().count("docker stop sightline\n")
    show(
        "success",
        "duplicate B with unhealthy MCP",
        unhealthy_mcp.returncode,
        root,
        f"web stop count remains {stops_after_unhealthy}; MCP unhealthy blocks no-op",
    )
    assert unhealthy_mcp.returncode != 0 and stops_after_unhealthy == stops_after
    # Shared dependency C is classified onto the existing full-role branch.
    mode = classify_paths(["requirements.txt", "datasources/ingest.py"], "auto")
    assert mode == "full"
    print(f"main impact common C: release_mode={mode} (full deploy branch)")
    # candidate start failure; helper must restore previous image
    root, rel, env, fp = setup("candidate-fails", "candidate-start-fails")
    r = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-candidate-fail"], env)
    show("candidate-fails", "candidate start failure", r.returncode, root, "restored previous web")
    assert (
        r.returncode != 0 and json.loads((root / "state.json").read_text())["containers"]["sightline"]["sha"] == OLD_SHA
    )
    # public check failure is modeled by successful candidate plus the workflow rollback step
    root, rel, env, fp = setup("external-fails")
    r = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-external-fails"], env)
    assert r.returncode == 0
    rr = run(["bash", rollback, "--role", "web"], env)
    show(
        "external-fails",
        "external verification failure → web rollback",
        rr.returncode,
        root,
        "workflow rollback step simulated",
    )
    assert (
        rr.returncode == 0
        and json.loads((root / "state.json").read_text())["containers"]["sightline"]["sha"] == OLD_SHA
    )
    # manual rollback to the exact persisted previous image
    root, rel, env, fp = setup("manual")
    r = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-manual"], env)
    assert r.returncode == 0
    rr = run(["bash", rollback, "--role", "web", OLD_ID], env)
    show("manual", "manual rollback", rr.returncode, root, "explicit target equals recorded previous image")
    assert (
        rr.returncode == 0
        and json.loads((root / "state.json").read_text())["containers"]["sightline"]["sha"] == OLD_SHA
    )
    # mismatched target must fail before web stop
    root, rel, env, fp = setup("wrong-target")
    r = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-wrong-target"], env)
    assert r.returncode == 0
    before = (root / "docker.log").read_text().count("docker stop sightline\n")
    rr = run(["bash", rollback, "--role", "web", OTHER_ID], env)
    after = (root / "docker.log").read_text().count("docker stop sightline\n")
    show("wrong-target", "wrong rollback target", rr.returncode, root, f"web stop count before={before}, after={after}")
    assert (
        rr.returncode != 0
        and before == after
        and json.loads((root / "state.json").read_text())["containers"]["sightline"]["sha"] == NEW_SHA
    )
    # full deploy marker changed: abort before stopping web
    root, rel, env, fp = setup("intervening-full")
    r = run(["bash", script, "ghcr.io/sim/sightline:sha-" + NEW_SHA, NEW_SHA, OLD_SHA, "run-full-intervened"], env)
    assert r.returncode == 0
    (rel / "release-state/full-deploy-id").write_text("run-101-1-" + NEW_SHA + "\n")
    before = (root / "docker.log").read_text().count("docker stop sightline\n")
    rr = run(["bash", rollback, "--role", "web"], env)
    after = (root / "docker.log").read_text().count("docker stop sightline\n")
    show(
        "intervening-full",
        "full deploy intervened",
        rr.returncode,
        root,
        f"web stop count before={before}, after={after}",
    )
    assert (
        rr.returncode != 0
        and before == after
        and json.loads((root / "state.json").read_text())["containers"]["sightline"]["sha"] == NEW_SHA
    )
    print(f"simulation artifacts: {HERE}")


if __name__ == "__main__":
    main()
