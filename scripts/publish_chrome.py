#!/usr/bin/env python3
"""Validate a Chrome extension ZIP and check its store status. See docs/chrome.md."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import urllib.request
import zipfile
import zlib
from pathlib import Path

API = "https://chromewebstore.googleapis.com"
MAX_ZIP = 128 << 20


def version_key(value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){0,3}", value):
        raise ValueError("expected a Chrome version with one to four numeric components")
    parts = tuple(map(int, value.split(".")))
    if not 0 < max(parts) <= 65535:
        raise ValueError("invalid Chrome version")
    return parts + (0,) * (4 - len(parts))


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def package(path: Path, version: str) -> bytes:
    version_key(version)
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular ZIP file")
    with path.open("rb") as handle:
        data = handle.read(MAX_ZIP + 1)
    if len(data) > MAX_ZIP or not data.startswith(b"PK\x03\x04"):
        raise ValueError("expected a ZIP up to 128 MiB")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set()
        total = 0
        for entry in archive.infolist():
            name = entry.orig_filename.removesuffix("/")
            total += entry.file_size
            if (entry.orig_filename != entry.filename or "\\" in name or ":" in name
                    or any(p in ("", ".", "..") for p in name.split("/"))
                    or name.casefold() in names or entry.flag_bits & 1
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or total > 512 << 20):
                raise ValueError("unsafe, duplicate, oversized or unsupported ZIP entry")
            names.add(name.casefold())
        if "manifest.json" not in archive.namelist() or archive.getinfo("manifest.json").file_size > 1 << 20:
            raise ValueError("expected a root manifest.json up to 1 MiB")
        if archive.testzip() is not None:
            raise ValueError("invalid ZIP checksum")
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"), object_pairs_hook=unique)
        if (not isinstance(manifest, dict) or manifest.get("manifest_version") != 3
                or not isinstance(manifest.get("name"), str) or not manifest["name"].strip()
                or manifest.get("version") != version):
            raise ValueError("expected a named Manifest V3 extension with the requested version")
    return data


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(name: str, action: str, data: bytes | None = None) -> dict:
    token = os.environ.get("CWS_ACCESS_TOKEN", "")
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError("set CWS_ACCESS_TOKEN to a short-lived OAuth access token")
    upload = action == "upload"
    url = f"{API}{'/upload' if upload else ''}/v2/{name}:{action}"
    if upload:
        url += "?uploadType=media"
    headers = {"Authorization": "Bearer " + token}
    if data is not None:
        headers["Content-Type"] = "application/zip" if upload else "application/json"
    req = urllib.request.Request(url, data, headers)
    with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as response:
        result = json.loads(response.read(1 << 20), object_pairs_hook=unique)
    if (not isinstance(result, dict) or result.get("name") != name
            or result.get("itemId") != name.split("/")[-1] or "error" in result):
        raise ValueError("unexpected Chrome publisher, item or response")
    return result


def revision(value: dict) -> tuple[str, str, int | None]:
    channels = value.get("distributionChannels") if isinstance(value, dict) else None
    if not isinstance(channels, list) or len(channels) != 1 or not isinstance(channels[0], dict):
        raise ValueError("expected one unambiguous distribution channel")
    version = channels[0].get("crxVersion")
    version_key(version)
    return value.get("state"), version, channels[0].get("deployPercentage")


def status(name: str, version: str) -> str:
    result = request(name, "fetchStatus")
    if any(result.get(k, False) is not False for k in ("warned", "takenDown")):
        raise ValueError("inspect the item's store policy status")
    live = None
    if "publishedItemRevisionStatus" in result:
        state, live, percent = revision(result["publishedItemRevisionStatus"])
        if state != "PUBLISHED" or type(percent) is not int or percent != 100:
            raise ValueError("not a full public rollout")
    if "lastAsyncUploadState" in result and result["lastAsyncUploadState"] != "SUCCEEDED":
        return "draft-unknown"
    if "submittedItemRevisionStatus" in result:
        state, pending, _ = revision(result["submittedItemRevisionStatus"])
        if pending != version or state not in ("PENDING_REVIEW", "STAGED") or (
                live is not None and version_key(pending) <= version_key(live)):
            raise ValueError("conflicting or unknown submission; inspect the dashboard")
        return "pending" if state == "PENDING_REVIEW" else "staged"
    if live == version:
        return "public"
    if live is not None and version_key(version) <= version_key(live):
        raise ValueError("version is older than or equivalent to the public version")
    if "lastAsyncUploadState" in result or live is None:
        return "draft-unknown"
    return "unsubmitted"


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--publisher-id", required=True)
    parser.add_argument("--item-id", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--zip", required=True, type=Path)
    parser.add_argument("--submit", action="store_true")
    parser.add_argument("--intent", help="exact publication intent from the read-only check")
    parser.add_argument("--state-dir", type=Path, help="existing durable directory for upload attempts")
    args = parser.parse_args(argv)
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", args.publisher_id)
            or not re.fullmatch(r"[a-p]{32}", args.item_id)):
        raise ValueError("invalid publisher or item ID")
    name = f"publishers/{args.publisher_id}/items/{args.item_id}"
    data = package(args.zip, args.version)
    digest = hashlib.sha256(data).hexdigest()
    intent = f"publish:{args.publisher_id}:{args.item_id}:{args.version}:{digest}"
    if args.submit and (args.intent != intent or not args.state_dir or not args.state_dir.is_dir()):
        raise ValueError("--submit requires the exact --intent and an existing --state-dir")
    current = status(name, args.version)
    print(f"version={args.version} sha256={digest} status={current}", flush=True)
    if current in ("public", "pending", "staged"):
        return
    if current == "draft-unknown":
        raise ValueError("cannot identify the draft or previous upload; inspect the dashboard")
    if not args.submit:
        print(f"intent={intent}")
        return

    # A lost response may leave an uploaded draft invisible to fetchStatus.
    canonical = ".".join(map(str, version_key(args.version)))
    marker = args.state_dir / f"{args.item_id}-{canonical}.attempt"
    try:
        with marker.open("x", encoding="ascii") as handle:
            handle.write(intent + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        raise ValueError("upload already attempted; inspect Chrome before retrying") from None
    upload = request(name, "upload", data)
    if upload.get("uploadState") != "SUCCEEDED" or upload.get("crxVersion") != args.version:
        raise ValueError("upload not confirmed for this version; inspect the draft")
    print("status=uploaded-draft", flush=True)
    payload = json.dumps({"publishType": "DEFAULT_PUBLISH", "blockOnWarnings": True}).encode()
    result = request(name, "publish", payload)
    state = result.get("state")
    if state not in ("PENDING_REVIEW", "PUBLISHED") or result.get("warningInfo"):
        raise ValueError("submission unconfirmed; inspect the dashboard")
    verified = status(name, args.version)
    if verified != "public" and not (verified == "pending" and state == "PENDING_REVIEW"):
        raise ValueError("submission could not be verified; repeat only the status check")
    print(f"status={verified}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        # Never echo HTTP response bodies, credentials or archive-controlled diagnostics.
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        raise SystemExit(f"Chrome check failed: {reason}; verify status before any retry") from None
