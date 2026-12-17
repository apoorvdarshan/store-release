"""Publish a stable release from an already-tested caller artifact, never running its contents."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def assets(folder: Path) -> dict[str, str]:
    result = {}
    for path in sorted(folder.iterdir()):
        if (path.is_symlink() or not path.is_file() or not path.stat().st_size
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", path.name)):
            raise ValueError("expected a flat directory of non-empty assets with safe file names")
        with path.open("rb") as stream:
            result[path.name] = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    if not result:
        raise ValueError("empty release artifact")
    return result


def lookup(endpoint: str) -> dict | None:
    response = subprocess.run(["gh", "api", endpoint], text=True, capture_output=True)
    if response.returncode:
        if "(HTTP 404)" in response.stderr:
            return None
        raise ValueError("GitHub read failed: " + endpoint)
    return json.loads(response.stdout)


def tag_commit(repo: str, tag: str) -> str | None:
    ref = lookup(f"repos/{repo}/git/ref/tags/{tag}")
    if ref is None:
        return None
    obj = ref["object"]
    if obj["type"] == "tag":
        obj = lookup(f"repos/{repo}/git/tags/{obj['sha']}")["object"]
    if obj["type"] != "commit":
        raise ValueError("tag does not identify a commit")
    return obj["sha"]


def verify(release: dict, tag: str, expected: dict[str, str]) -> None:
    if release["draft"] or release["prerelease"] or release["tag_name"] != tag:
        raise ValueError("expected a published stable release for this tag")
    actual = {a["name"]: a.get("digest") for a in release["assets"] if a["state"] == "uploaded"}
    if len(release["assets"]) != len(expected) or actual != expected:
        raise ValueError("release files or digests differ; refusing to replace assets")
    print("Verified", release["html_url"])


def publish(folder: Path, version: str, repo: str, commit: str, dry_run: bool) -> None:
    if not re.fullmatch(r"(0|[1-9]\d*)(\.(0|[1-9]\d*)){2}", version, re.ASCII):
        raise ValueError("expected X.Y.Z")
    tag = "v" + version
    expected = assets(folder)
    current = tag_commit(repo, tag)
    if current and current != commit:
        raise ValueError("existing tag points to a different commit")
    endpoint = f"repos/{repo}/releases/tags/{tag}"
    release = lookup(endpoint)
    if release:
        if current != commit:
            raise ValueError("release has no matching tag")
        verify(release, tag, expected)
        return
    if dry_run:
        print(f"Would publish {repo} {tag} at {commit} with {len(expected)} assets")
        return
    args = ["gh", "release", "create", tag, "--repo", repo, "--target", commit,
            "--title", tag, "--generate-notes"]
    if current:
        args.append("--verify-tag")
    # A network error may arrive after publication. Read back before deciding success.
    subprocess.run([*args, *(str(folder / name) for name in expected)], check=False)
    release = lookup(endpoint)
    if not release or tag_commit(repo, tag) != commit:
        raise ValueError("could not verify the published release and commit")
    verify(release, tag, expected)


if __name__ == "__main__":
    try:
        publish(Path(sys.argv[1]), os.environ["VERSION"], os.environ["GITHUB_REPOSITORY"],
                os.environ["GITHUB_SHA"], os.environ.get("DRY_RUN") != "false")
    except ValueError as error:
        sys.exit(f"error: {error}")
