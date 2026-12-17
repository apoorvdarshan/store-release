"""The reusable PyPI validator and the caller's plan and verify steps, entirely offline."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("publish_pypi", ROOT / "scripts/publish_pypi.py")
pypi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pypi)
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/publish-pypi.yml").read_text())
JOB = WORKFLOW["jobs"]["validate"]
VERSION = "1.2.3"
PACKAGE = "example-lib"
STEM = "example_lib-1.2.3"
INFO = b"Metadata-Version: 2.4\nName: Example.Lib\nVersion: 1.2.3\n\nDescription"
ENV = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.2.3", "GITHUB_REF_PROTECTED": "true",
       "GITHUB_REPOSITORY": "owner/repo", "GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/release.yml@refs/tags/v1.2.3"}
PUBLISHER = {"kind": "GitHub", "repository": "owner/repo", "workflow": "release.yml", "environment": "pypi"}


class WorkflowTests(unittest.TestCase):
    def test_read_only_current_run_no_caller_checkout(self):
        call = WORKFLOW[True]["workflow_call"]
        self.assertEqual(set(call["inputs"]), {"version", "package", "artifact", "dry-run"})
        self.assertIs(call["inputs"]["dry-run"]["default"], True)
        self.assertEqual(set(call["outputs"]), {"publish", "manifest", "tool_sha"})
        self.assertNotIn("secrets", call)
        self.assertEqual(JOB["permissions"], {"contents": "read"})
        _, checkout, setup, download, validate = JOB["steps"]
        self.assertEqual(checkout["with"]["repository"], "${{ job.workflow_repository }}")
        self.assertEqual(checkout["with"]["ref"], "${{ job.workflow_sha }}")
        self.assertFalse(checkout["with"]["persist-credentials"])
        self.assertEqual(download["with"], {"name": "${{ inputs.artifact }}", "path": "${{ runner.temp }}/dists",
                                            "digest-mismatch": "error"})
        self.assertIn("publish_pypi.py validate", validate["run"])
        self.assertIn('if [[ "$DRY_RUN" == false ]]', validate["run"])

    def test_ref_guard(self):
        def allowed(**changes):
            env = {**ENV, "DEFAULT_BRANCH": "main", "VERSION": VERSION, "ARTIFACT": "dist", "CREATED": "true",
                   "DRY_RUN": "false", **changes}
            return subprocess.run(["bash", "-c", JOB["steps"][0]["run"]], env=env, capture_output=True).returncode == 0

        self.assertTrue(allowed())
        manual = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"}
        self.assertTrue(allowed(**manual, DRY_RUN="true"))
        self.assertFalse(allowed(**manual))
        for change in ({"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_EVENT_NAME": "pull_request_target"},
                       {"GITHUB_REF": "refs/heads/main"}, {"GITHUB_REF_PROTECTED": "false"}, {"CREATED": "false"},
                       {"ARTIFACT": ""}, {"ARTIFACT": "../bad"}, {"VERSION": "1.2.4"},
                       {**manual, "GITHUB_REF": "refs/heads/dev", "DRY_RUN": "true"}):
            with self.subTest(change=change):
                self.assertFalse(allowed(**change))

    def test_caller_publishes_only_after_plan_then_verifies_even_if_complete(self):
        example = (ROOT / "docs/pypi.md").read_text().split("```yaml\n")[1].split("```")[0]
        jobs = yaml.safe_load(example)
        publish = jobs["publish-pypi"]
        self.assertIn("needs.check-pypi.outputs.publish == 'true'", publish["if"])
        self.assertEqual(publish["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(publish["environment"], "pypi")
        plan, upload, verify = publish["steps"][-3:]
        self.assertIn("publish_pypi.py plan", plan["run"])
        self.assertEqual(upload["if"], "steps.plan.outputs.upload == 'true'")
        self.assertTrue(upload["with"]["attestations"])
        self.assertNotIn("password", upload["with"])
        self.assertIn("publish_pypi.py verify", verify["run"])
        self.assertNotIn("if", verify)


class DistributionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.sdist = self.dist / f"{STEM}.tar.gz"
        self.wheel = self.dist / f"{STEM}-py3-none-any.whl"
        self.output = self.root / "out"
        self.upload = self.root / "upload"
        self.build()
        self.files = pypi.distributions(self.dist, PACKAGE, VERSION)
        self.digest = pypi.manifest(self.files)

    def build(self, sdist=INFO, wheel=INFO, extra=None):
        with tarfile.open(self.sdist, "w:gz") as archive:
            for name in [f"{STEM}/PKG-INFO"] + ([extra] if extra else []):
                member = tarfile.TarInfo(name)
                member.size = len(sdist)
                archive.addfile(member, io.BytesIO(sdist))
        with zipfile.ZipFile(self.wheel, "w") as archive:
            archive.writestr(f"{STEM}.dist-info/METADATA", wheel)
            archive.writestr("example_lib/__init__.py", "raise AssertionError('never execute')")

    def release(self, files):
        return {"info": {"name": "Example_Lib", "version": VERSION},
                "urls": [{"filename": name, "digests": {"sha256": sha}, "yanked": False}
                         for name, sha in files.items()]}

    def run_step(self, command, manifest=None, **env):
        args = [command, str(self.dist), "--package", PACKAGE, "--version", VERSION]
        if command != "validate":
            args += ["--manifest", self.digest if manifest is None else manifest]
        if command == "plan":
            args += ["--upload-dir", str(self.upload)]
        with (mock.patch.dict(os.environ, {**ENV, "GITHUB_OUTPUT": str(self.output), **env}, clear=True),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            return pypi.main(args)

    def test_names_and_versions(self):
        for package, version in (("Example_Lib", VERSION), ("other", VERSION), ("../x", VERSION),
                                 (PACKAGE, "1.2.03"), (PACKAGE, "v1.2.3"), (PACKAGE, "1.2.4"), (PACKAGE, "1.2.3rc1")):
            with self.subTest(package=package, version=version), self.assertRaises(ValueError):
                pypi.distributions(self.dist, package, version)
        (self.dist / "unexpected").touch()
        with self.assertRaises(ValueError):
            pypi.distributions(self.dist, PACKAGE, VERSION)
        (self.dist / "unexpected").unlink()
        target = self.wheel.rename(self.root / "other")
        self.wheel.symlink_to(target)
        with self.assertRaises(ValueError):
            pypi.distributions(self.dist, PACKAGE, VERSION)

    def test_wrong_ambiguous_or_unsafe_metadata(self):
        for changes in ({"sdist": INFO.replace(b"Example.Lib", b"wrong")}, {"wheel": INFO.replace(b"1.2.3", b"1.2.4")},
                        {"sdist": b"Name: Example.Lib\n" + INFO}, {"wheel": b"Version: 1.2.3\n" + INFO},
                        {"extra": f"{STEM}/PKG-INFO"}, {"extra": f"{STEM}/../bad"}, {"wheel": b""}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.build(**changes)
                pypi.distributions(self.dist, PACKAGE, VERSION)

    @mock.patch.object(pypi.urllib.request, "urlopen")
    def test_new_release_and_network_failure(self, request):
        request.side_effect = urllib.error.HTTPError("", 404, "", {}, None)
        self.assertEqual(self.run_step("validate"), 0)
        self.assertEqual(self.output.read_text(), f"manifest={self.digest}\n")
        self.assertEqual(request.call_args.args[0].full_url, "https://pypi.org/pypi/example-lib/1.2.3/json")
        request.side_effect = urllib.error.HTTPError("", 503, "", {}, None)
        self.assertEqual(self.run_step("plan"), 1)
        self.assertFalse(self.upload.exists())
        request.side_effect = None
        request.return_value = io.BytesIO(json.dumps(self.release(self.files)).encode())
        self.assertEqual(self.run_step("validate"), 0)

    @mock.patch.object(pypi, "fetch")
    def test_plan_uploads_only_missing_files(self, fetch):
        for count in range(3):
            release = self.release(dict(list(self.files.items())[:count])) if count else None
            fetch.side_effect = [release, {"attestation_bundles": [{"publisher": PUBLISHER, "attestations": [{}]}]}]
            self.upload = self.root / f"upload-{count}"
            self.assertEqual(self.run_step("plan"), 0)
            self.assertEqual({p.name: p.read_bytes() for p in self.upload.iterdir()},
                             {n: (self.dist / n).read_bytes() for n in list(self.files)[count:]})
            self.assertEqual(self.output.read_text().splitlines()[-1], "upload=false" if count == 2 else "upload=true")

    @mock.patch.object(pypi, "fetch")
    def test_partial_release_requires_matching_publisher_before_upload(self, fetch):
        fetch.side_effect = [self.release({self.wheel.name: self.files[self.wheel.name]}), None]
        self.assertEqual(self.run_step("plan"), 1)
        self.assertFalse(self.upload.exists())

    @mock.patch.object(pypi, "fetch")
    def test_plan_refuses_substitution_or_untrusted_ref_before_network(self, fetch):
        self.assertEqual(self.run_step("plan", manifest=""), 1)
        self.assertEqual(self.run_step("plan", GITHUB_EVENT_NAME="pull_request_target"), 1)
        self.build(wheel=INFO + b" changes")
        self.assertEqual(self.run_step("plan"), 1)
        fetch.assert_not_called()
        self.assertFalse(self.upload.exists())

    @mock.patch.object(pypi, "fetch")
    def test_conflicts_fail_closed(self, fetch):
        yanked = self.release(self.files)
        yanked["urls"][0]["yanked"] = True
        for response in ({}, self.release({}), yanked, self.release({self.wheel.name: "0" * 64}),
                         self.release({"foreign.whl": "0" * 64})):
            fetch.return_value = response
            self.assertEqual(self.run_step("plan"), 1)
            self.assertFalse(self.upload.exists())

    @mock.patch.object(pypi.time, "sleep")
    @mock.patch.object(pypi, "fetch")
    def test_verify_waits_for_both_files_and_publisher(self, fetch, sleep):
        good = {"attestation_bundles": [{"publisher": PUBLISHER, "attestations": [{}]}]}
        release = self.release(self.files)
        fetch.side_effect = [None, release, None, good, release, good, good]
        self.assertEqual(self.run_step("verify"), 0)
        self.assertEqual(sleep.call_count, 2)
        for field in PUBLISHER:
            bad = {"attestation_bundles": [{"publisher": {**PUBLISHER, field: "other"}, "attestations": [{}]}]}
            fetch.side_effect = [release, good, bad]
            with mock.patch.object(pypi.time, "monotonic", side_effect=[0, 600]):
                self.assertEqual(self.run_step("verify"), 1)


if __name__ == "__main__":
    unittest.main()
