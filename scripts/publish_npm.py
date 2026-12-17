"""Publish one prebuilt, public npm tarball from the calling workflow."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

REGISTRY = "https://registry.npmjs.org/"
PART = r"[a-z0-9-][a-z0-9._-]*"
NUMBER = r"(?:0|[1-9][0-9]*)"


def check_inputs() -> None:
    env = os.environ
    name, version, artifact = env["INPUT_PACKAGE"], env["INPUT_VERSION"], env["INPUT_ARTIFACT"]
    if len(name) > 214 or not re.fullmatch(rf"(?:@{PART}/)?{PART}", name):
        raise ValueError("Expected a lowercase npm package name, optionally scoped")
    if not re.fullmatch(rf"{NUMBER}\.{NUMBER}\.{NUMBER}", version):
        raise ValueError("Expected a bare X.Y.Z version")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", artifact):
        raise ValueError("Invalid artifact name")
    if env["INPUT_DRY_RUN"] not in ("true", "false"):
        raise ValueError("Expected a boolean dry-run input")

    event, ref = env["GITHUB_EVENT_NAME"], env["GITHUB_REF"]
    branch = env["DEFAULT_BRANCH"]
    if event == "workflow_dispatch" and branch and ref == f"refs/heads/{branch}":
        return
    if ref == f"refs/tags/v{version}" and env.get("GITHUB_REF_PROTECTED") == "true":
        if event == "push" and env.get("TAG_CREATED") == "true" and env.get("DELETED_REF") == "false":
            return
        if event == "release" and env.get("RELEASE_ACTION") == "published":
            return
    raise ValueError("Expected a default-branch dispatch or matching protected release tag")


def check_identity(data: dict, name: str, version: str) -> None:
    if not isinstance(data, dict) or data.get("name") != name or data.get("version") != version:
        raise ValueError(f"Package name or version does not match {name}@{version}")


def check_tarball(folder: Path, name: str, version: str) -> tuple[Path, str]:
    files = list(folder.iterdir())
    if (len(files) != 1 or files[0].suffix != ".tgz" or files[0].is_symlink()
            or not files[0].is_file()):
        raise ValueError("Expected exactly one regular .tgz file at the artifact root")
    tarball = files[0]
    found = False
    with tarfile.open(tarball, "r:gz") as archive:
        for member in archive:
            parts = member.name.split("/")
            if (parts[0] != "package" or any(p in ("", ".", "..") for p in parts)
                    or "\\" in member.name or not (member.isfile() or member.isdir())):
                raise ValueError("Unsafe tar entry; use npm pack")
            if member.name != "package/package.json":
                continue
            if found or not member.isfile() or not 0 < member.size <= 1024 * 1024:
                raise ValueError("Expected a single package/package.json of at most 1 MiB")
            found = True
            manifest = json.loads(archive.extractfile(member).read().decode("utf-8"))
            check_identity(manifest, name, version)
            if manifest.get("private"):
                raise ValueError("Refusing to publish a private package")
            # npm accepts configuration from the tarball, including scoped registries.
            config = manifest.get("publishConfig", {})
            allowed = {"access": "public", "registry": REGISTRY, "tag": "latest", "provenance": True}
            if not isinstance(config, dict) or any(
                k not in allowed or v != allowed[k] for k, v in config.items()
            ):
                raise ValueError("Unsupported publishConfig for public npm")
    if not found:
        raise ValueError("Missing package/package.json")
    with tarball.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha512").digest()
    return tarball, "sha512-" + base64.b64encode(digest).decode("ascii")


def on_registry(name: str, version: str, integrity: str) -> bool:
    """Only an explicit 404 means absent. Never overwrite an unverifiable version."""
    url = f"{REGISTRY}{quote(name, safe='@')}/{version}"
    try:
        with urlopen(url, timeout=20) as response:
            data = json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    check_identity(data, name, version)
    dist = data.get("dist")
    if not isinstance(dist, dict) or dist.get("integrity") != integrity:
        raise ValueError(f"Missing or different npm SHA-512 integrity for {name}@{version}")
    return True


def npm_publish(tarball: Path, dry_run: bool) -> int:
    # No project .npmrc, ambient npm configuration, consumer paths or lifecycle hooks.
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copyfile(tarball, work / "release.tgz")
        env = {k: v for k, v in os.environ.items() if k.startswith("GITHUB_") or k in ("PATH", "CI", "RUNNER_ENVIRONMENT")}
        env.update(HOME=tmp, NPM_CONFIG_USERCONFIG=str(work / ".npmrc"))
        args = ["npm", "publish", "./release.tgz", "--ignore-scripts", "--access=public",
                f"--registry={REGISTRY}", "--loglevel=error"]
        if dry_run:
            args.append("--dry-run")
        elif token := os.environ.get("NPM_TOKEN"):
            env["NODE_AUTH_TOKEN"] = token
            (work / ".npmrc").write_text("//registry.npmjs.org/:_authToken=${NODE_AUTH_TOKEN}\n")
        else:
            for key in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
                if not os.environ.get(key):
                    raise ValueError("npm trusted publishing requires id-token: write")
                env[key] = os.environ[key]
        # npm diagnostics may contain untrusted package data or terminal commands.
        return subprocess.run(args, cwd=work, env=env, capture_output=True).returncode


def publish(folder: Path, name: str, version: str, dry_run: bool) -> None:
    tarball, integrity = check_tarball(folder, name, version)
    print(f"Verified artifact for {name}@{version}: {integrity}")
    if on_registry(name, version, integrity):
        print("Already published with identical integrity; skipping")
        return
    result = npm_publish(tarball, dry_run)
    if dry_run:
        if result:
            raise ValueError(f"npm publish --dry-run failed (exit {result})")
        print("Dry run passed; nothing published")
        return
    # Also reconcile a lost response or a concurrent publisher. Never retry the write.
    for delay in (0, 2, 4, 8, 16):
        if delay:
            time.sleep(delay)
        if on_registry(name, version, integrity):
            print(f"Verified {name}@{version} on npm")
            return
    raise ValueError(f"Could not verify publication on npm (npm publish exit {result})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-inputs", action="store_true")
    args = parser.parse_args()
    check_inputs()
    if not args.check_inputs:
        publish(Path(os.environ["RUNNER_TEMP"]) / "npm-artifact", os.environ["INPUT_PACKAGE"],
                os.environ["INPUT_VERSION"], os.environ["INPUT_DRY_RUN"] == "true")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, tarfile.TarError, EOFError) as exc:
        raise SystemExit(f"npm release failed: {exc}") from None
