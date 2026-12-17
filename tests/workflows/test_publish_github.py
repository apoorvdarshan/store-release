"""Release retries must never replace another build."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import publish_github as github


class GithubPublisherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "app.zip").write_bytes(b"payload")
        self.args = (self.root, "1.2.3", "owner/repo", "a" * 40)
        self.commit = {"object": {"sha": self.args[-1], "type": "commit"}}
        self.release = {"draft": False, "prerelease": False, "tag_name": "v1.2.3", "html_url": "https://example.org",
                        "assets": [{"state": "uploaded", "name": "app.zip",
                                    "digest": "sha256:" + hashlib.sha256(b"payload").hexdigest()}]}

    def test_bad_assets_and_versions(self):
        with self.assertRaises(ValueError):
            github.publish(self.root, "01.2.3", "owner/repo", self.args[-1], False)
        (self.root / "app.zip").unlink()
        with self.assertRaises(ValueError):
            github.assets(self.root)
        (self.root / "unsafe").symlink_to(__file__)
        with self.assertRaises(ValueError):
            github.assets(self.root)

    @patch.object(github.subprocess, "run")
    @patch.object(github, "lookup")
    def test_dry_run_and_existing_release_never_write(self, lookup, run):
        lookup.side_effect = [None, None, self.commit, self.release]
        github.publish(*self.args, True)
        github.publish(*self.args, False)
        run.assert_not_called()

    @patch.object(github.subprocess, "run")
    @patch.object(github, "lookup")
    def test_reject_drift(self, lookup, run):
        lookup.side_effect = [{"object": {"sha": "b" * 40, "type": "commit"}}, self.commit, self.release]
        with self.assertRaisesRegex(ValueError, "different commit"):
            github.publish(*self.args, False)
        (self.root / "app.zip").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "digests"):
            github.publish(*self.args, False)
        run.assert_not_called()

    @patch.object(github.subprocess, "run")
    @patch.object(github, "lookup")
    def test_create_then_read_back(self, lookup, run):
        lookup.side_effect = [None, None, self.release, self.commit]
        github.publish(*self.args, False)
        self.assertEqual(run.call_count, 1)
        self.assertIn(self.args[-1], run.call_args.args[0])
        self.assertEqual(lookup.call_count, 4)
