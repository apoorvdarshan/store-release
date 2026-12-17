"""Hermetic tests of the npm publication job, with fake registry responses and npm."""
from __future__ import annotations

import base64
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("publish_npm", ROOT / "scripts/publish_npm.py")
npm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(npm)

NAME, VERSION = "@example/widget", "1.2.3"
IDENTITY = {"name": NAME, "version": VERSION}
INPUTS = {"INPUT_PACKAGE": NAME, "INPUT_VERSION": VERSION, "INPUT_ARTIFACT": "npm-dist",
          "INPUT_DRY_RUN": "false", "GITHUB_EVENT_NAME": "workflow_dispatch", "DEFAULT_BRANCH": "main",
          "GITHUB_REF": "refs/heads/main"}
TAG = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.2.3", "GITHUB_REF_PROTECTED": "true",
       "TAG_CREATED": "true", "DELETED_REF": "false"}


def response(**fields):
    return io.BytesIO(json.dumps(IDENTITY | fields).encode())


def error(code=404):
    return HTTPError("https://registry.npmjs.org/", code, "registry error", {}, None)


class PublishNpmTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tarball = self.folder / "a package.tgz"
        self.pack()
        self.integrity = "sha512-" + base64.b64encode(hashlib.sha512(self.tarball.read_bytes()).digest()).decode()
        self.enterContext(patch.dict(os.environ, INPUTS, clear=True))
        self.get = self.enterContext(patch.object(npm, "urlopen"))
        self.run = self.enterContext(patch.object(npm.subprocess, "run"))
        self.run.return_value.returncode = 0
        self.enterContext(patch.object(npm.time, "sleep"))

    def pack(self, paths=("package/package.json",), **fields):
        body = json.dumps(IDENTITY | fields).encode()
        with tarfile.open(self.tarball, "w:gz") as archive:
            for path in paths:
                info = tarfile.TarInfo(path)
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))

    def publish(self, dry_run=False):
        npm.publish(self.folder, NAME, VERSION, dry_run)

    def exact(self):
        return response(dist={"integrity": self.integrity})

    def test_workflow(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/publish-npm.yml").read_text())
        self.assertEqual(list(workflow[True]), ["workflow_call"])
        call = workflow[True]["workflow_call"]
        self.assertEqual({k for k, v in call["inputs"].items() if v.get("required")},
                         {"version", "artifact", "package"})
        self.assertIs(call["inputs"]["dry-run"]["default"], True)
        self.assertEqual(call["inputs"]["dry-run"]["type"], "boolean")
        self.assertIs(call["secrets"]["NPM_TOKEN"]["required"], False)
        job = workflow["jobs"]["publish"]
        self.assertEqual(job["permissions"], {"contents": "read", "actions": "read", "id-token": "write"})
        checkout, check, setup, download, run = job["steps"]
        self.assertEqual(checkout["with"]["repository"], "${{ job.workflow_repository }}")
        self.assertEqual(checkout["with"]["ref"], "${{ job.workflow_sha }}")
        self.assertIs(checkout["with"]["persist-credentials"], False)
        self.assertIn("--check-inputs", check["run"])
        self.assertIs(setup["with"]["package-manager-cache"], False)
        self.assertEqual(download["with"], {"name": "${{ inputs.artifact }}",
                                            "path": "${{ runner.temp }}/npm-artifact", "digest-mismatch": "error"})
        self.assertNotIn("secrets.", str(job["steps"][:-1]))
        self.assertIn("!inputs.dry-run", run["env"]["NPM_TOKEN"])
        self.assertEqual(run["run"], "python3 -I -u .store-release/scripts/publish_npm.py")

    def test_source_and_input_checks(self):
        for valid in ({}, TAG, TAG | {"GITHUB_EVENT_NAME": "release", "RELEASE_ACTION": "published"}):
            with self.subTest(valid=valid), patch.dict(os.environ, valid):
                npm.check_inputs()
        for invalid in ({"GITHUB_EVENT_NAME": "pull_request_target"}, {"GITHUB_EVENT_NAME": "pull_request"},
                        {"GITHUB_REF": "refs/heads/other"}, {"GITHUB_EVENT_NAME": "push"},
                        TAG | {"GITHUB_REF": "refs/tags/v1.2.4"}, TAG | {"GITHUB_REF_PROTECTED": "false"},
                        TAG | {"TAG_CREATED": "false"}, TAG | {"DELETED_REF": "true"},
                        TAG | {"GITHUB_EVENT_NAME": "release", "RELEASE_ACTION": "edited"},
                        {"INPUT_DRY_RUN": ""}, {"INPUT_PACKAGE": "../bad"}, {"INPUT_ARTIFACT": ""},
                        *({"INPUT_VERSION": v} for v in ("v1.2.3", "1.2.3-beta", "1.02.3", "1.2.3\n"))):
            with self.subTest(invalid=invalid), patch.dict(os.environ, invalid), self.assertRaises(ValueError):
                npm.check_inputs()

    def test_artifact_must_be_one_regular_tarball(self):
        extra = self.folder / "extra"
        extra.touch()
        with self.assertRaises(ValueError):
            self.publish()
        self.tarball.unlink()
        with self.assertRaises(ValueError):
            self.publish()
        self.tarball.symlink_to(extra)
        extra.unlink()
        with self.assertRaises(ValueError):
            self.publish()
        self.get.assert_not_called()
        self.run.assert_not_called()

    def test_bad_packages_never_reach_registry_or_cli(self):
        for fields in ({"name": "other"}, {"version": "2.0.0"}, {"private": True},
                       {"publishConfig": {"@example:registry": "https://example.invalid"}},
                       {"paths": ["package/index.js"]}, {"paths": ["package/package.json"] * 2},
                       {"paths": ["package/package.json", "package/../.npmrc"]}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.pack(**fields)
                self.publish()
        self.get.assert_not_called()
        self.run.assert_not_called()

    def test_dry_run_uses_no_credentials_or_lifecycle_scripts(self):
        self.pack(scripts={"prepublishOnly": "exit 1"})
        os.environ.update(NPM_TOKEN="unused", ACTIONS_ID_TOKEN_REQUEST_TOKEN="unused",
                          ACTIONS_ID_TOKEN_REQUEST_URL="unused", NPM_CONFIG_REGISTRY="unused")
        self.get.side_effect = [error()]
        self.publish(True)
        self.get.assert_called_once_with("https://registry.npmjs.org/@example%2Fwidget/1.2.3", timeout=20)
        args, kw = self.run.call_args
        self.assertEqual(args[0][:3], ["npm", "publish", "./release.tgz"])
        self.assertIn("--dry-run", args[0])
        self.assertIn("--ignore-scripts", args[0])
        self.assertNotIn("unused", kw["env"].values())
        self.assertFalse(Path(kw["cwd"]).exists())
        self.get.side_effect = [error()]
        self.run.return_value.returncode = 1
        with self.assertRaisesRegex(ValueError, "dry-run failed"):
            self.publish(True)

    def test_skip_exact_and_fail_closed_before_publish(self):
        self.get.side_effect = [self.exact(), response(name="other"), response(version="1.0.0"),
                                response(), response(dist={"integrity": "other"}), error(403), error(500)]
        self.publish()
        for _ in range(4):
            with self.assertRaises(ValueError):
                self.publish()
        for _ in range(2):
            with self.assertRaises(HTTPError):
                self.publish()
        self.run.assert_not_called()

    def test_oidc_and_delayed_visibility(self):
        os.environ.update(ACTIONS_ID_TOKEN_REQUEST_TOKEN="test", ACTIONS_ID_TOKEN_REQUEST_URL="url")
        self.get.side_effect = [error(), error(), self.exact()]
        self.publish()
        self.assertEqual(self.get.call_count, 3)
        self.run.assert_called_once()
        args, kw = self.run.call_args
        self.assertNotIn("--dry-run", args[0])
        self.assertIn("--ignore-scripts", args[0])
        self.assertEqual(kw["env"]["ACTIONS_ID_TOKEN_REQUEST_TOKEN"], "test")
        self.assertNotIn("NODE_AUTH_TOKEN", kw["env"])

    def test_token_and_reconciliation_after_failed_response(self):
        os.environ.update(NPM_TOKEN="placeholder", ACTIONS_ID_TOKEN_REQUEST_TOKEN="unused")
        self.get.side_effect = [error(), self.exact()]

        def inspect(args, *, cwd, env, capture_output):
            self.assertEqual((cwd / "release.tgz").read_bytes(), self.tarball.read_bytes())
            self.assertEqual((cwd / ".npmrc").read_text(), "//registry.npmjs.org/:_authToken=${NODE_AUTH_TOKEN}\n")
            self.assertEqual(env["NODE_AUTH_TOKEN"], "placeholder")
            self.assertNotIn("placeholder", str(args))
            self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_TOKEN", env)
            return npm.subprocess.CompletedProcess(args, 1)

        self.run.side_effect = inspect
        self.publish()
        self.run.assert_called_once()

    def test_fail_without_credentials_or_confirmed_integrity(self):
        self.get.side_effect = [error()]
        with self.assertRaisesRegex(ValueError, "id-token"):
            self.publish()
        self.run.assert_not_called()
        os.environ["NPM_TOKEN"] = "placeholder"
        self.get.side_effect = [error(), response(dist={"integrity": "other"})]
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.publish()
        self.get.side_effect = error()
        with self.assertRaisesRegex(ValueError, "Could not verify"):
            self.publish()
        self.assertEqual(self.run.call_count, 2)
