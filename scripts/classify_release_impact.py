#!/usr/bin/env python3
"""Choose the narrow web-only release path for allowlisted UI changes."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

UI_PREFIXES = ("static/", "templates/")
NON_RUNTIME_PREFIXES = ("docs/", "LICENSES/")
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def is_ui_only(paths: list[str]) -> bool:
    runtime_paths = [path for path in paths if not path.startswith(NON_RUNTIME_PREFIXES) and not path.endswith(".md")]
    return bool(runtime_paths) and all(
        path.startswith(UI_PREFIXES) and path != "static/firebase-config.js" for path in runtime_paths
    )


def classify_paths(paths: list[str], requested_mode: str) -> str:
    if requested_mode == "full":
        return "full"
    ui_only = is_ui_only(paths)
    if requested_mode == "web-only" and not ui_only:
        raise ValueError("web-only requested, but the diff contains shared, provider, config, schema, or unknown paths")
    if not paths:
        if requested_mode == "web-only":
            raise ValueError("web-only release has no changed files")
        # An automatic main retry at the exact live SHA must reach the web
        # entrypoint, which can verify the candidate image and scheduler/MCP
        # health without swapping roles. A rebuilt image for that same SHA is
        # rejected there; an explicit full request still takes the full path.
        return "web-only"
    if not any(not path.startswith(NON_RUNTIME_PREFIXES) and not path.endswith(".md") for path in paths):
        if requested_mode == "web-only":
            raise ValueError("web-only release has no runtime UI changes")
        return "full"
    return "web-only" if ui_only else "full"


def changed_paths(base_sha: str, target_sha: str) -> list[str]:
    subprocess.run(
        ["git", "cat-file", "-e", f"{base_sha}^{{commit}}"],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, target_sha],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    result = subprocess.run(
        # A rename from shared code into a UI directory must still see the
        # shared source path. Disable rename collapsing so moves appear as a
        # deletion plus an addition and both sides influence impact.
        ["git", "diff", "--no-renames", "--name-only", "-z", base_sha, target_sha],
        check=True,
        stdout=subprocess.PIPE,
    )
    return [path for path in result.stdout.decode().split("\0") if path]


def classify(base_sha: str, target_sha: str, requested_mode: str) -> tuple[str, list[str]]:
    if requested_mode == "full":
        return "full", []

    base_is_valid = bool(SHA_RE.fullmatch(base_sha)) and set(base_sha) != {"0"}
    target_is_valid = bool(SHA_RE.fullmatch(target_sha))
    if not base_is_valid or not target_is_valid:
        if requested_mode == "web-only":
            raise ValueError("web-only release requires valid base and target commit SHAs")
        return "full", []

    try:
        paths = changed_paths(base_sha, target_sha)
    except subprocess.CalledProcessError as exc:
        if requested_mode == "web-only":
            raise ValueError("web-only base SHA must be an ancestor of the target and present in checkout") from exc
        return "full", []

    return classify_paths(paths, requested_mode), paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-sha", default=os.getenv("BASE_SHA", ""))
    parser.add_argument("--target-sha", default=os.getenv("TARGET_SHA", ""))
    parser.add_argument("--requested-mode", choices=("auto", "full", "web-only"), default="auto")
    parser.add_argument("--github-output", default=os.getenv("GITHUB_OUTPUT", ""))
    args = parser.parse_args()

    try:
        mode, paths = classify(args.base_sha, args.target_sha, args.requested_mode)
    except ValueError as exc:
        print(f"release impact classification failed: {exc}", file=sys.stderr)
        return 1

    print(f"release_mode={mode}")
    print(f"base_sha={args.base_sha}")
    if paths:
        print(f"changed_files={len(paths)}")
    if mode == "web-only":
        print("impact: UI allowlist only; deploy web role")
    else:
        print("impact: full-role release required")
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as output:
            output.write(f"release_mode={mode}\n")
            output.write(f"base_sha={args.base_sha}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
