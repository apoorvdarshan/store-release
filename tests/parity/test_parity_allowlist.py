"""The only differences from fud-ai a99591908 the parity suite allows, each with its own test:
D1 (the padded Play frame is validated), D7 (staging into --out), D12 (the called-workflow job
name), D14 (strict STORE_SYNC_REVENUECAT), D16 (messages name config keys) and D23 (the listing
uploads the subtitle)."""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

from store_release import catalog
from store_release import screenshots as ss
from store_release.android import release as android_release
from store_release.ios import asc
from support import apps as support_apps
from support import pngs
from support.upstream import ParityCase, outcome, tree_files

support_apps.configure_fud_ai_defaults()

from support.asc_fakes import VERSION, FakeAsc, writes  # noqa: E402 - needs the configured modules

PILLOW = ss.try_import_pillow()
FLAGS = {"UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "UPLOAD_CREATIVE_ASSETS", "SUBMIT_IOS_REVIEW",
         "PUBLIC_RELEASE", "CREATE_IOS_VERSION"}


class AllowlistTests(ParityCase):
    @unittest.skipIf(PILLOW is None and not os.environ.get("STORE_RELEASE_TESTS_NEED_PILLOW"),
                     "needs Pillow (not installed)")
    def test_d1_the_padded_play_frame_is_validated(self) -> None:
        if PILLOW is None:
            self.fail("Pillow is required here (STORE_RELEASE_TESTS_NEED_PILLOW is set)")
        pngs.write(self.app.root / "store/screenshots/play/01-play.png", pngs.rgba(1290, 2796))

        def no_pad(Image, src, target_w, target_h, fill=(0, 0, 0, 255)):
            return src.copy()

        with mock.patch.dict(os.environ, {"STORE_UPLOAD_SCREENSHOTS": "true"}):
            with mock.patch.object(self.up.stage_screenshots, "fit_and_pad_rgba", side_effect=no_pad):
                upstream = outcome(lambda: self.up.stage_screenshots.stage(dry_run=False, platform="play"))
            with mock.patch.object(ss, "fit_and_pad_rgba", side_effect=no_pad):
                ss.restage(self.tmp / "out")
                package = outcome(lambda: ss.stage(dry_run=False, platform="play"))
        self.assertEqual(upstream[0], "ok", "upstream staged a frame Play would refuse")
        self.assertEqual(package[:2], ("exit", 1))
        self.assertIn("onto 9:16 gave 1290x2796", package[3])

    def test_d7_staging_never_writes_into_the_app(self) -> None:
        pngs.write(self.app.root / "store/screenshots/play/01-play.png", pngs.rgb(1080, 1920))
        ss.restage(self.tmp / "out")
        outcome(lambda: ss.stage(dry_run=False, platform="play"))
        self.assertEqual(sorted(tree_files(self.tmp / "out")), ["play/phone/01-play.png"])
        self.assertFalse((self.app.root / "store/metadata/screenshots").exists())
        outcome(lambda: self.up.stage_screenshots.stage(dry_run=False, platform="play"))
        self.assertTrue((self.app.root / "store/metadata/screenshots/play/phone/01-play.png").is_file())

    def test_d12_the_called_release_job_is_recognised(self) -> None:
        jobs = {1: [{"name": "release / release",
                     "steps": [{"name": "Upload to Play (internal)", "conclusion": "success"}]}]}
        self.assertIsNone(self.up.android_release.earlier_upload_attempt(jobs.get, 2))
        self.assertEqual(android_release.earlier_upload_attempt(jobs.get, 2), 1)

    def test_d14_invalid_sync_values_fail(self) -> None:
        with mock.patch.dict(os.environ, {"STORE_SYNC_REVENUECAT": "maybe"}):
            upstream = outcome(self.up.sync_revenuecat_catalog.main)
            package = outcome(catalog.revenuecat_gate)
        self.assertEqual(upstream[0], "ok")
        self.assertIn("dry-run only", upstream[2])
        self.assertEqual(package[:2], ("exit", 1))
        self.assertIn("STORE_SYNC_REVENUECAT='maybe' is not a valid switch value", package[3])

    def test_d16_messages_name_the_config_key(self) -> None:
        upstream = outcome(lambda: self.up.android_release.check_upload_certificate("0" * 64, "1" * 64))
        package = outcome(lambda: android_release.check_upload_certificate("0" * 64, "1" * 64))
        self.assertIn("update UPLOAD_CERT_SHA256 only after", upstream[1])
        self.assertIn("update android.upload_cert_sha256 only after", package[1])
        self.assertEqual(package[1].replace("android.upload_cert_sha256", "UPLOAD_CERT_SHA256"), upstream[1])

    def test_d23_the_listing_uploads_the_subtitle(self) -> None:
        loc = self.tmp / "meta" / "ios" / "en-US"
        loc.mkdir(parents=True)
        (loc / "description.txt").write_text("Track food with AI\n")
        (loc / "subtitle.txt").write_text("Food Scanner & Macro Counter\n")
        env = {k: v for k, v in os.environ.items() if k not in FLAGS}
        env["UPLOAD_LISTING"] = "true"
        argv = ["asc_release.py", "--version", VERSION, "--metadata-dir", str(self.tmp / "meta")]
        runs = {}
        for name, module in (("upstream", self.up.asc_release), ("package", asc)):
            fake = FakeAsc(live_text={"description": "Track food with AI"},
                           live_info={"subtitle": "Macros, AI Coach & Workouts"})
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(module, "client_from_environment", return_value=fake):
                runs[name] = (outcome(module.main)[:2], writes(fake), fake.info_text["INFO1"])
        self.assertEqual(runs["upstream"], (("ok", None), [], {"subtitle": "Macros, AI Coach & Workouts"}))
        self.assertEqual(runs["package"], (("ok", None), [("PATCH", "/appInfoLocalizations/LOC-INFO1")],
                                           {"subtitle": "Food Scanner & Macro Counter"}))


if __name__ == "__main__":
    unittest.main()
