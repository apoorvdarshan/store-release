"""Homebrew release verification, recipe boundaries and GitHub API round trips, offline."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("publish_homebrew", ROOT / "scripts/publish_homebrew.py")
brew = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(brew)

REPO, TAP = "owner/tool", "owner/homebrew-tools"
PATH, ASSET = "Casks/my-tool.rb", "tool-1.10.0.zip"
PREFIX = f"https://github.com/{REPO}/releases/download/"
URL = f"{PREFIX}v1.10.0/{ASSET}"
PAYLOAD = b"release bytes"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
OLD = "b" * 64
CASK = f'''cask "my-tool" do
  version "1.9.0"
  sha256 "{OLD}"

  url "{PREFIX}v#{{version}}/tool-#{{version}}.zip"
  app "My Tool.app"
end
'''
UPDATED = CASK.replace("1.9.0", "1.10.0").replace(OLD, DIGEST)
ENV = {"GITHUB_REPOSITORY": REPO, "INPUT_TAP": TAP, "INPUT_PATH": PATH,
       "INPUT_VERSION": "1.10.0", "INPUT_ASSET": ASSET, "INPUT_DRY_RUN": "false",
       "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.10.0", "TAG_CREATED": "true", "DELETED_REF": "false",
       "GITHUB_REF_PROTECTED": "true", "GH_TOKEN": "caller", "TAP_TOKEN": "tap"}


def encode(text):
    return base64.b64encode(text.encode()).decode()


def response(data, status=200):
    result = io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
    result.status = status
    return result


class HomebrewTests(unittest.TestCase):
    def setUp(self):
        self.item = {"name": ASSET, "state": "uploaded", "browser_download_url": URL,
                     "digest": "sha256:" + DIGEST, "size": len(PAYLOAD)}
        self.release = {"tag_name": "v1.10.0", "prerelease": False, "draft": False,
                        "published_at": "2026-01-01T00:00:00Z", "assets": [self.item]}
        self.sha = brew.blob_sha(CASK.encode())
        self.entry = {"path": PATH, "mode": "100644", "type": "blob", "sha": self.sha, "size": len(CASK)}
        self.commit = "a" * 40
        self.saved = {"type": "file", "path": PATH, "encoding": "base64", "content": encode(UPDATED)}
        self.result = {"commit": {"sha": self.commit}, "content": {"sha": brew.blob_sha(UPDATED.encode())}}
        self.routes = {
            f"{REPO}/releases/tags/v1.10.0": self.release,
            TAP: {"full_name": TAP, "private": False, "default_branch": "stable"},
            f"{TAP}/git/trees/stable?recursive=1": {"truncated": False, "tree": [self.entry]},
            f"{TAP}/git/blobs/{self.sha}": {"encoding": "base64", "content": encode(CASK)},
            f"{TAP}/contents/{PATH}": self.result,
            f"{TAP}/contents/{PATH}?ref={self.commit}": self.saved,
        }
        self.writes = []
        self.requests = []
        self.redirect = "https://release-assets.githubusercontent.com/blob?signature=temporary"
        self.payload = PAYLOAD
        self.write_status = 200

    def connect(self, host, timeout):
        conn = Mock()

        def request(method, target, body=None, headers=None):
            self.requests.append((host, method, target, headers.get("Authorization")))
            if host == "api.github.com":
                key = target.removeprefix("/repos/")
                status = 200
                if method == "PUT":
                    self.writes.append(json.loads(body))
                    status = self.write_status
                reply = response(self.routes[key], status)
            elif host == "github.com":
                self.assertEqual("https://github.com" + target, URL)
                reply = response(b"", 302)
                reply.getheader = lambda *args: self.redirect
            else:
                self.assertEqual(host, "release-assets.githubusercontent.com")
                reply = response(self.payload)
            conn.getresponse.return_value = reply
        conn.request.side_effect = request
        return conn

    def publish(self, **changes):
        with patch.object(brew.http.client, "HTTPSConnection", side_effect=self.connect), redirect_stdout(io.StringIO()) as log:
            brew.publish({**ENV, **changes})
            return log.getvalue()

    def test_workflow(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/publish-homebrew.yml").read_text())
        self.assertEqual(list(workflow[True]), ["workflow_call"])
        call = workflow[True]["workflow_call"]
        self.assertEqual({k for k, v in call["inputs"].items() if v.get("required")}, {"version", "tap", "path", "asset"})
        self.assertIs(call["inputs"]["dry-run"]["default"], True)
        self.assertEqual(call["inputs"]["dry-run"]["type"], "boolean")
        self.assertIs(call["secrets"]["TAP_TOKEN"]["required"], False)
        job = workflow["jobs"]["publish-homebrew"]
        self.assertEqual(job["permissions"], {"contents": "read"})
        checkout, setup, run = job["steps"]
        self.assertEqual(checkout["with"]["repository"], "${{ job.workflow_repository }}")
        self.assertEqual(checkout["with"]["ref"], "${{ job.workflow_sha }}")
        self.assertIs(checkout["with"]["persist-credentials"], False)
        self.assertNotIn("secrets.", str([checkout, setup]))
        self.assertIn("!inputs.dry-run", run["env"]["TAP_TOKEN"])
        self.assertEqual(run["run"], "python3 -I -u .store-release/scripts/publish_homebrew.py")

    def test_update_and_verify_with_scoped_credentials(self):
        log = self.publish(INPUT_VERSION="v1.10.0")
        self.assertIn(f"https://github.com/{TAP}/commit/{self.commit}", log)
        self.assertNotIn("signature", log)
        self.assertEqual(self.writes, [{"message": f"Update {PATH} to 1.10.0", "branch": "stable",
                                        "sha": self.sha, "content": encode(UPDATED)}])
        self.assertEqual(self.requests[-1][2], f"/repos/{TAP}/contents/{PATH}?ref={self.commit}")
        for host, method, target, auth in self.requests:
            if host != "api.github.com":
                self.assertIsNone(auth)
            elif target.startswith(f"/repos/{TAP}"):
                self.assertEqual(auth, "Bearer tap")
            else:
                self.assertEqual(auth, "Bearer caller")

    def test_dry_run_and_idempotence(self):
        self.assertIn("Dry run", self.publish(INPUT_DRY_RUN="true", GITHUB_EVENT_NAME="workflow_dispatch",
                                              DEFAULT_BRANCH="main", GITHUB_REF="refs/heads/main", TAP_TOKEN=""))
        self.assertFalse(any(auth == "Bearer tap" for *_, auth in self.requests))
        sha = self.entry["sha"] = brew.blob_sha(UPDATED.encode())
        self.routes[f"{TAP}/git/blobs/{sha}"] = self.saved
        self.assertIn("Already current", self.publish(GITHUB_EVENT_NAME="release", RELEASE_ACTION="published"))
        self.assertEqual(self.writes, [])

    def test_bad_context_or_input_never_contacts_github(self):
        for changes in ({"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_EVENT_NAME": "pull_request_target"},
                        {"GITHUB_EVENT_NAME": "release", "RELEASE_ACTION": "edited"}, {"TAG_CREATED": "false"},
                        {"DELETED_REF": "true"}, {"GITHUB_REF_PROTECTED": "false"}, {"GITHUB_REF": "refs/tags/v1.10.1"},
                        {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch", "DEFAULT_BRANCH": "main"},
                        {"GITHUB_REF": "refs/heads/test", "GITHUB_EVENT_NAME": "workflow_dispatch",
                         "DEFAULT_BRANCH": "main", "INPUT_DRY_RUN": "true"},
                        {"TAP_TOKEN": ""}, {"GH_TOKEN": ""}, {"INPUT_DRY_RUN": "0"},
                        {"INPUT_TAP": "owner/.."}, {"INPUT_TAP": "owner/r?x=y"}, {"INPUT_ASSET": "../x"},
                        {"INPUT_PATH": "Casks/../other.rb"}, {"INPUT_PATH": ".github/workflows/ci.yml"},
                        {"INPUT_VERSION": "1.0.0-rc.1"}, {"INPUT_VERSION": "01.10.0"}):
            with self.subTest(changes=changes), self.assertRaises(brew.Refused):
                self.publish(**changes)
        self.assertEqual(self.requests, [])

    def test_invalid_release_or_asset(self):
        for obj, changes in ((self.release, {"draft": True}), (self.release, {"prerelease": True}),
                             (self.release, {"tag_name": "v1.10.1"}), (self.release, {"published_at": None}),
                             (self.release, {"assets": []}), (self.release, {"assets": [self.item] * 2}),
                             (self.item, {"digest": None}), (self.item, {"digest": "sha256:" + OLD}),
                             (self.item, {"state": "open"}), (self.item, {"browser_download_url": URL + "?foo"}),
                             (self.item, {"size": 1}), (self.item, {"size": 500})):
            with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(brew.Refused):
                self.publish()
        self.assertEqual(self.writes, [])

    def test_redirect_and_symlink_refused(self):
        with patch.object(self, "redirect", "https://github.com.example.org/file"), self.assertRaises(brew.Refused):
            self.publish()
        with patch.dict(self.entry, {"mode": "120000"}), self.assertRaises(brew.Refused):
            self.publish()
        with patch.dict(self.routes[f"{TAP}/git/blobs/{self.sha}"], {"content": encode(UPDATED)}), self.assertRaises(brew.Refused):
            self.publish()
        self.assertEqual(self.writes, [])

    def test_no_blind_retry_or_unverified_success(self):
        self.write_status = 409
        with self.assertRaisesRegex(brew.Refused, "409"):
            self.publish()
        self.assertEqual(len(self.writes), 1)
        self.write_status = 200
        self.saved["content"] = encode(CASK)
        with self.assertRaisesRegex(brew.Refused, "verification failed"):
            self.publish()
        self.assertEqual(len(self.writes), 2)

    def test_formula_literal_url_preserves_install_code(self):
        formula = (f'class MyTool < Formula\n  url "{PREFIX}v1.9.0/tool-1.9.0.zip"\n'
                   f'  sha256 "{OLD}"\n\n  def install\n    bin.install "my-tool"\n  end\nend\n')
        for text, asset in ((formula, ASSET), (formula.replace("tool-1.9.0.zip", "tool.zip"), "tool.zip")):
            self.assertEqual(brew.update_recipe(text, "Formula/my-tool.rb", REPO, "1.10.0", asset, DIGEST),
                             text.replace("1.9.0", "1.10.0").replace(OLD, DIGEST))

    def test_unrelated_ambiguous_or_stale_recipe(self):
        for text in (CASK.replace(REPO, "owner/another"), CASK.replace("my-tool", "other"),
                     CASK.replace("tool-#", "tool-arm64-#"), CASK.replace("#{version}", "#{arch}"),
                     CASK.replace("1.9.0", "2.0.0"), CASK.replace("1.9.0", "1.10.0"),
                     CASK.replace(f'"{OLD}"', ":no_check"), CASK.replace("  app", "  sha256 :no_check\n  app"),
                     CASK.replace("  app", "    url 'other'\n  app"), CASK.replace("  app", "  on_arm do\n  app")):
            with self.subTest(text=text), self.assertRaises(brew.Refused):
                brew.update_recipe(text, PATH, REPO, "1.10.0", ASSET, DIGEST)


if __name__ == "__main__":
    unittest.main()
