"""Standalone Chrome Web Store CLI checks; no network or real credentials."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("publish_chrome", ROOT / "scripts/publish_chrome.py")
chrome = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(chrome)
ITEM = "abcdefghijklmnop" * 2
NAME = f"publishers/example/items/{ITEM}"
VERSION = "1.2.3"
BASE = {"name": NAME, "itemId": ITEM}
UPLOAD = {"uploadState": "SUCCEEDED", "crxVersion": VERSION}


def revision(version, state="PUBLISHED", percent=100):
    return {"state": state, "distributionChannels": [{"crxVersion": version, "deployPercentage": percent}]}


OLD = {"publishedItemRevisionStatus": revision("1.2.2")}
PUBLIC = {"publishedItemRevisionStatus": revision(VERSION)}
PENDING = {**OLD, "submittedItemRevisionStatus": revision(VERSION, "PENDING_REVIEW")}


class ChromeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.tmp) / "extension.zip"
        self.build()
        self.args = ["--publisher-id", "example", "--item-id", ITEM, "--version", VERSION, "--zip", str(self.path)]
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.intent = f"publish:example:{ITEM}:{VERSION}:{digest}"
        self.write = ["--submit", "--intent", self.intent, "--state-dir", self.tmp]
        self.enterContext(mock.patch.dict(os.environ, {"CWS_ACCESS_TOKEN": "offline-only"}, clear=True))
        self.opener = self.enterContext(mock.patch.object(chrome.urllib.request, "build_opener")).return_value
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def build(self, manifest=None, extra=None):
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("manifest.json", manifest or json.dumps(
                {"manifest_version": 3, "name": "Example", "version": VERSION}))
            if extra:
                archive.writestr(extra, "unused")

    def responses(self, *values):
        self.opener.open.side_effect = [
            value if isinstance(value, Exception) else io.BytesIO(json.dumps({**BASE, **value}).encode())
            for value in values
        ]

    def run_cli(self, *args):
        chrome.main(self.args + list(args))

    def test_read_only_default_and_header_only_auth(self):
        self.responses(OLD)
        self.run_cli()
        self.assertIn("intent=" + self.intent, self.out.getvalue())
        self.opener.open.assert_called_once()
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.full_url, f"{chrome.API}/v2/{NAME}:fetchStatus")
        self.assertEqual(req.headers["Authorization"], "Bearer offline-only")
        self.assertNotIn("offline-only", self.out.getvalue())
        self.assertIsNone(chrome.NoRedirect().redirect_request(None))

    def test_bad_package_or_intent_never_contacts_store(self):
        for args in (["--submit"], self.write[:2] + ["wrong"] + self.write[3:]):
            with self.assertRaises(ValueError):
                self.run_cli(*args)
        for manifest, extra in (('{"version":"1","version":"1.2.3"}', None), (None, "../file"),
                                (None, "Manifest.json"), ('{"manifest_version":3,"name":"X","version":"1"}', None)):
            self.build(manifest, extra)
            with self.assertRaises(ValueError):
                self.run_cli()
        self.opener.open.assert_not_called()

    def test_invalid_inputs_or_missing_token(self):
        for index, bad in ((1, "../other"), (3, "z" * 32), (5, "01.2"), (5, "65536"), (5, "0.0")):
            args = self.args.copy()
            args[index] = bad
            with self.assertRaises(ValueError):
                chrome.main(args)
        os.environ.clear()
        with self.assertRaises(ValueError):
            self.run_cli()
        self.opener.open.assert_not_called()

    def test_existing_revisions_never_submit(self):
        for state, response in (("public", PUBLIC), ("pending", PENDING),
                                ("staged", {"submittedItemRevisionStatus": revision(VERSION, "STAGED")})):
            self.responses(response)
            self.run_cli(*self.write)
            self.assertIn("status=" + state, self.out.getvalue())
        self.assertEqual([c.args[0].get_method() for c in self.opener.open.call_args_list], ["GET"] * 3)

    def test_ambiguous_status_never_writes(self):
        for response in ({}, {**OLD, "lastAsyncUploadState": "SUCCEEDED"}, {**OLD, "takenDown": True},
                         {**OLD, "warned": True}, {**OLD, "itemId": "wrong"}, {**OLD, "name": "wrong"},
                         {"publishedItemRevisionStatus": revision("1.2.4")},
                         {"publishedItemRevisionStatus": revision(VERSION, percent=50)},
                         {"publishedItemRevisionStatus": {"state": "PUBLISHED", "distributionChannels": []}},
                         {**OLD, "submittedItemRevisionStatus": revision("1.2.4", "PENDING_REVIEW")},
                         {**OLD, "submittedItemRevisionStatus": revision(VERSION, "REJECTED")}):
            self.responses(response)
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.run_cli(*self.write)
        self.assertTrue(all(c.args[0].get_method() == "GET" for c in self.opener.open.call_args_list))
        self.assertIn("status=draft-unknown", self.out.getvalue())

    def test_submit_then_check_pending(self):
        self.responses(OLD, UPLOAD, {"state": "PENDING_REVIEW"}, PENDING)
        self.run_cli(*self.write)
        get, upload, publish, verify = (c.args[0] for c in self.opener.open.call_args_list)
        self.assertEqual(upload.full_url, f"{chrome.API}/upload/v2/{NAME}:upload?uploadType=media")
        self.assertEqual(upload.data, self.path.read_bytes())
        self.assertEqual(publish.full_url, f"{chrome.API}/v2/{NAME}:publish")
        self.assertEqual(json.loads(publish.data), {"publishType": "DEFAULT_PUBLISH", "blockOnWarnings": True})
        self.assertEqual(get.full_url, verify.full_url)
        self.assertIn("status=uploaded-draft", self.out.getvalue())
        self.assertTrue(self.out.getvalue().endswith("status=pending\n"))

    def test_lost_response_blocks_repeat_even_if_status_is_stale(self):
        self.responses(OLD, UPLOAD, TimeoutError(), OLD)
        with self.assertRaises(TimeoutError):
            self.run_cli(*self.write)
        with self.assertRaisesRegex(ValueError, "already attempted"):
            self.run_cli(*self.write)
        self.assertEqual(self.opener.open.call_count, 4)

    def test_unconfirmed_upload_cannot_publish(self):
        self.responses(OLD, {**UPLOAD, "crxVersion": "2.0"})
        with self.assertRaisesRegex(ValueError, "upload not confirmed"):
            self.run_cli(*self.write)
        self.assertEqual(self.opener.open.call_count, 2)

    def test_verified_public_after_submission(self):
        self.responses(OLD, UPLOAD, {"state": "PUBLISHED"}, PUBLIC)
        self.run_cli(*self.write)
        self.assertTrue(self.out.getvalue().endswith("status=public\n"))

    def test_publish_response_alone_cannot_establish_publication(self):
        self.responses(OLD, UPLOAD, {"state": "PUBLISHED"}, OLD)
        with self.assertRaisesRegex(ValueError, "could not be verified"):
            self.run_cli(*self.write)
        self.assertNotIn("status=public", self.out.getvalue())
