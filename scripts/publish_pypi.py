#!/usr/bin/env python3
"""Read-only PyPI checks for a caller's sdist and wheel. See docs/pypi.md."""
from __future__ import annotations

import argparse
import email.parser
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

MAX_METADATA = 2 << 20
TAG = r"[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*"


def normalize(name: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?", name):
        raise ValueError("invalid project name")
    return re.sub(r"[-_.]+", "-", name).lower()


def metadata(data: bytes, package: str, version: str) -> None:
    if len(data) > MAX_METADATA:
        raise ValueError("oversized distribution metadata")
    headers = email.parser.BytesHeaderParser().parsebytes(data)
    names = headers.get_all("Name", [])
    if (headers.defects or len(names) != 1 or normalize(str(names[0])) != package
            or headers.get_all("Version") != [version] or len(headers.get_all("Metadata-Version", [])) != 1
            or not re.fullmatch(r"2\.[0-9]+", str(headers["Metadata-Version"]))):
        raise ValueError("invalid distribution metadata or unexpected project/version")


def member_path(name: str) -> None:
    if "\\" in name or any(part in ("", ".", "..") for part in name.removesuffix("/").split("/")):
        raise ValueError("unsafe archive member path")


def read_sdist(path: Path, stem: str) -> bytes:
    data = None
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            member_path(member.name)
            if member.isdir() and member.name == stem:
                continue
            if not member.name.startswith(stem + "/") or not (member.isfile() or member.isdir()):
                raise ValueError("unexpected sdist member")
            if member.name == f"{stem}/PKG-INFO":
                if data is not None or not member.isfile() or member.size > MAX_METADATA:
                    raise ValueError("invalid or duplicate PKG-INFO")
                with archive.extractfile(member) as handle:
                    data = handle.read(MAX_METADATA + 1)
    if data is None:
        raise ValueError("missing sdist PKG-INFO")
    return data


def read_wheel(path: Path, stem: str) -> bytes:
    with zipfile.ZipFile(path) as archive:
        infos = []
        for member in archive.infolist():
            member_path(member.orig_filename)
            if stat.S_ISLNK(member.external_attr >> 16) or member.filename != member.orig_filename:
                raise ValueError("unexpected wheel member")
            if member.filename.endswith(".dist-info/METADATA"):
                infos.append(member)
        if len(infos) != 1 or infos[0].filename != f"{stem}.dist-info/METADATA":
            raise ValueError("expected a single matching wheel METADATA")
        with archive.open(infos[0]) as handle:
            return handle.read(MAX_METADATA + 1)


def distributions(folder: Path, package: str, version: str) -> dict[str, str]:
    if normalize(package) != package or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("expected a normalized PyPI name and bare X.Y.Z version")
    stem = f"{package.replace('-', '_')}-{version}"
    wheel = rf"{re.escape(stem)}-(?:[0-9][a-zA-Z0-9_]*-)?{TAG}-{TAG}-{TAG}\.whl"
    files = sorted(folder.iterdir())
    if (folder.is_symlink() or len(files) != 2 or any(p.is_symlink() or not p.is_file() for p in files)
            or folder / f"{stem}.tar.gz" not in files or not any(re.fullmatch(wheel, p.name) for p in files)):
        raise ValueError(f"expected exactly {stem}.tar.gz and a matching wheel")
    hashes = {}
    for path in files:
        read = read_wheel if path.suffix == ".whl" else read_sdist
        metadata(read(path, stem), package, version)
        with path.open("rb") as handle:
            hashes[path.name] = hashlib.file_digest(handle, "sha256").hexdigest()
    return hashes


def manifest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode("ascii")).hexdigest()


