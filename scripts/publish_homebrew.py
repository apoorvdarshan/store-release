"""Update one existing Homebrew recipe from a published GitHub Release. Standard library only."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.parse
from contextlib import closing

REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
RECIPE = r"(Casks|Formula)/([a-z][a-z0-9]*(?:-[a-z0-9]+)*)\.rb"
VERSION = r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}"
FILENAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}"
SHA256 = r"[0-9a-f]{64}"
SHA = r"[0-9a-f]{40}"


class Refused(Exception):
    """A safe-to-log failure; never include arbitrary response bodies or signed URLs."""


def require(condition, message: str) -> None:
    if not condition:
        raise Refused(message)


def api(path: str, token: str, body: dict | None = None) -> dict:
    # No redirects: a renamed repository requires an explicit caller change.
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "store-release",
               "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    with closing(http.client.HTTPSConnection("api.github.com", timeout=30)) as conn:
        conn.request("GET" if data is None else "PUT", f"/repos/{path}", data, headers)
        response = conn.getresponse()
        require(response.status == 200, f"GitHub API returned HTTP {response.status} for {path}; check access and retry.")
        result = json.load(response)
        require(isinstance(result, dict), "Expected a GitHub API object.")
        return result


def download_sha256(url: str, size: int) -> str:
    # Download anonymously. GitHub redirects public assets to a signed CDN URL.
    for _ in range(3):
        parts = urllib.parse.urlsplit(url)
        require(parts.scheme == "https" and parts.netloc in {"github.com", "release-assets.githubusercontent.com",
                                                            "objects.githubusercontent.com"},
                "Unexpected asset redirect.")
        with closing(http.client.HTTPSConnection(parts.netloc, timeout=60)) as conn:
            target = parts.path + (f"?{parts.query}" if parts.query else "")
            conn.request("GET", target, headers={"User-Agent": "store-release"})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = response.getheader("Location", "")
                continue
            require(response.status == 200, f"Public asset download returned HTTP {response.status}.")
            digest = hashlib.sha256()
            remaining = size
            while chunk := response.read(1024 * 1024):
                remaining -= len(chunk)
                require(remaining >= 0, "Asset exceeds its published size.")
                digest.update(chunk)
            require(remaining == 0, "Incomplete asset download.")
            return digest.hexdigest()
    raise Refused("Too many asset redirects.")


def release_digest(repo: str, version: str, asset: str, token: str) -> str:
    tag = f"v{version}"
    release = api(f"{repo}/releases/tags/{tag}", token)
    require(release.get("tag_name") == tag and release.get("draft") is False
            and release.get("prerelease") is False and release.get("published_at"),
            "Expected a published stable release for this tag.")
    matches = [a for a in release["assets"] if a["name"] == asset]
    require(len(matches) == 1, "Expected exactly one asset with that name.")
    item = matches[0]
    url = f"https://github.com/{repo}/releases/download/{tag}/{asset}"
    require(item.get("state") == "uploaded" and item.get("browser_download_url") == url,
            "Asset is unfinished or has an unexpected URL.")
    size = item.get("size")
    require(type(size) is int and 0 < size <= 2**31, "Invalid release asset size.")
    digest = item.get("digest") or ""
    require(re.fullmatch(f"sha256:{SHA256}", digest), "Missing or malformed GitHub SHA-256 digest.")
    actual = download_sha256(url, size)
    require(digest == f"sha256:{actual}", "Downloaded bytes do not match GitHub's SHA-256.")
    return actual


def update_recipe(text: str, path: str, repo: str, version: str, asset: str, digest: str) -> str:
    """Change only the quoted values of unambiguous top-level fields. Never run Ruby."""
    kind, name = re.fullmatch(RECIPE, path).groups()
    class_name = "".join(part.capitalize() for part in name.split("-"))
    header = f'cask "{name}" do' if kind == "Casks" else f"class {class_name} < Formula"
    lines = text.split("\n")
    require(lines[0] == header and text.rstrip().endswith("\nend"), "Recipe header or name does not match its path.")
    fields = {}
    for i, line in enumerate(lines):
        if re.match(r"^\s*(?:version|url|sha256|mirror|revision|head|resource|bottle|on_\w+)\b", line):
            match = re.fullmatch(r'  (version|url|sha256) "([^"]+)"', line)
            require(match and match[1] not in fields, "Unsupported, nested or duplicate recipe directive.")
            fields[match[1]] = (i, match[2])
    require("url" in fields and "sha256" in fields and (kind == "Formula" or "version" in fields),
            "Recipe lacks a required directive.")
    url = fields["url"][1]
    checksum = fields["sha256"][1]
    require(re.fullmatch(SHA256, checksum), "Expected one literal SHA-256.")
    prefix = f"https://github.com/{repo}/releases/download/v"
    require(url.startswith(prefix), "Recipe does not point to the caller's releases.")
    tag, _, filename = url.removeprefix(prefix).partition("/")
    old = fields.get("version", (None, tag))[1]
    placeholder = "#{version}"
    require(re.fullmatch(VERSION, old) and tag in (old, placeholder), "Inconsistent or unsupported recipe version.")
    require(placeholder not in url or "version" in fields, "Interpolated URL requires an explicit version.")
    require(tuple(map(int, old.split("."))) <= tuple(map(int, version.split("."))), "Refusing a downgrade.")

    # Keep the file identity: the name may be constant, interpolate version, or contain
    # one delimited literal version. Never retarget a cask to a different build or CPU.
    if placeholder in filename:
        valid = filename.count(placeholder) == 1 and filename.replace(placeholder, version) == asset
        new_filename = filename
    else:
        new_filename, count = re.subn(rf"(?<![0-9]){re.escape(old)}(?![0-9])", version, filename)
        valid = count <= 1 and new_filename == asset
    require(valid, "Recipe asset name does not match the selected release asset.")
    new_url = prefix + (placeholder if tag == placeholder else version) + "/" + new_filename
    require(old != version or checksum == digest, "Same version has different bytes; publish a new version.")
    for key, value in (("version", version), ("url", new_url), ("sha256", digest)):
        if key in fields:
            lines[fields[key][0]] = f'  {key} "{value}"'
    return "\n".join(lines)


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def read_recipe(tap: str, path: str, token: str) -> tuple[str, str, str]:
    metadata = api(tap, token)
    require(metadata.get("full_name") == tap and metadata.get("private") is False, "Expected the exact public tap.")
    branch = metadata["default_branch"]
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", branch), "Unsupported tap default branch.")
    # Contents alone can silently return a symlink's target. Require a regular blob.
    tree = api(f"{tap}/git/trees/{branch}?recursive=1", token)
    require(tree.get("truncated") is False, "Tap tree is incomplete.")
    entries = [e for e in tree["tree"] if e["path"] == path]
    require(len(entries) == 1 and entries[0]["mode"] == "100644" and entries[0]["type"] == "blob"
            and 0 < entries[0]["size"] <= 65536, "Expected one existing regular recipe under 64 KiB.")
    sha = entries[0]["sha"]
    require(re.fullmatch(SHA, sha), "Invalid recipe blob SHA.")
    blob = api(f"{tap}/git/blobs/{sha}", token)
    require(blob["encoding"] == "base64", "Unsupported blob encoding.")
    data = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
    require(blob_sha(data) == sha, "Recipe blob SHA mismatch.")
    return branch, sha, data.decode("utf-8")


def publish(env) -> None:
    repo, tap, path = env["GITHUB_REPOSITORY"], env["INPUT_TAP"], env["INPUT_PATH"]
    version = env["INPUT_VERSION"].removeprefix("v")
    asset, dry = env["INPUT_ASSET"], env["INPUT_DRY_RUN"]
    require(all(re.fullmatch(REPOSITORY, r) and r.split("/")[1] not in (".", "..") for r in (repo, tap)),
            "Expected owner/repo.")
    require(re.fullmatch(RECIPE, path) and re.fullmatch(FILENAME, asset), "Invalid recipe path or asset name.")
    require(re.fullmatch(VERSION, version), "Version must be X.Y.Z or vX.Y.Z.")
    require(dry in ("true", "false"), "dry-run must be true or false.")
    event, ref = env["GITHUB_EVENT_NAME"], env["GITHUB_REF"]
    if event == "workflow_dispatch":
        require(dry == "true" and env["DEFAULT_BRANCH"] and ref == f"refs/heads/{env['DEFAULT_BRANCH']}",
                "Dispatch is for dry runs on the default branch only.")
    else:
        created = event == "push" and env.get("TAG_CREATED") == "true" and env.get("DELETED_REF") == "false"
        published = event == "release" and env.get("RELEASE_ACTION") == "published"
        require((created or published) and env.get("GITHUB_REF_PROTECTED") == "true" and ref == f"refs/tags/v{version}",
                "Expected a protected version tag creation or published release at this exact tag.")
    token = "" if dry == "true" else env.get("TAP_TOKEN", "")
    require(dry == "true" or token.strip(), "Publishing requires TAP_TOKEN.")
    require(env["GH_TOKEN"].strip(), "Missing caller token.")
    digest = release_digest(repo, version, asset, env["GH_TOKEN"])
    branch, sha, before = read_recipe(tap, path, token)
    after = update_recipe(before, path, repo, version, asset, digest)
    print(f"{tap}:{path} on {branch} | v{version} | {asset} | sha256:{digest}")
    if before == after:
        print("Already current.")
        return
    if dry == "true":
        print("Dry run: would update this recipe.")
        return
    data = after.encode()
    endpoint = f"{tap}/contents/{path}"
    result = api(endpoint, token, {"message": f"Update {path} to {version}", "branch": branch, "sha": sha,
                                   "content": base64.b64encode(data).decode()})
    commit = result["commit"]["sha"]
    require(re.fullmatch(SHA, commit) and result["content"]["sha"] == blob_sha(data), "Unexpected update response.")
    saved = api(f"{endpoint}?ref={commit}", token)
    require(saved["type"] == "file" and saved["path"] == path and saved["encoding"] == "base64"
            and base64.b64decode(saved["content"].replace("\n", ""), validate=True) == data,
            "Committed recipe verification failed; inspect the tap before retrying.")
    print(f"Verified https://github.com/{tap}/commit/{commit}")


if __name__ == "__main__":
    try:
        publish(os.environ)
    except Refused as exc:
        sys.exit(str(exc))
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        sys.exit("Homebrew update failed: check inputs, GitHub connectivity and API responses.")