def fetch(endpoint: str) -> dict | None:
    request = urllib.request.Request(f"https://pypi.org/{endpoint}", headers={"User-Agent": "store-release"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if not isinstance(data, dict):
        raise ValueError("invalid PyPI response")
    return data


def missing(package: str, version: str, files: dict[str, str]) -> list[str]:
    data = fetch(f"pypi/{package}/{version}/json")
    if data is None:
        return list(files)
    info = data.get("info")
    if (not isinstance(info, dict) or normalize(str(info.get("name", ""))) != package
            or info.get("version") != version or not isinstance(data.get("urls"), list) or not data["urls"]):
        raise ValueError("unexpected PyPI release metadata")
    seen = set()
    for item in data["urls"]:
        name = item.get("filename") if isinstance(item, dict) else None
        if not isinstance(name, str) or name not in files or name in seen or item.get("yanked") is not False:
            raise ValueError("unexpected, duplicate or yanked PyPI file")
        if not isinstance(item.get("digests"), dict) or item["digests"].get("sha256") != files[name]:
            raise ValueError(f"PyPI SHA-256 mismatch for {name}; do not reuse this version")
        seen.add(name)
    return [name for name in files if name not in seen]


def caller_publisher() -> dict[str, str]:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    workflow = os.getenv("GITHUB_WORKFLOW_REF", "").split("@", 1)[0]
    if not repo or not workflow.startswith(f"{repo}/.github/workflows/"):
        raise ValueError("missing caller repository or workflow identity")
    return {"kind": "GitHub", "repository": repo, "workflow": Path(workflow).name, "environment": "pypi"}


def attested(package: str, version: str, name: str, publisher: dict) -> bool:
    data = fetch(f"integrity/{package}/{version}/{name}/provenance")
    for bundle in (data or {}).get("attestation_bundles", []):
        actual = bundle.get("publisher", {})
        if bundle.get("attestations") and all(str(actual.get(k, "")).lower() == v.lower() for k, v in publisher.items()):
            return True
    return False


def verify(package: str, version: str, files: dict[str, str], publisher: dict) -> None:
    deadline = time.monotonic() + 600
    while True:
        try:
            waiting = missing(package, version, files)
            if not waiting:
                waiting = [name for name in files if not attested(package, version, name, publisher)]
            if not waiting:
                print("PyPI lists both SHA-256 digests and the expected Trusted Publisher for both files")
                return
            reason = "files or publisher attestations: " + ", ".join(waiting)
        except OSError as exc:
            reason = f"PyPI response: {exc}"
        if time.monotonic() >= deadline:
            raise ValueError(f"timed out waiting for {reason}")
        print(f"waiting for {reason}", flush=True)
        time.sleep(15)


def output(key: str, value: str) -> None:
    print(f"{key}={value}")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "plan", "verify"):
        cmd = commands.add_parser(name)
        cmd.add_argument("folder", type=Path)
        cmd.add_argument("--package", required=True)
        cmd.add_argument("--version", required=True)
        if name != "validate":
            cmd.add_argument("--manifest", required=True)
        if name == "plan":
            cmd.add_argument("--upload-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        files = distributions(args.folder, args.package, args.version)
        digest = manifest(files)
        if args.command != "validate":
            if args.manifest != digest:
                raise ValueError("distribution manifest changed after validation")
            if (os.getenv("GITHUB_EVENT_NAME") != "push" or os.getenv("GITHUB_REF") != f"refs/tags/v{args.version}"
                    or os.getenv("GITHUB_REF_PROTECTED") != "true"):
                raise ValueError("publishing requires the matching protected release tag")
        if args.command == "verify":
            verify(args.package, args.version, files, caller_publisher())
            return 0
        pending = missing(args.package, args.version, files)
        for name, sha in files.items():
            print(f"{'missing' if name in pending else 'published'}: {name}  sha256 {sha}")
        if args.command == "validate":
            output("manifest", digest)
        else:
            publisher = caller_publisher()
            if pending:
                for name in files.keys() - set(pending):
                    if not attested(args.package, args.version, name, publisher):
                        raise ValueError(f"cannot resume without the expected PyPI publisher for {name}")
            args.upload_dir.mkdir()
            for name in pending:
                shutil.copyfile(args.folder / name, args.upload_dir / name)
            output("upload", "true" if pending else "false")
        return 0
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, EOFError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
