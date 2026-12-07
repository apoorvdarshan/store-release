#!/usr/bin/env python3
"""Offline tests for iOS release switches, build waiting and build selection.

No network: every App Store Connect call goes to an in-memory fake.
Ported from fud-ai a99591908 scripts/store/test_ios_release.py: only the imports,
the moved fakes (tests/support/asc_fakes.py) and the bodies that read real fud-ai
files changed (tests/unit/PORTED_FROM_FUD_AI.txt lists every test id).
"""
from __future__ import annotations

import hashlib
import io
import os
import plistlib
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from store_release import redact as redact_credential_ids
from store_release import release_notes
from store_release import switches as print_gates
from store_release.ios import asc as asc_release
from store_release.ios import release as ios_release
from store_release.ios.release import ReleaseError, resolve_gates
from store_release.text import listing as prepare_listing_text
from store_release.text import whats_new as prepare_whats_new
from support import apps as support_apps

support_apps.configure_fud_ai_defaults()

from support.asc_fakes import (  # noqa: E402 - moved verbatim from this file; needs the configured modules
    APP, STARTED, TAG, VERSION, CreativeFake, FakeAsc, FakeClock, PreflightClient, SelectionClient,
    SequenceClient, VersionCreationClient, asc_version, build_row, creative_png, image_item, jpeg,
    make_png, pre_row, quiet, related, version_item, writes,
)

ALL_ON = {
    "IOS_RELEASE_AUTOMATION": "true",
    "IOS_CREATE_VERSION": "true",
    "IOS_UPLOAD_BUILD": "true",
    "IOS_UPLOAD_LISTING": "true",
    "IOS_UPLOAD_WHATS_NEW": "true",
    "IOS_UPLOAD_SCREENSHOTS": "true",
    "IOS_SUBMIT_REVIEW": "true",
    "IOS_PUBLIC_RELEASE": "true",
}
OPS = ("create_version", "upload_build", "listing", "whats_new", "screenshots", "submit", "public_release")


def gates(env: dict[str, str], *, event: str = "push", ref: str = TAG) -> dict:
    return resolve_gates(env, event=event, ref_name=ref, marketing_version=VERSION)


class GateTests(unittest.TestCase):
    def test_missing_settings_mean_everything_off(self) -> None:
        result = gates({})
        self.assertEqual(result["mode"], "release")
        self.assertFalse(result["master"])
        self.assertFalse(result["build"])
        self.assertFalse(result["asc"])
        for key in OPS:
            self.assertFalse(result[key], key)
        self.assertEqual(result["poll_seconds"], 30)
        self.assertEqual(result["wait_minutes"], 120)

    def test_master_off_ignores_operation_switches(self) -> None:
        result = gates({**ALL_ON, "IOS_RELEASE_AUTOMATION": "false"})
        for key in OPS:
            self.assertFalse(result[key], key)
        self.assertFalse(result["build"])
        self.assertTrue(any("ignored" in note for note in result["notes"]))

    def test_each_operation_is_independent(self) -> None:
        result = gates({"IOS_RELEASE_AUTOMATION": "yes", "IOS_UPLOAD_LISTING": "on"})
        self.assertTrue(result["listing"])
        self.assertTrue(result["asc"])
        self.assertFalse(result["whats_new"])
        self.assertFalse(result["upload_build"])
        self.assertFalse(result["build"])

    def test_all_on(self) -> None:
        result = gates(ALL_ON)
        for key in OPS:
            self.assertTrue(result[key], key)
        self.assertTrue(result["build"])

    def test_invalid_values_are_rejected_even_when_master_is_off(self) -> None:
        for name in ("IOS_RELEASE_AUTOMATION", "IOS_SUBMIT_REVIEW", "IOS_UPLOAD_WHATS_NEW"):
            with self.subTest(name=name), self.assertRaisesRegex(ReleaseError, name):
                gates({name: "maybe"})

    def test_bad_timing_values_are_rejected(self) -> None:
        for env in (
            {"IOS_BUILD_POLL_SECONDS": "5"},
            {"IOS_BUILD_POLL_SECONDS": "thirty"},
            {"IOS_BUILD_POLL_SECONDS": "٣٠"},
            {"IOS_BUILD_WAIT_MINUTES": "0"},
            {"IOS_BUILD_WAIT_MINUTES": "999"},
        ):
            with self.subTest(env=env), self.assertRaises(ReleaseError):
                gates(env)
        result = gates({"IOS_BUILD_POLL_SECONDS": "45", "IOS_BUILD_WAIT_MINUTES": "90"})
        self.assertEqual((result["poll_seconds"], result["wait_minutes"]), (45, 90))

    def test_submit_requires_this_runs_build(self) -> None:
        env = {"IOS_RELEASE_AUTOMATION": "true", "IOS_SUBMIT_REVIEW": "true"}
        with self.assertRaisesRegex(ReleaseError, "IOS_UPLOAD_BUILD"):
            gates(env)

    def test_public_release_requires_submit(self) -> None:
        env = {"IOS_RELEASE_AUTOMATION": "true", "IOS_UPLOAD_BUILD": "true", "IOS_PUBLIC_RELEASE": "true"}
        result = gates(env)
        self.assertTrue(result["upload_build"])
        self.assertFalse(result["public_release"])
        self.assertFalse(result["submit"])

    def test_tag_must_match_marketing_version(self) -> None:
        with self.assertRaisesRegex(ReleaseError, "does not match"):
            gates({}, ref="ios-v7.3")
        with self.assertRaisesRegex(ReleaseError, "ios-v"):
            gates({}, ref="v7.2")

    def test_manual_run_validates_only(self) -> None:
        result = gates(ALL_ON, event="workflow_dispatch", ref="main")
        self.assertEqual(result["mode"], "validate")
        self.assertTrue(result["build"])
        self.assertFalse(result["master"])
        self.assertFalse(result["asc"])
        for key in OPS:
            self.assertFalse(result[key], key)

    def test_manual_run_can_validate_a_future_version(self) -> None:
        result = resolve_gates({}, event="workflow_dispatch", ref_name="main",
                               marketing_version=VERSION, validation_version="7.3")
        self.assertEqual(result["mode"], "validate")
        self.assertEqual(result["marketing_version"], "7.3")
        self.assertFalse(result["asc"])
        default = resolve_gates({}, event="workflow_dispatch", ref_name="main", marketing_version=VERSION)
        self.assertEqual(default["marketing_version"], VERSION)

    def test_version_override_is_rejected_for_releases_and_bad_values(self) -> None:
        with self.assertRaisesRegex(ReleaseError, "manual validation"):
            resolve_gates({}, event="push", ref_name=TAG, marketing_version=VERSION, validation_version="7.3")
        for bad in ("7.x", "v7.3", "7.3.1.2", "7.3 beta", "٧.٢"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ReleaseError, "must look like"):
                resolve_gates({}, event="workflow_dispatch", ref_name="main",
                              marketing_version=VERSION, validation_version=bad)

    def test_create_version_needs_only_the_master_switch(self) -> None:
        result = gates({"IOS_RELEASE_AUTOMATION": "true", "IOS_CREATE_VERSION": "true"})
        self.assertTrue(result["create_version"])
        self.assertFalse(result["build"])
        self.assertFalse(result["asc"])
        self.assertFalse(gates({"IOS_CREATE_VERSION": "true"})["create_version"])
        self.assertFalse(gates(ALL_ON, event="workflow_dispatch", ref="main")["create_version"])
        with self.assertRaisesRegex(ReleaseError, "IOS_CREATE_VERSION"):
            gates({"IOS_CREATE_VERSION": "maybe"})

    def test_project_versions_are_consistent(self) -> None:
        self.assertRegex(ios_release.single_project_value("MARKETING_VERSION"), r"^\d+(\.\d+)*$")
        self.assertRegex(ios_release.single_project_value("CURRENT_PROJECT_VERSION"), r"^\d+$")
        with tempfile.TemporaryDirectory() as tmp:
            pbx = Path(tmp) / "project.pbxproj"
            pbx.write_text("MARKETING_VERSION = 1.0;\nMARKETING_VERSION = 1.1;\n")
            with self.assertRaisesRegex(ReleaseError, "identical"):
                ios_release.single_project_value("MARKETING_VERSION", pbx)


class ExportComplianceTests(unittest.TestCase):
    """ITSAppUsesNonExemptEncryption must be declared, or App Store Connect asks about every build
    and review submission fails with usesNonExemptEncryption missing (HTTP 409)."""

    KEY = "INFOPLIST_KEY_ITSAppUsesNonExemptEncryption"
    CODE = {"INFOPLIST_KEY_ITSEncryptionExportComplianceCode": "ABC123"}
    GENERATED = {"GENERATE_INFOPLIST_FILE": "YES"}
    APP_PLIST = {"INFOPLIST_FILE": "calorietracker/Info.plist", **GENERATED}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "calorietracker.xcodeproj").mkdir()
        (self.root / "calorietracker").mkdir()

    def plist(self, values: dict, *, binary: bool = False, name: str = "calorietracker/Info.plist") -> Path:
        fmt = plistlib.FMT_BINARY if binary else plistlib.FMT_XML
        path = self.root / name
        path.write_bytes(plistlib.dumps({"CFBundleName": "Fud AI", **values}, fmt=fmt))
        return path

    def project(self, app: dict[str, dict[str, str]], *, project: dict[str, dict[str, str]] | None = None,
                other: dict[str, dict[str, str]] | None = None) -> Path:
        """A minimal project.pbxproj: the app target, an optional other target, project-level settings."""
        ids = iter(f"{n:024X}" for n in range(1, 1000))
        objects: list[str] = []

        def config_list(owner: str, configs: dict[str, dict[str, str]]) -> str:
            list_id = next(ids)
            refs = []
            for name, settings in configs.items():
                config_id = next(ids)
                refs.append(f"\t\t\t\t{config_id} /* {name} */,\n")
                lines = "".join(f"\t\t\t\t{key} = {value};\n" for key, value in settings.items())
                objects.append(f"\t\t{config_id} /* {name} */ = {{\n\t\t\tisa = XCBuildConfiguration;\n"
                               f"\t\t\tbuildSettings = {{\n{lines}\t\t\t}};\n\t\t\tname = {name};\n\t\t}};\n")
            objects.append(f"\t\t{list_id} /* Build configuration list for {owner} */ = {{\n"
                           f"\t\t\tisa = XCConfigurationList;\n\t\t\tbuildConfigurations = (\n{''.join(refs)}\t\t\t);\n"
                           "\t\t\tdefaultConfigurationName = Release;\n\t\t};\n")
            return list_id

        def target(name: str, configs: dict[str, dict[str, str]]) -> None:
            list_id = config_list(f'PBXNativeTarget "{name}"', configs)
            objects.append(f"\t\t{next(ids)} /* {name} */ = {{\n\t\t\tisa = PBXNativeTarget;\n"
                           f"\t\t\tbuildConfigurationList = {list_id} /* Build configuration list */;\n"
                           f"\t\t\tname = {name};\n\t\t\tproductType = \"com.apple.product-type.application\";\n\t\t}};\n")

        target("calorietracker", app)
        if other is not None:
            target("FudAIWatchApp", other)
        project_list = config_list('PBXProject "calorietracker"', project or {"Debug": {}, "Release": {}})
        objects.append(f"\t\t{next(ids)} /* Project object */ = {{\n\t\t\tisa = PBXProject;\n"
                       f"\t\t\tbuildConfigurationList = {project_list} /* Build configuration list */;\n\t\t}};\n")
        path = self.root / "calorietracker.xcodeproj" / "project.pbxproj"
        path.write_text("// !$*UTF8*$!\n{\n\tobjects = {\n" + "".join(objects) + "\t};\n}\n", encoding="utf-8")
        return path

    def check(self, app: dict[str, dict[str, str]], **kwargs) -> str:
        return ios_release.check_export_compliance(self.project(app, **kwargs))

    def both(self, settings: dict[str, str]) -> dict[str, dict[str, str]]:
        return {"Debug": dict(settings), "Release": dict(settings)}

    def test_the_app_declares_no_non_exempt_encryption(self) -> None:
        self.assertEqual(ios_release.check_export_compliance(), "NO")
        configs = ios_release.app_configurations()
        self.assertEqual(set(configs), {"Debug", "Release"})
        for name, settings in configs.items():
            self.assertEqual(settings.get("INFOPLIST_FILE"), "calorietracker/Info.plist", name)
        with (ios_release.PBXPROJ.parents[1] / "calorietracker" / "Info.plist").open("rb") as handle:
            self.assertIs(plistlib.load(handle)[ios_release.ENCRYPTION_KEY], False)

    def test_no_from_the_info_plist_or_every_configuration_passes(self) -> None:
        self.plist({"ITSAppUsesNonExemptEncryption": False})
        self.assertEqual(self.check(self.both(self.APP_PLIST)), "NO")
        self.assertEqual(self.check(self.both({**self.GENERATED, self.KEY: "NO"})), "NO")
        self.assertEqual(self.check(self.both({**self.APP_PLIST, self.KEY: "NO"})), "NO")
        # Inherited from the project-level configurations.
        self.assertEqual(self.check(self.both(self.GENERATED), project=self.both({self.KEY: "NO"})), "NO")
        self.assertEqual(self.check(self.both({"INFOPLIST_FILE": "\"$(SRCROOT)/calorietracker/Info.plist\""})), "NO")

    def test_a_configuration_without_the_declaration_fails(self) -> None:
        debug_only = {"Debug": {**self.GENERATED, self.KEY: "NO"}, "Release": dict(self.GENERATED)}
        with self.assertRaisesRegex(ReleaseError, "Release configuration does not declare export compliance"):
            self.check(debug_only)
        self.plist({})
        with self.assertRaisesRegex(ReleaseError, "does not declare export compliance"):
            self.check(self.both(self.APP_PLIST))
        # INFOPLIST_KEY_ settings only reach the Info.plist when Xcode generates it.
        with self.assertRaisesRegex(ReleaseError, "does not declare export compliance"):
            self.check(self.both({"GENERATE_INFOPLIST_FILE": "NO", self.KEY: "NO"}))

    def test_other_targets_do_not_count(self) -> None:
        with self.assertRaisesRegex(ReleaseError, "does not declare export compliance"):
            self.check(self.both(self.GENERATED), other=self.both({**self.GENERATED, self.KEY: "NO"}))
        self.assertEqual(self.check(self.both({**self.GENERATED, self.KEY: "NO"}),
                                    other=self.both({**self.GENERATED, self.KEY: "maybe"})), "NO")

    def test_yes_needs_the_compliance_code(self) -> None:
        yes = {**self.GENERATED, self.KEY: "YES"}
        with self.assertRaisesRegex(ReleaseError, "needs ITSEncryptionExportComplianceCode"):
            self.check(self.both(yes))
        self.assertEqual(self.check(self.both({**yes, **self.CODE})), "YES")
        self.plist({"ITSAppUsesNonExemptEncryption": True, "ITSEncryptionExportComplianceCode": " "})
        with self.assertRaisesRegex(ReleaseError, "needs ITSEncryptionExportComplianceCode"):
            self.check(self.both(self.APP_PLIST))
        self.plist({"ITSAppUsesNonExemptEncryption": True, "ITSEncryptionExportComplianceCode": "ABC123"})
        self.assertEqual(self.check(self.both(self.APP_PLIST)), "YES")

    def test_mixed_unknown_or_non_boolean_values_fail(self) -> None:
        cases = [
            (self.both({**self.GENERATED, self.KEY: "maybe"}), None),
            (self.both({**self.GENERATED, self.KEY: "NO", f'"{self.KEY}[sdk=iphoneos*]"': "YES", **self.CODE}), None),
            (self.both(self.APP_PLIST), {"ITSAppUsesNonExemptEncryption": "NO"}),
            (self.both(self.APP_PLIST), {"ITSAppUsesNonExemptEncryption": "$(ENCRYPTION)"}),
            (self.both({**self.APP_PLIST, self.KEY: "NO"}),
             {"ITSAppUsesNonExemptEncryption": True, "ITSEncryptionExportComplianceCode": "X"}),
        ]
        for app, plist in cases:
            if plist is not None:
                self.plist(plist)
            with self.subTest(app=app, plist=plist), self.assertRaisesRegex(ReleaseError, "must be NO or YES"):
                self.check(app)
        split = {"Debug": {**self.GENERATED, self.KEY: "NO"}, "Release": {**self.GENERATED, self.KEY: "YES", **self.CODE}}
        with self.assertRaisesRegex(ReleaseError, "same in every calorietracker configuration"):
            self.check(split)

    def test_unreadable_project_inputs_fail(self) -> None:
        with self.assertRaisesRegex(ReleaseError, "cannot read"):
            self.check(self.both({"INFOPLIST_FILE": "calorietracker/Missing.plist"}))
        with self.assertRaisesRegex(ReleaseError, "cannot resolve INFOPLIST_FILE"):
            self.check(self.both({"INFOPLIST_FILE": "$(OTHER_DIR)/Info.plist"}))
        with self.assertRaisesRegex(ReleaseError, "expected one 'Missing' target"):
            ios_release.check_export_compliance(self.project(self.both(self.GENERATED)), target="Missing")
        with self.assertRaisesRegex(ReleaseError, "no build configurations"):
            self.check({})

    def test_archived_info_plist_is_checked_the_same_way(self) -> None:
        check = ios_release.check_archived_export_compliance
        self.assertEqual(check(self.plist({"ITSAppUsesNonExemptEncryption": False}, binary=True)), "NO")
        self.assertEqual(check(self.plist({"ITSAppUsesNonExemptEncryption": True,
                                           "ITSEncryptionExportComplianceCode": "ABC123"}, binary=True)), "YES")
        with self.assertRaisesRegex(ReleaseError, "archived app does not declare"):
            check(self.plist({}, binary=True))
        with self.assertRaisesRegex(ReleaseError, "needs ITSEncryptionExportComplianceCode"):
            check(self.plist({"ITSAppUsesNonExemptEncryption": True}, binary=True))
        broken = self.root / "Broken.plist"
        broken.write_bytes(b"not a plist")
        with self.assertRaisesRegex(ReleaseError, "cannot read"):
            check(broken)
        with self.assertRaisesRegex(ReleaseError, "cannot read"):
            check(self.root / "no-such-dir" / "Info.plist")

    def test_export_compliance_command_exit_codes(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            ios_release.main(["export-compliance", "--info-plist",
                              str(self.plist({"ITSAppUsesNonExemptEncryption": False}, binary=True))])
        self.assertIn("ITSAppUsesNonExemptEncryption = NO", out.getvalue())
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err), self.assertRaises(SystemExit) as exit_:
            ios_release.main(["export-compliance", "--info-plist", str(self.plist({}, binary=True))])
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("does not declare export compliance", err.getvalue())

    def test_gates_check_it_only_when_this_run_builds(self) -> None:
        cases = (
            ({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_NAME": "main"}, True),
            ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF_NAME": TAG,
              "IOS_RELEASE_AUTOMATION": "true", "IOS_UPLOAD_BUILD": "true"}, True),
            ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF_NAME": TAG,
              "IOS_RELEASE_AUTOMATION": "true", "IOS_UPLOAD_LISTING": "true"}, False),
            ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF_NAME": TAG}, False),
        )
        for env, builds in cases:
            missing = mock.patch.object(ios_release, "check_export_compliance",
                                        side_effect=ReleaseError("the app does not declare export compliance"))
            with self.subTest(env=env), missing as check, \
                    mock.patch.object(ios_release, "single_project_value", return_value=VERSION), \
                    mock.patch.dict(os.environ, env, clear=True), redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()) as err:
                if builds:
                    with self.assertRaises(SystemExit):
                        ios_release.main(["gates"])
                    self.assertIn("export compliance", err.getvalue())
                else:
                    ios_release.main(["gates"])
                    check.assert_not_called()


class BuildNumberTests(unittest.TestCase):
    def test_next_build_number(self) -> None:
        self.assertEqual(ios_release.next_build_number(39, ["13", "35", "12"]), 39)
        self.assertEqual(ios_release.next_build_number(39, ["13", "39"]), 40)
        self.assertEqual(ios_release.next_build_number(1, []), 1)
        self.assertEqual(ios_release.next_build_number(5, ["7.1", "abc", "9"]), 10)
        self.assertEqual(ios_release.next_build_number(5, ["٩٩"]), 5)  # only ASCII digits count


def wait(client: SequenceClient, clock: FakeClock, *, minutes: int = 120, transient=None) -> dict:
    with redirect_stdout(io.StringIO()):
        return ios_release.wait_for_build(
            client,
            app_id=APP,
            marketing_version=VERSION,
            build_number="40",
            uploaded_after=STARTED,
            deadline=STARTED + minutes * 60,
            poll_seconds=30,
            now=clock.now,
            sleep=clock.sleep,
            is_transient=transient,
        )


class WaitForBuildTests(unittest.TestCase):
    def test_waits_through_missing_and_processing_then_returns_build(self) -> None:
        client = SequenceClient(
            [
                {"data": []},
                {"data": [build_row(state="PROCESSING")], "included": [pre_row()]},
                {"data": [build_row()], "included": [pre_row()]},
            ]
        )
        clock = FakeClock(STARTED + 120)
        build = wait(client, clock)
        self.assertEqual(build["id"], "B1")
        self.assertEqual(clock.sleeps, [30, 30])
        self.assertIn("filter%5Bversion%5D=40", client.paths[0])
        self.assertIn("filter%5Bapp%5D=APP1", client.paths[0])

    def test_times_out_without_using_another_build(self) -> None:
        client = SequenceClient([{"data": [build_row(state="PROCESSING")], "included": [pre_row()]}])
        clock = FakeClock(STARTED)
        with self.assertRaisesRegex(ReleaseError, "timed out"):
            wait(client, clock, minutes=10)
        self.assertLessEqual(clock.time, STARTED + 10 * 60 + 30)

    def test_ready_build_after_the_deadline_is_still_a_timeout(self) -> None:
        client = SequenceClient([{"data": [build_row()], "included": [pre_row()]}])
        clock = FakeClock(STARTED + 121 * 60)  # job started after the 120-minute budget
        with self.assertRaisesRegex(ReleaseError, "timed out"):
            wait(client, clock)
        self.assertEqual(client.paths, [], "must not poll once the budget is spent")

    def test_processing_failure_stops(self) -> None:
        for state in ("FAILED", "INVALID"):
            client = SequenceClient([{"data": [build_row(state=state)], "included": [pre_row()]}])
            with self.subTest(state=state), self.assertRaisesRegex(ReleaseError, state):
                wait(client, FakeClock(STARTED))

    def test_expired_build_is_rejected(self) -> None:
        client = SequenceClient([{"data": [build_row(expired=True)], "included": [pre_row()]}])
        with self.assertRaisesRegex(ReleaseError, "expired"):
            wait(client, FakeClock(STARTED))

    def test_ambiguous_match_stops(self) -> None:
        client = SequenceClient(
            [{"data": [build_row("B1"), build_row("B2")], "included": [pre_row()]}]
        )
        with self.assertRaisesRegex(ReleaseError, "ambiguous"):
            wait(client, FakeClock(STARTED))

    def test_older_upload_is_never_substituted(self) -> None:
        old = build_row(uploaded=STARTED - 3600)
        client = SequenceClient([{"data": [old], "included": [pre_row()]}])
        with self.assertRaisesRegex(ReleaseError, "older build"):
            wait(client, FakeClock(STARTED))

    def test_build_without_an_upload_time_is_never_ready(self) -> None:
        # Fail closed: a VALID build that cannot be proven to be this run's upload
        # keeps the wait going until the deadline instead of passing the check.
        for missing in (None, ""):
            client = SequenceClient(
                [{"data": [build_row(uploaded=None, uploaded_raw=missing)], "included": [pre_row()]}]
            )
            with self.subTest(missing=missing), self.assertRaisesRegex(ReleaseError, "timed out"):
                wait(client, FakeClock(STARTED), minutes=10)
        state, message, build = ios_release.evaluate_builds(
            {"data": [build_row(uploaded=None)], "included": [pre_row()]},
            app_id=APP, marketing_version=VERSION, build_number="40", uploaded_after=STARTED,
        )
        self.assertEqual((state, build), (ios_release.BuildState.WAITING, None))
        self.assertIn("upload time", message)

    def test_unreadable_upload_time_stops(self) -> None:
        for raw in ("yesterday", 1_800_000_060):
            client = SequenceClient([{"data": [build_row(uploaded_raw=raw)], "included": [pre_row()]}])
            with self.subTest(raw=raw), self.assertRaisesRegex(ReleaseError, "unreadable uploadedDate"):
                wait(client, FakeClock(STARTED))

    def test_other_versions_and_platforms_are_ignored(self) -> None:
        other_version = build_row("BX", pre="P2")
        other_platform = build_row("BY", pre="P3")
        client = SequenceClient(
            [
                {
                    "data": [other_version, other_platform],
                    "included": [pre_row("P2", "7.1"), pre_row("P3", VERSION, "MAC_OS")],
                },
                {"data": [other_version, build_row("B1")], "included": [pre_row("P2", "7.1"), pre_row()]},
            ]
        )
        self.assertEqual(wait(client, FakeClock(STARTED))["id"], "B1")

    def test_build_from_another_app_is_a_mismatch(self) -> None:
        client = SequenceClient([{"data": [build_row(app="OTHER")], "included": [pre_row()]}])
        with self.assertRaisesRegex(ReleaseError, "another app"):
            wait(client, FakeClock(STARTED))

    def test_transient_errors_are_retried_and_others_raise(self) -> None:
        transient = asc_release.AscHttpError(503, "unavailable")
        client = SequenceClient([transient, {"data": [build_row()], "included": [pre_row()]}])
        with redirect_stderr(io.StringIO()):
            build = wait(client, FakeClock(STARTED), transient=lambda exc: getattr(exc, "status", 0) == 503)
        self.assertEqual(build["id"], "B1")
        fatal = SequenceClient([asc_release.AscHttpError(401, "unauthorized")])
        with self.assertRaises(SystemExit):
            wait(fatal, FakeClock(STARTED), transient=lambda exc: getattr(exc, "status", 0) == 503)


class BuildSelectionTests(unittest.TestCase):
    def test_selects_and_reads_back_this_runs_build(self) -> None:
        client = SelectionClient(build=build_row("B9"), included=[pre_row()], attached="OLD")
        quiet(asc_release.select_build, client, "V1", "B9", VERSION, "40")
        self.assertEqual(client.attached, "B9")
        methods = [(m, p) for m, p, _ in client.calls]
        self.assertIn(("PATCH", "/appStoreVersions/V1/relationships/build"), methods)
        self.assertEqual(methods[-1], ("GET", "/appStoreVersions/V1/build"))

    def test_selection_that_does_not_stick_fails(self) -> None:
        client = SelectionClient(build=build_row("B9"), included=[pre_row()], attached="OLD", sticky=False)
        with self.assertRaises(SystemExit):
            quiet(asc_release.select_build, client, "V1", "B9", VERSION, "40")

    def test_unprocessed_expired_or_wrong_build_is_refused(self) -> None:
        cases = {
            "processing": (build_row("B9", state="PROCESSING"), [pre_row()]),
            "expired": (build_row("B9", expired=True), [pre_row()]),
            "number": (build_row("B9", number="41"), [pre_row()]),
            "version": (build_row("B9"), [pre_row(version="7.1")]),
        }
        for label, (build, included) in cases.items():
            client = SelectionClient(build=build, included=included, attached=None)
            with self.subTest(label), self.assertRaises(SystemExit):
                quiet(asc_release.select_build, client, "V1", "B9", VERSION, "40")
            self.assertFalse([c for c in client.calls if c[0] == "PATCH"], label)

    def test_release_type(self) -> None:
        for public, expected in ((True, "AFTER_APPROVAL"), (False, "MANUAL")):
            client = SelectionClient(build=build_row(), included=[], attached=None)
            quiet(asc_release.set_release_type, client, "V1", public_release=public)
            body = client.calls[-1][2]
            self.assertEqual(body["data"]["attributes"]["releaseType"], expected)


class TokenRefreshTests(unittest.TestCase):
    def test_token_is_reminted_during_long_waits(self) -> None:
        minted: list[str] = []

        def factory() -> str:
            minted.append(f"t{len(minted)}")
            return minted[-1]

        with mock.patch.object(asc_release.time, "monotonic", side_effect=[0, 100, 700, 700, 800]):
            client = asc_release.AscClient(token_factory=factory)
            self.assertEqual(client._authorization(), "Bearer t0")
            self.assertEqual(client._authorization(), "Bearer t1")
            self.assertEqual(client._authorization(), "Bearer t1")


class AscCliTests(unittest.TestCase):
    def run_cli(self, env: dict[str, str], *args: str) -> tuple[int, str]:
        out = io.StringIO()
        full_env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "SUBMIT_IOS_REVIEW", "PUBLIC_RELEASE"}}
        full_env.update(env)
        with mock.patch.dict(os.environ, full_env, clear=True), mock.patch.object(
            sys, "argv", ["asc_release.py", "--dry-run", *args]
        ), redirect_stdout(out), redirect_stderr(out):
            try:
                asc_release.main()
            except SystemExit as exc:
                return (exc.code if isinstance(exc.code, int) else 1), out.getvalue()
        return 0, out.getvalue()

    def test_everything_off_is_a_no_op(self) -> None:
        code, output = self.run_cli({})
        self.assertEqual(code, 0)
        self.assertIn("skipped", output)

    def test_submit_without_this_runs_build_fails(self) -> None:
        code, output = self.run_cli({"SUBMIT_IOS_REVIEW": "true"})
        self.assertEqual(code, 1)
        self.assertIn("--build-id", output)

    def test_public_release_without_submit_fails(self) -> None:
        code, _ = self.run_cli({"UPLOAD_LISTING": "true", "PUBLIC_RELEASE": "true"})
        self.assertEqual(code, 1)

    def test_only_the_fud_ai_bundle_is_supported(self) -> None:
        code, output = self.run_cli({"UPLOAD_LISTING": "true"}, "--bundle-id", "com.example.other")
        self.assertEqual(code, 1)
        self.assertIn("Fud AI iOS bundle", output)

    def test_whats_new_requires_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ios" / "en-US").mkdir(parents=True)
            code, output = self.run_cli({"UPLOAD_WHATS_NEW": "true"}, "--metadata-dir", tmp)
            self.assertEqual(code, 1)
            self.assertIn("whats_new.txt", output)
            (Path(tmp) / "ios" / "en-US" / "whats_new.txt").write_text("Fixes\n")
            code, output = self.run_cli({"UPLOAD_WHATS_NEW": "true"}, "--metadata-dir", tmp)
            self.assertEqual(code, 0, output)

    def test_listing_excludes_whats_new_unless_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loc = Path(tmp) / "ios" / "en-US"
            loc.mkdir(parents=True)
            (loc / "description.txt").write_text("Desc")
            (loc / "whats_new.txt").write_text("New")
            for whats_new, expected in ((False, {"description"}), (True, {"description", "whatsNew"})):
                client = mock.Mock()
                client.get.return_value = {"data": [{"id": "LOC", "attributes": {"locale": "en-US"}}]}
                quiet(
                    asc_release.upload_listing,
                    client,
                    app_id=APP,
                    version_id="V1",
                    locale="en-US",
                    metadata_dir=Path(tmp),
                    include_listing=True,
                    include_whats_new=whats_new,
                )
                attrs = client.patch.call_args[0][1]["data"]["attributes"]
                self.assertEqual(set(attrs), expected)


class TransientErrorTests(unittest.TestCase):
    def test_real_retry_rule(self) -> None:
        import http.client
        import urllib.error

        transient = [
            http.client.RemoteDisconnected("closed"),
            ConnectionResetError("reset"),
            http.client.IncompleteRead(b""),
            urllib.error.URLError("dns"),
            TimeoutError("slow"),
            asc_release.AscHttpError(503, "busy"),
            asc_release.AscHttpError(429, "rate limited"),
            urllib.error.HTTPError("https://x", 502, "bad gateway", {}, None),
        ]
        fatal = [
            asc_release.AscHttpError(401, "unauthorized"),
            asc_release.AscHttpError(409, "conflict"),
            urllib.error.HTTPError("https://x", 404, "missing", {}, None),
            ValueError("bad"),
            ReleaseError("mismatch"),
            SystemExit(1),
        ]
        for exc in transient:
            with self.subTest(exc=repr(exc)):
                self.assertTrue(ios_release.is_transient_error(exc))
        for exc in fatal:
            with self.subTest(exc=repr(exc)):
                self.assertFalse(ios_release.is_transient_error(exc))


class CmdWaitBuildTests(unittest.TestCase):
    def test_deadline_counts_from_upload_start_and_app_lookup_is_retried(self) -> None:
        import http.client
        import argparse

        lookups = []

        def find_app(_client, bundle_id):
            lookups.append(bundle_id)
            if len(lookups) == 1:
                raise http.client.RemoteDisconnected("closed")
            return APP

        fake_module = mock.Mock(find_app=find_app)
        captured = {}

        def fake_wait(client, **kwargs):
            captured.update(kwargs)
            return {"id": "B9"}

        args = argparse.Namespace(
            version=VERSION, build=40, started_at=STARTED, wait_minutes=120, poll_seconds=30
        )
        with tempfile.NamedTemporaryFile("r", suffix=".out") as out, mock.patch.object(
            ios_release, "asc_client", return_value=(fake_module, object())
        ), mock.patch.object(ios_release, "wait_for_build", side_effect=fake_wait), mock.patch.object(
            ios_release.time, "sleep"
        ), mock.patch.object(
            ios_release.time, "time", return_value=STARTED + 30
        ), mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out.name}), redirect_stdout(io.StringIO()):
            ios_release.cmd_wait_build(args)
            written = Path(out.name).read_text()
        self.assertEqual(lookups, [ios_release.BUNDLE_ID] * 2)
        self.assertEqual(captured["deadline"], STARTED + 120 * 60)
        self.assertEqual(captured["uploaded_after"], STARTED)
        self.assertEqual(captured["build_number"], "40")
        self.assertIs(captured["is_transient"], ios_release.is_transient_error)
        self.assertIn("build_id=B9", written)

    def test_app_lookup_gives_up_at_the_deadline(self) -> None:
        import http.client

        def boom():
            raise http.client.RemoteDisconnected("closed")

        clock = FakeClock(STARTED)
        with redirect_stdout(io.StringIO()), self.assertRaises(http.client.RemoteDisconnected):
            ios_release.call_with_retries(
                boom, deadline=STARTED + 90, poll_seconds=30, now=clock.now, sleep=clock.sleep
            )
        self.assertEqual(clock.sleeps, [30, 30, 30])


class LiveSubmitFlowTests(unittest.TestCase):
    def run_main(self, fake: FakeAsc) -> tuple[int, mock.Mock]:
        products = mock.Mock(return_value=asc_release.ProductSubmitResult("SUB1", 0, False))
        argv = ["asc_release.py", "--version", VERSION, "--build-id", "B9", "--build-number", "40"]
        env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "PUBLIC_RELEASE"}}
        env["SUBMIT_IOS_REVIEW"] = "true"
        code = 0
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                mock.patch.object(asc_release, "submit_in_app_purchases", products), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                asc_release.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, products

    def test_selects_rechecks_then_submits(self) -> None:
        fake = FakeAsc()
        code, products = self.run_main(fake)
        self.assertEqual(code, 0)
        calls = fake.calls
        select = calls.index(("PATCH", "/appStoreVersions/V1/relationships/build"))
        submit = calls.index(("PATCH", "/reviewSubmissions/SUB1"))
        reads = [i for i, c in enumerate(calls) if c == ("GET", "/appStoreVersions/V1/build")]
        build_checks = [i for i, c in enumerate(calls) if c[0] == "GET" and c[1].startswith("/builds/B9")]
        self.assertEqual(len(reads), 2, "selection must be read back and rechecked")
        self.assertTrue(select < reads[0] < reads[1] < submit)
        self.assertEqual(len(build_checks), 2)
        self.assertTrue(build_checks[1] < reads[1] < submit, "build must be re-verified just before submit")
        self.assertIn(("PATCH", "/appStoreVersions/V1"), calls)  # release type
        products.assert_called_once()

    def test_selection_changed_before_submit_aborts(self) -> None:
        fake = FakeAsc(revert_after_select=True)
        code, _ = self.run_main(fake)
        self.assertEqual(code, 1)
        self.assertNotIn(("PATCH", "/reviewSubmissions/SUB1"), fake.calls)

    def test_waiting_for_review_with_another_build_aborts(self) -> None:
        fake = FakeAsc(state="WAITING_FOR_REVIEW", attached="OTHER")
        code, products = self.run_main(fake)
        self.assertEqual(code, 1)
        products.assert_not_called()
        self.assertNotIn(("PATCH", "/reviewSubmissions/SUB1"), fake.calls)

    def test_waiting_for_review_with_this_build_is_idempotent(self) -> None:
        fake = FakeAsc(state="WAITING_FOR_REVIEW", attached="B9")
        code, products = self.run_main(fake)
        self.assertEqual(code, 0)
        products.assert_called_once()
        self.assertNotIn(("PATCH", "/appStoreVersions/V1/relationships/build"), fake.calls)


class FindAppTests(unittest.TestCase):
    BUNDLE = asc_release.DEFAULT_BUNDLE_ID

    def find(self, rows: list[dict]) -> str:
        client = mock.Mock()
        client.get.return_value = {"data": rows}
        return quiet(asc_release.find_app, client, self.BUNDLE)

    def test_only_an_exact_bundle_id_matches(self) -> None:
        rows = [
            {"id": "DEBUG", "attributes": {"bundleId": self.BUNDLE + ".debug"}},
            {"id": "APP", "attributes": {"bundleId": self.BUNDLE}},
        ]
        self.assertEqual(self.find(rows), "APP")

    def test_no_match_or_an_ambiguous_match_stops(self) -> None:
        exact = {"attributes": {"bundleId": self.BUNDLE}}
        for rows in (
            [],
            [{"id": "DEBUG", "attributes": {"bundleId": self.BUNDLE + ".debug"}}],
            [{"id": "NOATTRS"}],
            [{"id": "A", **exact}, {"id": "B", **exact}],
        ):
            with self.subTest(rows=rows), self.assertRaises(SystemExit):
                self.find(rows)


class VersionPreflightTests(unittest.TestCase):
    """IOS-REL-2: the App Store version is checked before anything is built."""

    def preflight(self, client: PreflightClient, *, metadata: bool = True, submit: bool = True) -> str:
        return quiet(
            ios_release.version_preflight, client, asc_release,
            version=VERSION, metadata=metadata, submit=submit,
        )

    def test_versions_the_store_step_can_use_pass(self) -> None:
        for state in ("PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "READY_FOR_REVIEW"):
            with self.subTest(state=state):
                self.assertEqual(self.preflight(PreflightClient([asc_version(state)])), state)

    def test_missing_version_fails_with_the_fix(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            ios_release.version_preflight(
                PreflightClient([asc_version("READY_FOR_SALE", "7.1")]), asc_release,
                version=VERSION, metadata=False, submit=True,
            )
        self.assertIn("create the version in App Store Connect first", err.getvalue())
        self.assertIn("IOS_CREATE_VERSION", err.getvalue())

    def test_versions_in_review_or_released_fail(self) -> None:
        for state in ("WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_DEVELOPER_RELEASE", "READY_FOR_SALE", ""):
            with self.subTest(state=state), self.assertRaisesRegex(ReleaseError, "Prepare for Submission"):
                self.preflight(PreflightClient([asc_version(state)]))

    def test_metadata_needs_the_locale(self) -> None:
        with self.assertRaises(SystemExit):
            self.preflight(PreflightClient([asc_version("PREPARE_FOR_SUBMISSION")], localization=False))
        client = PreflightClient([asc_version("PREPARE_FOR_SUBMISSION")], localization=False)
        self.assertEqual(self.preflight(client, metadata=False), "PREPARE_FOR_SUBMISSION")
        self.assertFalse([p for p in client.paths if "Localizations" in p])

    def test_command_reads_switches_and_skips_without_store_work(self) -> None:
        import argparse

        env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "SUBMIT_IOS_REVIEW"}}
        with mock.patch.dict(os.environ, {**env, "UPLOAD_LISTING": "false"}, clear=True), \
                mock.patch.object(ios_release, "asc_client") as client, redirect_stdout(io.StringIO()):
            ios_release.cmd_version_preflight(argparse.Namespace(version=VERSION))
        client.assert_not_called()
        with mock.patch.dict(os.environ, {**env, "SUBMIT_IOS_REVIEW": "maybe"}, clear=True), \
                self.assertRaises(ReleaseError):
            ios_release.cmd_version_preflight(argparse.Namespace(version=VERSION))
        fake = PreflightClient([asc_version("PREPARE_FOR_SUBMISSION")])
        out = io.StringIO()
        with mock.patch.dict(os.environ, {**env, "SUBMIT_IOS_REVIEW": "true"}, clear=True), \
                mock.patch.object(ios_release, "asc_client", return_value=(asc_release, fake)), redirect_stdout(out):
            ios_release.cmd_version_preflight(argparse.Namespace(version=VERSION))
        self.assertIn("exists and is PREPARE_FOR_SUBMISSION", out.getvalue())


class CreateVersionTests(unittest.TestCase):
    """--create-version (IOS_CREATE_VERSION): add the tag's App Store version only when it is missing."""

    ON = {"CREATE_IOS_VERSION": "true"}
    FLAGS = {"CREATE_IOS_VERSION", "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS",
             "SUBMIT_IOS_REVIEW", "PUBLIC_RELEASE"}

    def create(self, fake: VersionCreationClient, env: dict[str, str] | None = None, *args: str,
               version: str | None = VERSION) -> tuple[int, str]:
        argv = ["asc_release.py", "--create-version", *args]
        if version is not None:
            argv += ["--version", version]
        full_env = {k: v for k, v in os.environ.items() if k not in self.FLAGS}
        full_env.update(self.ON if env is None else env)
        out = io.StringIO()
        code = 0
        with mock.patch.dict(os.environ, full_env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                redirect_stdout(out), redirect_stderr(out):
            try:
                asc_release.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue()

    def test_switch_off_makes_no_calls(self) -> None:
        fake = VersionCreationClient()
        code, output = self.create(fake, {})
        self.assertEqual(code, 0, output)
        self.assertIn("skipped", output)
        self.assertEqual(fake.calls, [])

    def test_existing_version_is_left_alone(self) -> None:
        for state in ("PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "WAITING_FOR_REVIEW", "READY_FOR_SALE"):
            with self.subTest(state=state):
                fake = VersionCreationClient(versions=[("7.1.2", "READY_FOR_SALE"), (VERSION, state)])
                code, output = self.create(fake)
                self.assertEqual(code, 0, output)
                self.assertIn(f"already exists ({state})", output)
                self.assertEqual(fake.writes(), [])

    def test_missing_version_is_created_for_this_app_and_read_back(self) -> None:
        fake = VersionCreationClient()
        code, output = self.create(fake)
        self.assertEqual(code, 0, output)
        self.assertEqual(fake.writes(), [("POST", "/appStoreVersions")])
        body = fake.bodies[0]["data"]
        self.assertEqual(body["type"], "appStoreVersions")
        self.assertEqual(body["attributes"], {"platform": "IOS", "versionString": VERSION})
        self.assertEqual(body["relationships"]["app"]["data"], {"type": "apps", "id": asc_release.ASC_APP_ID})
        post = fake.calls.index(("POST", "/appStoreVersions"))
        self.assertTrue(any(method == "GET" and "/appStoreVersions" in path
                            for method, path in fake.calls[post + 1:]), "the created version must be read back")
        self.assertIn(f"created App Store version {VERSION} (PREPARE_FOR_SUBMISSION)", output)

    def test_read_back_miss_names_the_created_version(self) -> None:
        fake = VersionCreationClient(listed_after_create=False)
        code, output = self.create(fake)
        self.assertEqual(code, 1, output)
        self.assertEqual(fake.writes(), [("POST", "/appStoreVersions")])
        self.assertIn(f"created App Store version {VERSION} (NEW), but reading it back found 0", output)
        self.assertNotIn("turn on IOS_CREATE_VERSION", output)

    def test_another_version_on_its_way_blocks_creation(self) -> None:
        for state in ("PREPARE_FOR_SUBMISSION", "WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_DEVELOPER_RELEASE",
                      "DEVELOPER_REJECTED", ""):
            with self.subTest(state=state):
                fake = VersionCreationClient(versions=[("7.1.2", "READY_FOR_SALE"), ("7.1.3", state)])
                code, output = self.create(fake)
                self.assertEqual(code, 1, output)
                self.assertIn(f"is still {state or 'in an unknown state'}", output)
                self.assertIn("nothing was changed", output)
                self.assertEqual(fake.writes(), [])

    def test_version_not_newer_than_an_existing_one_is_refused(self) -> None:
        # Numeric comparison: 7.10 is newer than 7.2, and 7.2.0 is the same version.
        for existing in ("7.3", "7.10", "7.2.0", "7.2.1", "8"):
            with self.subTest(existing=existing):
                fake = VersionCreationClient(versions=[(existing, "READY_FOR_SALE")])
                code, output = self.create(fake)
                self.assertEqual(code, 1, output)
                self.assertIn(f"not newer than the existing version {existing}", output)
                self.assertEqual(fake.writes(), [])

    def test_older_finished_versions_allow_creation(self) -> None:
        fake = VersionCreationClient(versions=[
            ("1.0", "REPLACED_WITH_NEW_VERSION"), ("6.9", "REMOVED_FROM_SALE"),
            ("7.0", "DEVELOPER_REMOVED_FROM_SALE"), ("7.1.10", "READY_FOR_SALE"),
        ])
        code, output = self.create(fake)
        self.assertEqual(code, 0, output)
        self.assertEqual(fake.writes(), [("POST", "/appStoreVersions")])

    def test_other_app_or_bad_version_fails_without_writing(self) -> None:
        fake = VersionCreationClient(app_id="1234567890")
        code, output = self.create(fake)
        self.assertEqual(code, 1)
        self.assertIn(f"expected {asc_release.ASC_APP_ID}", output)
        self.assertEqual(fake.writes(), [])
        for bad in ("7.2-beta", "v7.2", "7.2.1.1", "7..2", "\u0667.\u0662"):
            with self.subTest(bad=bad):
                fake = VersionCreationClient()
                code, output = self.create(fake, version=bad)
                self.assertEqual(code, 1, output)
                self.assertIn("must look like", output)
                self.assertEqual(fake.calls, [])

    def test_ambiguous_version_fails_without_writing(self) -> None:
        fake = VersionCreationClient(versions=[(VERSION, "PREPARE_FOR_SUBMISSION"), (VERSION, "READY_FOR_SALE")])
        code, output = self.create(fake)
        self.assertEqual(code, 1)
        self.assertIn("ambiguous", output)
        self.assertEqual(fake.writes(), [])

    def test_needs_the_version_and_the_fud_ai_bundle(self) -> None:
        fake = VersionCreationClient()
        code, output = self.create(fake, version=None)
        self.assertEqual(code, 1)
        self.assertIn("needs --version", output)
        code, output = self.create(fake, None, "--bundle-id", "com.example.other")
        self.assertEqual(code, 1)
        self.assertIn("Fud AI iOS bundle", output)
        self.assertEqual(fake.calls, [])

    def test_dry_run_makes_no_calls(self) -> None:
        fake = VersionCreationClient()
        code, output = self.create(fake, None, "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn("would create", output)
        self.assertEqual(fake.calls, [])

    def test_dry_run_rejects_a_bad_version_like_the_live_run(self) -> None:
        fake = VersionCreationClient()
        code, output = self.create(fake, None, "--dry-run", version="7.2-beta")
        self.assertEqual(code, 1, output)
        self.assertIn("must look like", output)
        self.assertNotIn("would create", output)
        self.assertEqual(fake.calls, [])


class MetadataRerunTests(unittest.TestCase):
    """IOS-REL-3: re-running the store job after a partial review submission."""

    # A real RGB PNG: the upload path refuses anything else.
    PNG = make_png(4, 4)
    LISTING = {"UPLOAD_LISTING": "true", "UPLOAD_WHATS_NEW": "true"}
    SUBMIT = {"SUBMIT_IOS_REVIEW": "true"}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        loc = self.root / "meta" / "ios" / "en-US"
        loc.mkdir(parents=True)
        (loc / "description.txt").write_text("Track food with AI\n")
        (loc / "whats_new.txt").write_text("Fixes.\n")
        self.shots = self.root / "shots"
        for folder, _, _ in asc_release.SCREENSHOT_SETS:
            (self.shots / folder).mkdir(parents=True)
            (self.shots / folder / "01-home.png").write_bytes(self.PNG)
        self.same_text = {"description": "Track food with AI", "whatsNew": "Fixes."}
        self.same_shots = [{"fileName": "01-home.png", "fileSize": len(self.PNG),
                            "sourceFileChecksum": hashlib.md5(self.PNG).hexdigest()}]

    def run_main(self, fake: FakeAsc, env: dict[str, str]) -> tuple[int, mock.Mock]:
        products = mock.Mock(return_value=asc_release.ProductSubmitResult("SUB1", 0, False))
        argv = ["asc_release.py", "--version", VERSION, "--build-id", "B9", "--build-number", "40",
                "--metadata-dir", str(self.root / "meta"), "--screenshots-dir", str(self.shots)]
        full_env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "SUBMIT_IOS_REVIEW", "PUBLIC_RELEASE"}}
        full_env.update(env)
        code = 0
        with mock.patch.dict(os.environ, full_env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                mock.patch.object(asc_release, "submit_in_app_purchases", products), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                asc_release.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, products

    def test_ready_for_review_rerun_updates_text_and_submits(self) -> None:
        fake = FakeAsc(state="READY_FOR_REVIEW", live_text={"description": "Old", "whatsNew": "Fixes."})
        code, _ = self.run_main(fake, {**self.LISTING, **self.SUBMIT})
        self.assertEqual(code, 0)
        self.assertIn(("PATCH", "/appStoreVersionLocalizations/LOC1"), fake.calls)
        self.assertIn(("PATCH", "/reviewSubmissions/SUB1"), fake.calls)

    def test_waiting_for_review_rerun_with_matching_text_is_idempotent(self) -> None:
        fake = FakeAsc(state="WAITING_FOR_REVIEW", attached="B9", live_text=self.same_text)
        code, products = self.run_main(fake, {**self.LISTING, **self.SUBMIT})
        self.assertEqual(code, 0)
        self.assertEqual(writes(fake), [])
        products.assert_called_once()

    def test_waiting_for_review_with_changed_text_fails_before_any_write(self) -> None:
        fake = FakeAsc(state="WAITING_FOR_REVIEW", attached="B9",
                       live_text={**self.same_text, "description": "Older copy"})
        for env in ({**self.LISTING, **self.SUBMIT}, self.LISTING):
            with self.subTest(env=env):
                code, products = self.run_main(fake, env)
                self.assertEqual(code, 1)
                self.assertEqual(writes(fake), [])
                products.assert_not_called()

    def test_locked_screenshots_are_compared_not_replaced(self) -> None:
        fake = FakeAsc(state="READY_FOR_REVIEW", live_shots=self.same_shots)
        code, _ = self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true", **self.SUBMIT})
        self.assertEqual(code, 0)
        self.assertFalse([c for c in writes(fake) if "Screenshot" in c[1]])
        # A different file must stop the run before the text update writes anything.
        changed = [{**self.same_shots[0], "sourceFileChecksum": "0" * 32}]
        fake = FakeAsc(state="READY_FOR_REVIEW", live_shots=changed, live_text={"description": "Old"})
        code, _ = self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true", **self.LISTING, **self.SUBMIT})
        self.assertEqual(code, 1)
        self.assertEqual(writes(fake), [])

    def test_editable_version_skips_what_already_matches(self) -> None:
        fake = FakeAsc(live_text=self.same_text, live_shots=self.same_shots)
        code, _ = self.run_main(fake, {**self.LISTING, "UPLOAD_SCREENSHOTS": "true"})
        self.assertEqual(code, 0)
        self.assertEqual(writes(fake), [])

    def test_editable_version_uploads_every_set_with_its_display_type(self) -> None:
        fake = FakeAsc()
        uploads = []
        with mock.patch.object(asc_release, "upload_screenshot_file",
                               lambda client, set_id, path: uploads.append((set_id, path.parent.name))):
            code, _ = self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"})
        self.assertEqual(code, 0)
        displays = ["APP_IPHONE_67", "APP_IPAD_PRO_3GEN_129", "APP_IPHONE_DUO"]
        self.assertEqual(fake.created_sets, displays)
        self.assertEqual(uploads, [("NEW-APP_IPHONE_67", "6.7"),
                                   ("NEW-APP_IPAD_PRO_3GEN_129", "ipad-13"),
                                   ("NEW-APP_IPHONE_DUO", "iphone-duo")])

    def test_a_set_without_screenshots_fails_before_any_call(self) -> None:
        for folder, _, _ in asc_release.SCREENSHOT_SETS:
            with self.subTest(folder=folder):
                (self.shots / folder / "01-home.png").unlink()
                fake = FakeAsc()
                code, _ = self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"})
                self.assertEqual(code, 1)
                self.assertEqual(fake.calls, [])
                (self.shots / folder / "01-home.png").write_bytes(self.PNG)

    def test_other_states_still_refuse_metadata(self) -> None:
        for state in ("IN_REVIEW", "READY_FOR_SALE"):
            fake = FakeAsc(state=state, live_text={"description": "Old"})
            with self.subTest(state=state):
                code, _ = self.run_main(fake, self.LISTING)
                self.assertEqual(code, 1)
                self.assertEqual(writes(fake), [])


class SubtitleUploadTests(unittest.TestCase):
    """The listing's subtitle goes to the app info that ships with the version, only when it differs."""

    OLD = "Macros, AI Coach & Workouts"
    NEW = "Food Scanner & Macro Counter"
    LISTING = {"UPLOAD_LISTING": "true"}
    SUBMIT = {"SUBMIT_IOS_REVIEW": "true"}
    FLAGS = {"UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "UPLOAD_CREATIVE_ASSETS", "SUBMIT_IOS_REVIEW",
             "PUBLIC_RELEASE"}
    LOCALIZATION = "/appInfos/INFO1/appInfoLocalizations?filter%5Blocale%5D=en-US&limit=1"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.meta = self.tmp / "meta"
        self.loc = self.meta / "ios" / "en-US"
        self.loc.mkdir(parents=True)
        (self.loc / "description.txt").write_text("Track food with AI\n")
        (self.loc / "subtitle.txt").write_text(self.NEW + "\n")
        # Also app info fields, but never uploaded.
        (self.loc / "name.txt").write_text("Fud AI - Calorie Tracker\n")
        (self.loc / "privacy_url.txt").write_text("https://example.com/new-privacy\n")
        self.same_text = {"description": "Track food with AI"}

    def run_main(self, fake: FakeAsc, env: dict[str, str], *args: str) -> tuple[int, str, mock.Mock]:
        products = mock.Mock(return_value=asc_release.ProductSubmitResult("SUB1", 0, False))
        argv = ["asc_release.py", "--version", VERSION, "--build-id", "B9", "--build-number", "40",
                "--metadata-dir", str(self.meta), *args]
        full_env = {k: v for k, v in os.environ.items() if k not in self.FLAGS}
        full_env.update(env)
        out = io.StringIO()
        code = 0
        with mock.patch.dict(os.environ, full_env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                mock.patch.object(asc_release, "submit_in_app_purchases", products), \
                redirect_stdout(out), redirect_stderr(out):
            try:
                asc_release.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), products

    @staticmethod
    def app_info_reads(fake: FakeAsc) -> list[str]:
        return [path for method, path in fake.calls if method == "GET" and "appInfo" in path]

    @staticmethod
    def info(info_id: str, state: str | None = None, app_store_state: str | None = None) -> dict:
        attributes = {key: value for key, value in (("state", state), ("appStoreState", app_store_state)) if value}
        return {"type": "appInfos", "id": info_id, "attributes": attributes}

    def test_a_changed_subtitle_goes_to_the_editable_app_info_once(self) -> None:
        fake = FakeAsc(live_text=self.same_text, live_info={"name": "Fud AI", "subtitle": self.OLD})
        with mock.patch.object(fake, "patch", wraps=fake.patch) as patch:
            code, out, _ = self.run_main(fake, self.LISTING)
        self.assertEqual(code, 0, out)
        patch.assert_called_once_with("/appInfoLocalizations/LOC-INFO1", {"data": {
            "type": "appInfoLocalizations", "id": "LOC-INFO1", "attributes": {"subtitle": self.NEW}}})
        self.assertEqual(writes(fake), [("PATCH", "/appInfoLocalizations/LOC-INFO1")])
        self.assertEqual(fake.info_text["INFO1"], {"name": "Fud AI", "subtitle": self.NEW}, "the name is never sent")
        self.assertEqual(fake.info_text["INFO0"], {"subtitle": "On the store now"}, "the app info on sale is untouched")
        self.assertEqual(self.app_info_reads(fake), [f"/apps/{APP}/appInfos", self.LOCALIZATION])
        self.assertIn("  version localization (en-US) already matches the repository", out)
        self.assertIn("  updated app info localization (en-US): subtitle", out)
        # A re-run finds the subtitle in place and sends nothing.
        code, out, _ = self.run_main(fake, self.LISTING)
        self.assertEqual(code, 0, out)
        self.assertEqual(writes(fake), [("PATCH", "/appInfoLocalizations/LOC-INFO1")])
        self.assertIn("  app info subtitle (en-US) already matches the repository", out)

    def test_text_and_subtitle_are_read_before_either_is_written(self) -> None:
        fake = FakeAsc(live_text={"description": "Old"}, live_info={"subtitle": self.OLD})
        updated = quiet(asc_release.upload_listing, fake, app_id=APP, version_id="V1", locale="en-US",
                        metadata_dir=self.meta)
        self.assertEqual(updated, ["description", "subtitle"])
        self.assertEqual(writes(fake), [("PATCH", "/appStoreVersionLocalizations/LOC1"),
                                        ("PATCH", "/appInfoLocalizations/LOC-INFO1")])
        first_write = fake.calls.index(("PATCH", "/appStoreVersionLocalizations/LOC1"))
        self.assertEqual({method for method, _ in fake.calls[:first_write]}, {"GET"})
        self.assertIn(("GET", self.LOCALIZATION), fake.calls[:first_write])
        same = FakeAsc(live_text=self.same_text, live_info={"subtitle": self.NEW})
        self.assertEqual(quiet(asc_release.upload_listing, same, app_id=APP, version_id="V1", locale="en-US",
                               metadata_dir=self.meta), [])
        self.assertEqual(writes(same), [])

    def test_without_a_subtitle_or_the_listing_the_app_info_is_never_read(self) -> None:
        for label, text in (("no file", None), ("empty fence", "\n")):
            with self.subTest(label=label):
                subtitle = self.loc / "subtitle.txt"
                subtitle.unlink(missing_ok=True)
                if text is not None:
                    subtitle.write_text(text)
                fake = FakeAsc(live_text={"description": "Old"}, live_info={"subtitle": self.OLD})
                code, out, _ = self.run_main(fake, self.LISTING)
                self.assertEqual(code, 0, out)
                self.assertEqual(writes(fake), [("PATCH", "/appStoreVersionLocalizations/LOC1")])
                self.assertEqual(self.app_info_reads(fake), [])
        (self.loc / "subtitle.txt").write_text(self.NEW + "\n")
        (self.loc / "whats_new.txt").write_text("Fixes.\n")
        fake = FakeAsc(live_text={"whatsNew": "Old"}, live_info={"subtitle": self.OLD})
        code, out, _ = self.run_main(fake, {"UPLOAD_WHATS_NEW": "true"})
        self.assertEqual(code, 0, out)
        self.assertEqual(writes(fake), [("PATCH", "/appStoreVersionLocalizations/LOC1")])
        self.assertEqual(self.app_info_reads(fake), [], "What's New alone never touches the subtitle")

    def test_the_editable_app_info_is_the_one_neither_on_sale_nor_replaced(self) -> None:
        on_sale = self.info("LIVE", "READY_FOR_DISTRIBUTION", "READY_FOR_SALE")
        replaced = self.info("OLD", "REPLACED_WITH_NEW_INFO", "REPLACED_WITH_NEW_VERSION")
        cases = {
            "both attributes": [on_sale, self.info("NEXT", "PREPARE_FOR_SUBMISSION", "PREPARE_FOR_SUBMISSION")],
            "listed first": [self.info("NEXT", "PREPARE_FOR_SUBMISSION", "PREPARE_FOR_SUBMISSION"), on_sale],
            "state only": [self.info("LIVE", "READY_FOR_DISTRIBUTION"), self.info("NEXT", "PREPARE_FOR_SUBMISSION")],
            "appStoreState only": [self.info("LIVE", app_store_state="READY_FOR_SALE"),
                                   self.info("NEXT", app_store_state="PREPARE_FOR_SUBMISSION")],
            "replaced ones": [replaced, self.info("OLD2", app_store_state="REPLACED_WITH_NEW_VERSION"), on_sale,
                              self.info("NEXT", "REJECTED", "METADATA_REJECTED")],
            "removed from sale": [self.info("GONE", app_store_state="DEVELOPER_REMOVED_FROM_SALE"),
                                  self.info("NEXT", "READY_FOR_REVIEW", "READY_FOR_REVIEW")],
            "waiting for review (a re-run compares it)": [on_sale, self.info("NEXT", "WAITING_FOR_REVIEW",
                                                                            "WAITING_FOR_REVIEW")],
            "the first version": [self.info("NEXT", "PREPARE_FOR_SUBMISSION", "PREPARE_FOR_SUBMISSION")],
        }
        for label, infos in cases.items():
            with self.subTest(label=label):
                self.assertEqual(quiet(asc_release.editable_app_info, FakeAsc(app_infos=infos), APP)["id"], "NEXT")

        class Paged:
            def get(self, path: str) -> dict:
                if path == f"/apps/{APP}/appInfos":
                    return {"data": [on_sale], "links": {"next": f"{asc_release.ASC_BASE}/apps/{APP}/appInfos?cursor=2"}}
                return {"data": [SubtitleUploadTests.info("NEXT", "PREPARE_FOR_SUBMISSION")]}

        self.assertEqual(quiet(asc_release.editable_app_info, Paged(), APP)["id"], "NEXT")

    def test_no_editable_app_info_or_more_than_one_fails_and_names_every_state(self) -> None:
        on_sale = self.info("LIVE", "READY_FOR_DISTRIBUTION", "READY_FOR_SALE")
        replaced = self.info("OLD", "REPLACED_WITH_NEW_INFO", "REPLACED_WITH_NEW_VERSION")
        cases = {
            "only retired ones": ([on_sale, replaced], f"no editable app info for app {APP} (app infos: LIVE "
                                  "(READY_FOR_DISTRIBUTION/READY_FOR_SALE), OLD (REPLACED_WITH_NEW_INFO/"
                                  "REPLACED_WITH_NEW_VERSION)); the subtitle can only change with the app info of an "
                                  "App Store version in preparation"),
            "the states disagree": ([self.info("ODD", "PREPARE_FOR_SUBMISSION", "READY_FOR_SALE")],
                                    "no editable app info"),
            "no state reported": ([self.info("BLANK")], "(app infos: BLANK (no state))"),
            "none at all": ([], "(app infos: none)"),
            "two": ([on_sale, self.info("A", "PREPARE_FOR_SUBMISSION"), self.info("B", "WAITING_FOR_REVIEW")],
                    f"ambiguous: 2 editable app infos for app {APP} (LIVE (READY_FOR_DISTRIBUTION/READY_FOR_SALE), "
                    "A (PREPARE_FOR_SUBMISSION), B (WAITING_FOR_REVIEW)); resolve this in App Store Connect"),
        }
        for label, (infos, message) in cases.items():
            with self.subTest(label=label):
                err = io.StringIO()
                with redirect_stderr(err), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    asc_release.editable_app_info(FakeAsc(app_infos=infos), APP)
                self.assertIn(message, err.getvalue())

    def test_a_missing_or_ambiguous_app_info_stops_before_any_write(self) -> None:
        class NoLocalization(FakeAsc):
            def get(self, path: str) -> dict:
                if path.startswith("/appInfos/INFO1/appInfoLocalizations"):
                    self.calls.append(("GET", path))
                    return {"data": []}
                return super().get(path)

        on_sale = self.info("INFO0", "READY_FOR_DISTRIBUTION", "READY_FOR_SALE")
        cases = {
            "no editable app info": (FakeAsc(live_text={"description": "Old"}, app_infos=[on_sale]),
                                     "no editable app info"),
            "two editable app infos": (FakeAsc(live_text={"description": "Old"}, app_infos=[
                on_sale, self.info("INFO1", "PREPARE_FOR_SUBMISSION"), self.info("INFO2", "PREPARE_FOR_SUBMISSION")]),
                "ambiguous: 2 editable app infos"),
            "no en-US localization": (NoLocalization(live_text={"description": "Old"}),
                                      "no localization en-US at /appInfos/INFO1/appInfoLocalizations"),
        }
        for label, (fake, message) in cases.items():
            with self.subTest(label=label):
                code, out, _ = self.run_main(fake, self.LISTING)
                self.assertEqual(code, 1)
                self.assertIn(message, out)
                self.assertEqual(writes(fake), [], "not even the version's text is written")
        de = self.meta / "ios" / "de-DE"
        de.mkdir()
        (de / "subtitle.txt").write_text("Kalorien zählen\n")
        fake = FakeAsc(live_info={"subtitle": self.OLD})
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            asc_release.upload_listing(fake, app_id=APP, version_id="V1", locale="de-DE", metadata_dir=self.meta)
        self.assertIn("returned the en-US localization of app info INFO1 for de-DE", err.getvalue())
        self.assertEqual(writes(fake), [])

    def test_a_waiting_for_review_rerun_compares_the_subtitle_and_writes_nothing(self) -> None:
        fake = FakeAsc(state="WAITING_FOR_REVIEW", attached="B9", live_text=self.same_text,
                       live_info={"subtitle": self.NEW})
        code, out, products = self.run_main(fake, {**self.LISTING, **self.SUBMIT})
        self.assertEqual(code, 0, out)
        self.assertEqual(writes(fake), [])
        products.assert_called_once()
        self.assertEqual(self.app_info_reads(fake), [f"/apps/{APP}/appInfos", self.LOCALIZATION])
        self.assertIn("  app info subtitle (en-US) already matches the repository", out)
        for env in ({**self.LISTING, **self.SUBMIT}, self.LISTING):
            with self.subTest(env=env):
                fake = FakeAsc(state="WAITING_FOR_REVIEW", attached="B9", live_text=self.same_text,
                               live_info={"subtitle": self.OLD})
                code, out, products = self.run_main(fake, env)
                self.assertEqual(code, 1)
                self.assertIn("cannot change subtitle (en-US) while the version waits for review", out)
                self.assertEqual(writes(fake), [])
                products.assert_not_called()

    def test_a_ready_for_review_rerun_still_updates_the_subtitle(self) -> None:
        fake = FakeAsc(state="READY_FOR_REVIEW", live_text=self.same_text, live_info={"subtitle": self.OLD})
        code, out, _ = self.run_main(fake, {**self.LISTING, **self.SUBMIT})
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.info_text["INFO1"], {"subtitle": self.NEW})
        self.assertLess(fake.calls.index(("PATCH", "/appInfoLocalizations/LOC-INFO1")),
                        fake.calls.index(("PATCH", "/reviewSubmissions/SUB1")))

    def test_an_over_long_subtitle_fails_before_any_call(self) -> None:
        subtitle = self.loc / "subtitle.txt"
        subtitle.write_text("x" * 31 + "\n")
        for args in ((), ("--dry-run",)):
            with self.subTest(args=args):
                fake = FakeAsc()
                code, out, _ = self.run_main(fake, self.LISTING, *args)
                self.assertEqual(code, 1)
                self.assertIn(f"ios subtitle is 31 chars (max 30): {subtitle}", out)
                self.assertEqual(fake.calls, [])
        subtitle.write_text("x" * 30 + "\n")
        code, out, _ = self.run_main(FakeAsc(), self.LISTING, "--dry-run")
        self.assertEqual(code, 0, out)
        subtitle.write_text("x" * 31 + "\n")
        (self.loc / "whats_new.txt").write_text("Fixes.\n")
        code, out, _ = self.run_main(FakeAsc(), {"UPLOAD_WHATS_NEW": "true"}, "--dry-run")
        self.assertEqual(code, 0, "only the listing sends the subtitle")
        self.assertEqual(asc_release.SUBTITLE_MAX_CHARS, prepare_listing_text.IOS_CAPS["subtitle"])

    def test_listing_prepare_reads_and_caps_the_subtitle(self) -> None:
        root = self.tmp / "app"
        doc = (support_apps.default_app().root / "APPSTORE.md").read_text()
        out = self.tmp / "prepared"

        def prepare(text: str) -> tuple[int, str]:
            path = root / prepare_listing_text.IOS_MARKDOWN
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            err = io.StringIO()
            with mock.patch.object(prepare_listing_text, "ROOT", root), \
                    mock.patch.object(sys, "argv", ["listing", "--platform", "ios", "--out", str(out)]), \
                    redirect_stdout(io.StringIO()), redirect_stderr(err):
                try:
                    prepare_listing_text.main()
                except SystemExit as exc:
                    return (exc.code if isinstance(exc.code, int) else 1), err.getvalue()
            return 0, err.getvalue()

        self.assertEqual(prepare(doc), (0, ""))
        self.assertEqual((out / "ios" / "en-US" / "subtitle.txt").read_text(), "Track it with AI\n")
        self.assertEqual(prepare(doc.replace("Track it with AI", self.NEW)), (0, ""))
        self.assertEqual((out / "ios" / "en-US" / "subtitle.txt").read_text(), self.NEW + "\n")
        for label, text, message in (
            ("31 characters", doc.replace("Track it with AI", "x" * 31), "ios subtitle is 31 chars (max 30)"),
            ("no heading", doc.replace("## Subtitle (30 chars max)", "## Tagline"),
             "missing heading: Subtitle (30 chars max)"),
            ("no fence", doc.replace("## Subtitle (30 chars max)\n\n```\nTrack it with AI\n```",
                                     "## Subtitle (30 chars max)\n\nTrack it with AI"),
             "no fence under Subtitle (30 chars max)"),
        ):
            with self.subTest(label=label):
                code, err = prepare(text)
                self.assertEqual(code, 1)
                self.assertIn(message, err)


class InAppPurchaseOrderTests(unittest.TestCase):
    """IOS-REL-4: catalog IAPs reach App Review only after the final build recheck."""

    PRODUCT = "com.apoorvdarshan.calorietracker.credits.50"
    IAP = {"id": "IAP1", "attributes": {"name": "Credits 50", "productId": PRODUCT, "state": "READY_TO_SUBMIT"}}

    def run_submit(self, fake: FakeAsc) -> int:
        argv = ["asc_release.py", "--version", VERSION, "--build-id", "B9", "--build-number", "40"]
        env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "PUBLIC_RELEASE"}}
        env["SUBMIT_IOS_REVIEW"] = "true"
        code = 0
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                mock.patch.object(asc_release, "intended_product_ids", return_value={self.PRODUCT}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                asc_release.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code

    def test_iap_is_submitted_after_the_recheck_and_before_the_version(self) -> None:
        fake = FakeAsc(iaps=[self.IAP])
        self.assertEqual(self.run_submit(fake), 0)
        calls = fake.calls
        iap = calls.index(("POST", "/inAppPurchaseSubmissions"))
        reads = [i for i, c in enumerate(calls) if c == ("GET", "/appStoreVersions/V1/build")]
        submit = calls.index(("PATCH", "/reviewSubmissions/SUB1"))
        self.assertEqual(len(reads), 2)
        self.assertTrue(reads[1] < iap < submit)

    def test_failed_recheck_sends_nothing_to_app_review(self) -> None:
        fake = FakeAsc(iaps=[self.IAP], revert_after_select=True)
        self.assertEqual(self.run_submit(fake), 1)
        self.assertNotIn(("POST", "/inAppPurchaseSubmissions"), fake.calls)
        self.assertNotIn(("PATCH", "/reviewSubmissions/SUB1"), fake.calls)

    def test_failed_iap_submission_keeps_the_version_out_of_review(self) -> None:
        class Refusing(FakeAsc):
            def post(self, path: str, body: dict) -> dict:
                if path == "/inAppPurchaseSubmissions":
                    self.calls.append(("POST-REFUSED", path))
                    raise asc_release.AscHttpError(409, "conflict")
                return super().post(path, body)

        fake = Refusing(iaps=[self.IAP])
        self.assertEqual(self.run_submit(fake), 1)
        self.assertNotIn(("PATCH", "/reviewSubmissions/SUB1"), fake.calls)

    def test_deferred_collection_posts_nothing(self) -> None:
        fake = FakeAsc(iaps=[self.IAP])
        result = quiet(asc_release.submit_in_app_purchases, fake, APP,
                       intended_ids={self.PRODUCT}, submission_id="SUB1", defer_in_app_purchases=True)
        self.assertEqual(writes(fake), [])
        self.assertEqual(result.pending_in_app_purchases, [("IAP1", "Credits 50", self.PRODUCT)])
        self.assertEqual(quiet(asc_release.submit_deferred_in_app_purchases, fake, result), 1)
        self.assertEqual(writes(fake), [("POST", "/inAppPurchaseSubmissions")])
        self.assertEqual(result.pending_in_app_purchases, [])


class ScreenshotUploadTests(unittest.TestCase):
    def test_upload_records_the_file_checksum(self) -> None:
        data = b"\x89PNG\r\n\x1a\nimage"
        client = mock.Mock()
        client.post.return_value = {"data": {"id": "S1", "attributes": {"uploadOperations": [
            {"url": "https://upload.example", "offset": 0, "length": len(data), "method": "PUT", "requestHeaders": []}
        ]}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "01-home.png"
            path.write_bytes(data)
            quiet(asc_release.upload_screenshot_file, client, "SET1", path)
        attrs = client.patch.call_args[0][1]["data"]["attributes"]
        self.assertEqual(attrs, {"uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()})


class CreativeGateTests(unittest.TestCase):
    """IOS_UPLOAD_CREATIVE_ASSETS follows every switch convention."""

    def test_creative_assets_are_their_own_switch(self) -> None:
        result = gates({"IOS_RELEASE_AUTOMATION": "true", "IOS_UPLOAD_CREATIVE_ASSETS": "true"})
        self.assertTrue(result["creative"])
        self.assertTrue(result["asc"], "the store job runs for creative assets alone")
        self.assertFalse(result["build"])
        for key in OPS:
            self.assertFalse(result[key], key)
        self.assertFalse(gates({**ALL_ON, "IOS_UPLOAD_CREATIVE_ASSETS": "false"})["creative"])

    def test_it_needs_the_master_switch_and_validation_runs_never_use_it(self) -> None:
        result = gates({"IOS_UPLOAD_CREATIVE_ASSETS": "true"})
        self.assertFalse(result["creative"])
        self.assertFalse(result["asc"])
        self.assertTrue(any("IOS_UPLOAD_CREATIVE_ASSETS" in note for note in result["notes"]))
        manual = gates({**ALL_ON, "IOS_UPLOAD_CREATIVE_ASSETS": "true"}, event="workflow_dispatch", ref="main")
        self.assertFalse(manual["creative"])

    def test_invalid_values_fail_even_when_the_master_is_off(self) -> None:
        for env in ({"IOS_UPLOAD_CREATIVE_ASSETS": "maybe"},
                    {"IOS_RELEASE_AUTOMATION": "false", "IOS_UPLOAD_CREATIVE_ASSETS": "2"}):
            with self.subTest(env=env), self.assertRaisesRegex(ReleaseError, "IOS_UPLOAD_CREATIVE_ASSETS"):
                gates(env)

    def test_every_ios_switch_is_printed_and_documented(self) -> None:
        example = (support_apps.TOOL_ROOT / "gates.env.example").read_text()
        self.assertEqual(dict(ios_release.OPERATION_SWITCHES).get("IOS_UPLOAD_CREATIVE_ASSETS"), "creative")
        for name, _ in ios_release.OPERATION_SWITCHES:
            with self.subTest(name=name):
                self.assertIn(name, print_gates.GATES["ios"])
                self.assertIn(f"\n{name}=false\n", example)

    def test_preflight_reads_the_switch(self) -> None:
        import argparse

        env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "UPLOAD_CREATIVE_ASSETS", "SUBMIT_IOS_REVIEW"}}
        # The repository's images, approved and placed: the preflight passes without writing.
        library, placements = [], {}
        for image_id, folder, placement in (("HDR", "header", "PRODUCT_PAGE_HEADER_ASSET"),
                                            ("SRCH", "search-results", "APP_STORE_SEARCH_RESULTS_ASSET")):
            path, = sorted((asc_release.DEFAULT_CREATIVE_DIR / folder).glob("*.png"))
            library.append({"id": image_id, "attributes": {"fileName": path.name, "fileSize": path.stat().st_size,
                                                           "state": "APPROVED"}})
            placements[f"PL-{image_id}"] = {"type": placement, "image": image_id, "loc": "LOC1"}
        fake = CreativeFake(library=library, placements=placements)
        with mock.patch.dict(os.environ, {**env, "UPLOAD_CREATIVE_ASSETS": "true"}, clear=True), \
                mock.patch.object(ios_release, "asc_client", return_value=(asc_release, fake)), \
                redirect_stdout(io.StringIO()):
            ios_release.cmd_version_preflight(argparse.Namespace(version=VERSION))
        # The images go on the version's localization, so the preflight checks it, and their library state.
        self.assertTrue([c for c in fake.calls if "appStoreVersionLocalizations" in c[1]])
        self.assertIn(("GET", f"/apps/{APP}/assetLibrary"), fake.calls)
        self.assertEqual(writes(fake), [])
        with mock.patch.dict(os.environ, {**env, "UPLOAD_CREATIVE_ASSETS": "maybe"}, clear=True), \
                self.assertRaises(ReleaseError):
            ios_release.cmd_version_preflight(argparse.Namespace(version=VERSION))

    def test_print_gates_lists_it(self) -> None:
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("IOS_", "ANDROID_", "STORE_"))}
        for value, shown in (("true", "IOS_UPLOAD_CREATIVE_ASSETS=true\n"),
                             ("maybe", "IOS_UPLOAD_CREATIVE_ASSETS=INVALID 'maybe'")):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {**clean, "IOS_UPLOAD_CREATIVE_ASSETS": value}, clear=True), \
                    mock.patch.object(sys, "argv", ["print_gates.py", "--platform", "ios"]), redirect_stdout(out):
                print_gates.main()
            self.assertIn(shown, out.getvalue())


class ScreenshotAlphaGuardTests(unittest.TestCase):
    """The last guard: a staged file that still stores alpha never reaches App Store Connect."""

    def test_alpha_is_detected_the_way_app_store_connect_refuses_it(self) -> None:
        cases = {
            "rgb": (make_png(2, 2, 2), False),
            "grey": (make_png(2, 2, 0), False),
            "palette": (make_png(2, 2, 3), False),
            "grey + alpha": (make_png(2, 2, 4), True),
            "rgba": (make_png(2, 2, 6), True),
            "rgb + tRNS": (make_png(2, 2, 2, chunks=((b"tRNS", b"\x00\x00\x00\x00\x00\x00"),)), True),
            "palette + tRNS": (make_png(2, 2, 3, chunks=((b"tRNS", b"\x00"),)), True),
        }
        for label, (raw, alpha) in cases.items():
            with self.subTest(label):
                self.assertEqual(asc_release.png_stores_alpha(asc_release.png_chunks(raw)), alpha)

    def test_truncated_or_corrupt_pngs_are_refused(self) -> None:
        good = make_png(8, 8)
        ihdr_end = 8 + 12 + 13
        idat = good.index(b"IDAT") - 4
        corrupt_crc = bytearray(good)
        corrupt_crc[idat + 8] ^= 0xFF  # first byte of the IDAT data; its CRC no longer matches
        cases = {
            "signature and IHDR only": good[:ihdr_end],
            "cut in the image data": good[: idat + 10],
            "no IEND": good[:-12],
            "IEND without its CRC": good[:-4],
            "bad CRC": bytes(corrupt_crc),
            "no IDAT": good[:ihdr_end] + good[-12:],
            "image data is not zlib": make_png(8, 8)[:idat] + self.chunk(b"IDAT", b"not zlib") + good[-12:],
            "image data for another size": make_png(8, 8)[:idat] + make_png(4, 4)[make_png(4, 4).index(b"IDAT") - 4:],
        }
        for label, raw in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                asc_release.png_chunks(raw)
        self.assertEqual([kind for kind, _ in asc_release.png_chunks(good)], [b"IHDR", b"IDAT", b"IEND"])
        # Lenient reading (staging without Pillow) only needs the header.
        self.assertEqual(asc_release.png_chunks(good[:ihdr_end], strict=False)[0][0], b"IHDR")

    @staticmethod
    def chunk(kind: bytes, data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")

    def test_staged_files_with_alpha_or_not_png_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "01-home.png"
            for raw in (make_png(4, 4, 6), make_png(4, 4, 4), make_png(4, 4, 2, chunks=((b"tRNS", b"\x00" * 6),)),
                        b"\x89PNG\r\n\x1a\n" + b"screenshot" * 4, b"GIF89a", make_png(4, 4)[:-12]):
                path.write_bytes(raw)
                with self.subTest(raw=raw[:30]), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    asc_release.staged_png(path, '6.7" iPhone')
            path.write_bytes(make_png(4, 4, 2))
            self.assertEqual(asc_release.staged_png(path, '6.7" iPhone'), (4, 4))


class WatchScreenshotTests(unittest.TestCase):
    """Apple Watch frames are uploaded like the other sets, by the display type their size belongs to."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.shots = self.root / "shots"
        self.phone = make_png(4, 4)
        for folder, _, _ in asc_release.SCREENSHOT_SETS:
            (self.shots / folder).mkdir(parents=True)
            (self.shots / folder / "01-home.png").write_bytes(self.phone)
        self.watch = self.shots / asc_release.WATCH_FOLDER
        self.watch.mkdir()
        self.watch_png = make_png(416, 496)
        (self.watch / "01-home-glance.png").write_bytes(self.watch_png)

    @staticmethod
    def shot(name: str, raw: bytes) -> dict:
        return {"fileName": name, "fileSize": len(raw), "sourceFileChecksum": hashlib.md5(raw).hexdigest()}

    def run_main(self, fake: FakeAsc, env: dict[str, str]) -> int:
        argv = ["asc_release.py", "--version", VERSION, "--build-id", "B9", "--build-number", "40",
                "--screenshots-dir", str(self.shots)]
        full_env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "UPLOAD_CREATIVE_ASSETS",
            "SUBMIT_IOS_REVIEW", "PUBLIC_RELEASE"}}
        full_env.update(env)
        products = mock.Mock(return_value=asc_release.ProductSubmitResult("SUB1", 0, False))
        with mock.patch.dict(os.environ, full_env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                mock.patch.object(asc_release, "submit_in_app_purchases", products), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                asc_release.main()
            except SystemExit as exc:
                return exc.code if isinstance(exc.code, int) else 1
        return 0

    def test_each_watch_size_maps_to_its_display_type(self) -> None:
        (self.watch / "02-ultra-3.png").write_bytes(make_png(422, 514))
        (self.watch / "03-ultra.png").write_bytes(make_png(410, 502))
        (self.watch / "04-series-7.png").write_bytes(make_png(396, 484))
        sets = asc_release.staged_watch_sets(self.watch)
        self.assertEqual(
            [(display, [p.name for p in pngs]) for display, _, pngs in sets],
            [("APP_WATCH_SERIES_10", ["01-home-glance.png"]),
             ("APP_WATCH_ULTRA", ["02-ultra-3.png", "03-ultra.png"]),
             ("APP_WATCH_SERIES_7", ["04-series-7.png"])],
        )
        expected = {(416, 496): "APP_WATCH_SERIES_10", (422, 514): "APP_WATCH_ULTRA", (410, 502): "APP_WATCH_ULTRA",
                    (396, 484): "APP_WATCH_SERIES_7", (368, 448): "APP_WATCH_SERIES_4", (312, 390): "APP_WATCH_SERIES_3"}
        self.assertEqual(asc_release.WATCH_DISPLAY_TYPES, expected)
        # The Watch sets come after the iPhone and iPad sets.
        displays = [display for display, _, _ in asc_release.staged_screenshot_sets(self.shots)]
        self.assertEqual(displays, ["APP_IPHONE_67", "APP_IPAD_PRO_3GEN_129", "APP_IPHONE_DUO",
                                    "APP_WATCH_SERIES_10", "APP_WATCH_ULTRA", "APP_WATCH_SERIES_7"])

    def test_a_frame_that_is_no_watch_size_or_stores_alpha_fails_before_any_call(self) -> None:
        for name, raw in (("02-phone.png", make_png(1290, 2796)), ("02-alpha.png", make_png(416, 496, 6))):
            (self.watch / name).write_bytes(raw)
            fake = FakeAsc()
            with self.subTest(name=name):
                self.assertEqual(self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"}), 1)
                self.assertEqual(fake.calls, [])
            (self.watch / name).unlink()

    def test_the_watch_set_is_uploaded_with_its_display_type(self) -> None:
        fake = FakeAsc()
        uploads = []
        with mock.patch.object(asc_release, "upload_screenshot_file",
                               lambda client, set_id, path: uploads.append((set_id, path.name))):
            self.assertEqual(self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"}), 0)
        self.assertEqual(fake.created_sets, ["APP_IPHONE_67", "APP_IPAD_PRO_3GEN_129", "APP_IPHONE_DUO",
                                             "APP_WATCH_SERIES_10"])
        self.assertEqual(uploads[-1], ("NEW-APP_WATCH_SERIES_10", "01-home-glance.png"))

    def test_a_watch_set_is_replaced_only_when_it_differs(self) -> None:
        live = {display: [self.shot("01-home.png", self.phone)] for _, display, _ in asc_release.SCREENSHOT_SETS}
        same = {**live, "APP_WATCH_SERIES_10": [self.shot("01-home-glance.png", self.watch_png)]}
        fake = FakeAsc(live_by_display=same)
        self.assertEqual(self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"}), 0)
        self.assertEqual(writes(fake), [])
        # A different live Watch set is replaced; the others are left alone.
        old = {**live, "APP_WATCH_SERIES_10": [self.shot("01-old.png", b"old")]}
        fake = FakeAsc(live_by_display=old)
        uploads = []
        with mock.patch.object(asc_release, "upload_screenshot_file",
                               lambda client, set_id, path: uploads.append((set_id, path.name))):
            self.assertEqual(self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"}), 0)
        self.assertEqual(uploads, [("SET-APP_WATCH_SERIES_10", "01-home-glance.png")])
        self.assertEqual([c for c in writes(fake) if c[0] == "DELETE"], [("DELETE", "/appScreenshots/SHOT0")])

    def test_a_locked_version_only_compares_the_watch_set(self) -> None:
        live = {display: [self.shot("01-home.png", self.phone)] for _, display, _ in asc_release.SCREENSHOT_SETS}
        same = {**live, "APP_WATCH_SERIES_10": [self.shot("01-home-glance.png", self.watch_png)]}
        env = {"UPLOAD_SCREENSHOTS": "true", "SUBMIT_IOS_REVIEW": "true"}
        fake = FakeAsc(state="READY_FOR_REVIEW", live_by_display=same)
        self.assertEqual(self.run_main(fake, env), 0)
        self.assertFalse([c for c in writes(fake) if "creenshot" in c[1]])
        # A Watch set that differs while the version is in a review submission stops the run before any write.
        fake = FakeAsc(state="READY_FOR_REVIEW", live_by_display=live)
        self.assertEqual(self.run_main(fake, env), 1)
        self.assertEqual(writes(fake), [])

    def test_without_staged_watch_frames_the_live_watch_sets_are_left_alone(self) -> None:
        (self.watch / "01-home-glance.png").unlink()
        live = {display: [self.shot("01-home.png", self.phone)] for _, display, _ in asc_release.SCREENSHOT_SETS}
        fake = FakeAsc(live_by_display={**live, "APP_WATCH_ULTRA": [self.shot("01-hand.png", b"by hand")]})
        self.assertEqual(self.run_main(fake, {"UPLOAD_SCREENSHOTS": "true"}), 0)
        self.assertEqual(writes(fake), [])
        self.assertEqual(asc_release.staged_watch_sets(self.watch), [])


class CreativeAssetTests(unittest.TestCase):
    """Header and search results images: Asset Library upload, their own review, placement."""

    ENV = {"UPLOAD_CREATIVE_ASSETS": "true"}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "creative"
        self.header = self.dir / "header" / "header.png"
        self.search = self.dir / "search-results" / "search.png"
        for path, raw in ((self.header, creative_png(3840, 1646)), (self.search, creative_png(1920, 1280))):
            path.parent.mkdir(parents=True)
            path.write_bytes(raw)
        sleep = mock.patch.object(asc_release.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def image(self, image_id: str, path: Path, state: str, created: str = "2026-10-20") -> dict:
        return {"id": image_id, "attributes": {"fileName": path.name, "fileSize": path.stat().st_size,
                                               "state": state, "createdDate": created,
                                               "imageAsset": {"width": 1, "height": 1}}}

    def run_main(self, fake: FakeAsc, env: dict[str, str] | None = None, *extra: str,
                 creative_dir: Path | None = None) -> int:
        argv = ["asc_release.py", "--version", VERSION, "--creative-dir", str(creative_dir or self.dir), *extra]
        full_env = {k: v for k, v in os.environ.items() if k not in {
            "UPLOAD_LISTING", "UPLOAD_WHATS_NEW", "UPLOAD_SCREENSHOTS", "UPLOAD_CREATIVE_ASSETS",
            "SUBMIT_IOS_REVIEW", "PUBLIC_RELEASE"}}
        full_env.update(env if env is not None else self.ENV)

        def products(client, app_id, *, submission_id=None, **_):
            return asc_release.ProductSubmitResult(submission_id or "", 0, False)

        with mock.patch.dict(os.environ, full_env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asc_release, "client_from_environment", return_value=fake), \
                mock.patch.object(asc_release, "submit_in_app_purchases", side_effect=products), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                asc_release.main()
            except SystemExit as exc:
                return exc.code if isinstance(exc.code, int) else 1
        return 0

    def submit(self, fake: FakeAsc) -> int:
        return self.run_main(fake, {**self.ENV, "SUBMIT_IOS_REVIEW": "true"},
                             "--build-id", "B9", "--build-number", "40")

    def image_review_drafts(self, fake: CreativeFake) -> set[str]:
        return {draft for draft, items in fake.items.items() if any(related(i, "appAssetLibraryImage") for i in items)}

    def test_combined_review_submits_exactly_one_draft_for_build_and_images(self) -> None:
        fake = CreativeFake()
        with mock.patch.object(asc_release, "CREATIVE_REVIEW_MODE", "with-version"):
            self.assertEqual(self.submit(fake), 0)
        self.assertEqual(len(fake.submitted), 1)
        items = fake.items[fake.submitted[0]]
        self.assertEqual(len(items), 3)
        self.assertEqual([related(i, "appStoreVersion") for i in items if related(i, "appStoreVersion")], ["V1"])
        self.assertEqual({related(i, "appAssetLibraryImage") for i in items if related(i, "appAssetLibraryImage")},
                         {image["id"] for image in fake.library})
        seen = len(writes(fake))
        fake.state = "WAITING_FOR_REVIEW"
        with mock.patch.object(asc_release, "CREATIVE_REVIEW_MODE", "with-version"):
            self.assertEqual(self.submit(fake), 0)
        self.assertEqual(len(writes(fake)), seen)

    def test_combined_review_resumes_draft_after_attaching_one_image(self) -> None:
        fake = CreativeFake(
            library=[self.image("H", self.header, "READY_FOR_REVIEW")],
            drafts=["PART"], draft_items={"PART": [image_item("H")]},
        )
        with mock.patch.object(asc_release, "CREATIVE_REVIEW_MODE", "with-version"):
            self.assertEqual(self.submit(fake), 0)
        self.assertEqual(fake.submitted, ["PART"])
        self.assertNotIn(("POST", "/reviewSubmissions"), fake.calls)
        self.assertEqual(len(fake.items["PART"]), 3)

    def test_combined_mode_still_supports_artwork_only_and_version_only(self) -> None:
        with mock.patch.object(asc_release, "CREATIVE_REVIEW_MODE", "with-version"):
            artwork = CreativeFake()
            self.assertEqual(self.run_main(artwork), 0)
            self.assertEqual(len(artwork.submitted), 1)
            self.assertEqual(len(artwork.items[artwork.submitted[0]]), 2)
            self.assertFalse(any(related(i, "appStoreVersion") for i in artwork.items[artwork.submitted[0]]))
            version = CreativeFake()
            self.assertEqual(self.run_main(version, {"SUBMIT_IOS_REVIEW": "true", "PUBLIC_RELEASE": "true"},
                                           "--build-id", "B9", "--build-number", "40"), 0)
            self.assertEqual(len(version.submitted), 1)
            self.assertEqual([related(i, "appStoreVersion") for i in version.items[version.submitted[0]]], ["V1"])
            self.assertEqual(version.library, [])

    def test_combined_review_refuses_images_already_in_another_review(self) -> None:
        fake = CreativeFake(library=[self.image("H", self.header, "IN_REVIEW")])
        with mock.patch.object(asc_release, "CREATIVE_REVIEW_MODE", "with-version"):
            self.assertEqual(self.submit(fake), 1)
        self.assertEqual(writes(fake), [])

    def test_new_images_are_uploaded_once_and_reviewed_on_their_own(self) -> None:
        fake = CreativeFake()
        self.assertEqual(self.run_main(fake), 0)
        posts = [c for c in writes(fake) if c == ("POST", "/appAssetLibraryImages")]
        self.assertEqual(len(posts), 2)
        self.assertEqual([c[0] for c in writes(fake) if c[1].startswith(("https://upload", "/appAssetLibraryImages/"))],
                         ["UPLOAD", "PATCH", "UPLOAD", "PATCH"])
        uploaded = {image["attributes"]["fileName"]: image["attributes"] for image in fake.library}
        self.assertEqual(set(uploaded), {"header.png", "search.png"})
        self.assertEqual({a["category"] for a in uploaded.values()}, {"CREATIVE_ASSETS"})
        self.assertEqual(uploaded["header.png"]["fileSize"], self.header.stat().st_size)
        # One submission of their own, holding exactly the two images, submitted.
        self.assertEqual(len(fake.submitted), 1)
        held = [related(item, "appAssetLibraryImage") for item in fake.items[fake.submitted[0]]]
        self.assertEqual(sorted(held), sorted(image["id"] for image in fake.library))
        self.assertEqual(fake.placed, [], "images are placed only once Apple approves them")
        # The next run finds them in review: nothing is uploaded, reviewed or placed again.
        before = len(writes(fake))
        self.assertEqual(self.run_main(fake), 0)
        self.assertEqual(len(writes(fake)), before)

    def test_fud_ais_approved_and_placed_images_are_recognised(self) -> None:
        # The live state on 2026-10-20: both repository images approved and on the page.
        header, search = (sorted((asc_release.DEFAULT_CREATIVE_DIR / folder).glob("*.png"))
                          for folder in ("header", "search-results"))
        self.assertEqual([p.name for p in header + search],
                         ["fud-ai-header-orb-horizon.png", "fud-ai-search-voice.png"])
        library = [self.image("HDR", header[0], "APPROVED"), self.image("SRCH", search[0], "APPROVED")]
        placements = {"PL-H": {"type": "PRODUCT_PAGE_HEADER_ASSET", "image": "HDR", "loc": "LOC1"},
                      "PL-S": {"type": "APP_STORE_SEARCH_RESULTS_ASSET", "image": "SRCH", "loc": "LOC1"}}
        fake = CreativeFake(library=library, placements=placements)
        self.assertEqual(self.run_main(fake, creative_dir=asc_release.DEFAULT_CREATIVE_DIR), 0)
        self.assertEqual(writes(fake), [])
        self.assertIn(("GET", "/appAssetLibraryImages/HDR/relationships/placements?limit=50"), fake.calls)

    def test_approved_images_are_placed_on_the_version(self) -> None:
        fake = CreativeFake(library=[self.image("H", self.header, "APPROVED"), self.image("S", self.search, "APPROVED")],
                            # Placed on another version's localization only.
                            placements={"PL-OLD": {"type": "PRODUCT_PAGE_HEADER_ASSET", "image": "H", "loc": "LOC-712"}})
        self.assertEqual(self.run_main(fake), 0)
        self.assertEqual(fake.placed, [
            {"data": {"type": "appAssetLibraryPlacements",
                      "attributes": {"placementType": placement, "placementGroup": "DEFAULT_PROFILE"},
                      "relationships": {"image": {"data": {"type": "appAssetLibraryImages", "id": image_id}},
                                        "appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations",
                                                                                 "id": "LOC1"}}}}}
            for placement, image_id in (("PRODUCT_PAGE_HEADER_ASSET", "H"), ("APP_STORE_SEARCH_RESULTS_ASSET", "S"))
        ])
        self.assertNotIn(("POST", "/appAssetLibraryImages"), fake.calls)
        self.assertEqual(fake.submitted, [])
        # A second run finds both placed and writes nothing.
        before = len(writes(fake))
        self.assertEqual(self.run_main(fake), 0)
        self.assertEqual(len(writes(fake)), before)

    def test_another_image_in_the_slot_is_swapped_out_in_one_request(self) -> None:
        fake = CreativeFake(library=[self.image("H", self.header, "APPROVED"), self.image("S", self.search, "IN_REVIEW")],
                            placements={"PL-OLD": {"type": "PRODUCT_PAGE_HEADER_ASSET", "image": "OLDIMG", "loc": "LOC1"}})
        self.assertEqual(self.run_main(fake), 0)
        self.assertEqual(len(fake.placed), 1)
        rels = fake.placed[0]["data"]["relationships"]
        self.assertEqual(rels["placementToSwapOut"], {"data": {"type": "appAssetLibraryPlacements", "id": "PL-OLD"}})
        self.assertEqual(rels["image"]["data"]["id"], "H")
        self.assertNotIn("PL-OLD", fake.placements)

    def test_an_interrupted_upload_is_uploaded_again(self) -> None:
        stale = self.image("STALE", self.header, "AWAITING_UPLOAD", created="2026-10-21")
        fake = CreativeFake(library=[stale, self.image("S", self.search, "APPROVED")])
        self.assertEqual(self.run_main(fake), 0)
        self.assertEqual([c for c in writes(fake) if c == ("POST", "/appAssetLibraryImages")],
                         [("POST", "/appAssetLibraryImages")])
        reviewed = {related(item, "appAssetLibraryImage") for item in fake.items[fake.submitted[0]]}
        self.assertNotIn("STALE", reviewed)
        self.assertEqual(len(reviewed), 1)
        # Failed and archived images do not count either.
        for state in ("FAILED", "ARCHIVED"):
            fake = CreativeFake(library=[self.image("OLD", self.header, state), self.image("S", self.search, "APPROVED")])
            with self.subTest(state=state):
                self.assertEqual(self.run_main(fake), 0)
                self.assertIn(("POST", "/appAssetLibraryImages"), fake.calls)

    def test_an_uploaded_image_still_processing_is_reviewed_once_ready(self) -> None:
        fake = CreativeFake(library=[self.image("H", self.header, "UPLOAD_COMPLETE"), self.image("S", self.search, "APPROVED")],
                            processing={"H": ["UPLOAD_COMPLETE", "COMPLETE", "PREPARE_FOR_SUBMISSION"]})
        self.assertEqual(self.run_main(fake), 0)
        self.assertNotIn(("POST", "/appAssetLibraryImages"), fake.calls)
        self.assertEqual(fake.processing["H"], [], "the run waits until Apple has processed the image")
        self.assertEqual([related(i, "appAssetLibraryImage") for i in fake.items[fake.submitted[0]]], ["H"])

    def test_processing_failure_or_timeout_stops_before_review(self) -> None:
        fake = CreativeFake(library=[self.image("H", self.header, "UPLOAD_COMPLETE")], processing={"H": ["FAILED"]})
        self.assertEqual(self.run_main(fake), 1)
        self.assertEqual(fake.submitted, [])
        self.assertNotIn(("POST", "/reviewSubmissionItems"), fake.calls)
        fake = CreativeFake(library=[self.image("H", self.header, "UPLOAD_COMPLETE")],
                            processing={"H": ["UPLOAD_COMPLETE"] * 5})
        with mock.patch.object(asc_release, "CREATIVE_PROCESSING_TIMEOUT_SECONDS", 0):
            self.assertEqual(self.run_main(fake), 1)
        self.assertNotIn(("POST", "/reviewSubmissionItems"), fake.calls)

    def test_images_in_review_are_neither_uploaded_nor_placed(self) -> None:
        for state in ("WAITING_FOR_REVIEW", "IN_REVIEW", "ACCEPTED"):
            fake = CreativeFake(library=[self.image("H", self.header, state), self.image("S", self.search, state)])
            with self.subTest(state=state):
                self.assertEqual(self.run_main(fake), 0)
                self.assertEqual(writes(fake), [])

    def test_a_rejected_image_stops_the_run_before_any_write(self) -> None:
        rejected = self.image("H", self.header, "REJECTED")
        rejected["attributes"]["stateDetails"] = [{"code": "IMAGE_QUALITY"}]
        fake = CreativeFake(library=[rejected, self.image("S", self.search, "PREPARE_FOR_SUBMISSION")])
        self.assertEqual(self.run_main(fake), 1)
        self.assertEqual(writes(fake), [])

    def test_a_locked_version_takes_no_new_images(self) -> None:
        for state, attached in (("WAITING_FOR_REVIEW", "B9"), ("READY_FOR_REVIEW", "B9")):
            for library in ([], [self.image("H", self.header, "PREPARE_FOR_SUBMISSION")]):
                fake = CreativeFake(state=state, attached=attached, library=library)
                with self.subTest(state=state, library=bool(library)):
                    self.assertEqual(self.run_main(fake), 1)
                    self.assertEqual(writes(fake), [])

    def test_an_approved_image_on_a_locked_version_waits_without_failing(self) -> None:
        # Approval can land between a submit and a re-run of the store job.
        fake = CreativeFake(state="WAITING_FOR_REVIEW", attached="B9",
                            library=[self.image("H", self.header, "APPROVED"), self.image("S", self.search, "IN_REVIEW")])
        self.assertEqual(self.run_main(fake), 0)
        self.assertEqual(writes(fake), [])

    def test_images_never_go_into_the_versions_draft(self) -> None:
        # The version's draft is picked (and reserved) before any write; the
        # empty draft goes to the version and the images get their own submission.
        fake = CreativeFake(drafts=["EMPTY"], draft_items={"EMPTY": []})
        self.assertEqual(self.submit(fake), 0)
        self.assertEqual(len(fake.submitted), 2)
        self.assertEqual(fake.submitted[-1], "EMPTY", "the version went out in the reserved draft")
        self.assertEqual([related(i, "appStoreVersion") for i in fake.items["EMPTY"]], ["V1"])
        self.assertEqual(self.image_review_drafts(fake), {fake.submitted[0]})
        self.assertNotIn("EMPTY", self.image_review_drafts(fake))

    def test_a_creative_draft_is_never_used_for_the_version(self) -> None:
        library = [self.image("H", self.header, "WAITING_FOR_REVIEW"), self.image("S", self.search, "APPROVED")]
        placements = {"P": {"type": "APP_STORE_SEARCH_RESULTS_ASSET", "image": "S", "loc": "LOC1"}}
        # A draft holding an image (left by hand or another tool) is not the version's.
        fake = CreativeFake(library=library, placements=placements, drafts=["IMAGES"],
                            draft_items={"IMAGES": [image_item("OTHER")]})
        self.assertEqual(self.submit(fake), 0)
        self.assertEqual(fake.items["IMAGES"], [image_item("OTHER")])
        self.assertEqual(len(fake.submitted), 1)
        self.assertNotEqual(fake.submitted[0], "IMAGES")
        self.assertIn(("POST", "/reviewSubmissions"), fake.calls)

    def test_a_ready_for_review_version_its_draft_does_not_hold_stops_before_any_write(self) -> None:
        library = [self.image("H", self.header, "PREPARE_FOR_SUBMISSION")]
        # The only draft holding the version also holds an image, so it is not the version's draft.
        for drafts, items in (([], {}), (["MIXED"], {"MIXED": [version_item(), image_item("X")]})):
            fake = CreativeFake(state="READY_FOR_REVIEW", library=library, drafts=drafts, draft_items=items)
            with self.subTest(drafts=drafts):
                self.assertEqual(self.submit(fake), 1)
                self.assertEqual(writes(fake), [])

    def test_the_draft_holding_this_version_is_reserved_over_others(self) -> None:
        fake = CreativeFake(state="READY_FOR_REVIEW", drafts=["EMPTY", "MINE"],
                            draft_items={"EMPTY": [], "MINE": [version_item()]},
                            library=[self.image("H", self.header, "APPROVED"), self.image("S", self.search, "IN_REVIEW")],
                            placements={"P": {"type": "PRODUCT_PAGE_HEADER_ASSET", "image": "H", "loc": "LOC1"}})
        self.assertEqual(self.submit(fake), 0)
        self.assertEqual(fake.submitted, ["MINE"])
        self.assertEqual(fake.items["EMPTY"], [])

    def test_a_rerun_finishes_the_draft_an_interrupted_review_left(self) -> None:
        library = [self.image("H", self.header, "READY_FOR_REVIEW"), self.image("S", self.search, "PREPARE_FOR_SUBMISSION")]
        # A draft already holding some of the images is finished before an empty one.
        fake = CreativeFake(library=library, drafts=["EMPTY", "PART"],
                            draft_items={"EMPTY": [], "PART": [image_item("H")]})
        self.assertEqual(self.run_main(fake), 0)
        self.assertNotIn(("POST", "/reviewSubmissions"), fake.calls)
        self.assertEqual(fake.submitted, ["PART"])
        self.assertEqual(sorted(related(i, "appAssetLibraryImage") for i in fake.items["PART"]), ["H", "S"])
        self.assertEqual(fake.items["EMPTY"], [])
        # Else an empty draft (a run stopped before it added the images) is used.
        fake = CreativeFake(library=[self.image("S", self.search, "PREPARE_FOR_SUBMISSION")],
                            drafts=["EMPTY"], draft_items={"EMPTY": []})
        self.assertEqual(self.run_main(fake), 0)
        self.assertNotIn(("POST", "/reviewSubmissions"), fake.calls)
        self.assertEqual(fake.submitted, ["EMPTY"])
        # A draft holding anything else is left alone and a new one is created.
        fake = CreativeFake(library=[self.image("S", self.search, "PREPARE_FOR_SUBMISSION")],
                            drafts=["OTHER"], draft_items={"OTHER": [version_item("V0")]})
        self.assertEqual(self.run_main(fake), 0)
        self.assertIn(("POST", "/reviewSubmissions"), fake.calls)
        self.assertEqual(fake.items["OTHER"], [version_item("V0")])
        self.assertNotIn("OTHER", fake.submitted)

    def test_a_creative_submission_holding_other_items_is_not_submitted(self) -> None:
        class Crowded(CreativeFake):
            def post(self, path: str, body: dict) -> dict:
                result = super().post(path, body)
                if path == "/reviewSubmissions":
                    # Something else lands in the new draft before it is submitted.
                    self.items[result["data"]["id"]].append(version_item("V0"))
                return result

        fake = Crowded(library=[self.image("S", self.search, "PREPARE_FOR_SUBMISSION")])
        self.assertEqual(self.run_main(fake), 1)
        self.assertEqual(fake.submitted, [])

    def test_images_apple_would_refuse_fail_before_any_call(self) -> None:
        cases = [
            (self.header, creative_png(3840, 2160), "header.png"),
            (self.header, creative_png(3840, 1646, 6), "header.png"),
            (self.header, jpeg(3840, 1646), "header.jpg"),
            (self.header, jpeg(3840, 1646), "header.png"),
            (self.search, creative_png(3000, 2001), "search.png"),
            (self.search, creative_png(1800, 1200), "search.png"),
            (self.search, creative_png(3900, 2600), "search.png"),
            (self.search, creative_png(1920, 1280, 4), "search.png"),
            (self.search, make_png(1920, 1280, 2, chunks=((b"tRNS", b"\x00" * 6),)), "search.png"),
            (self.search, jpeg(4000, 2666), "search.jpg"),
            (self.search, b"GIF89a", "search.png"),
            # Truncated or corrupt files with the right header fail too.
            (self.header, creative_png(3840, 1646)[:-12], "header.png"),
            (self.header, creative_png(3840, 1646)[:8 + 25], "header.png"),
            (self.search, creative_png(1920, 1280)[: len(creative_png(1920, 1280)) // 2], "search.png"),
        ]
        for path, raw, name in cases:
            original = path.read_bytes()
            path.unlink()
            (path.parent / name).write_bytes(raw)
            fake = CreativeFake()
            with self.subTest(slot=path.parent.name, name=name, raw=raw[:26]):
                self.assertEqual(self.run_main(fake), 1)
                self.assertEqual(fake.calls, [])
            (path.parent / name).unlink()
            path.write_bytes(original)

    def test_sizes_and_formats_apple_takes_pass(self) -> None:
        for name, raw in (("search.jpg", jpeg(1920, 1280)), ("search.jpeg", jpeg(3840, 2560)),
                          ("search.png", creative_png(3840, 2560)), ("search.png", creative_png(3000, 2000))):
            self.search.unlink()
            (self.search.parent / name).write_bytes(raw)
            with self.subTest(name=name, raw=raw[:26]):
                sources = quiet(asc_release.creative_sources, self.dir)
                self.assertEqual([(p, path.name) for p, _, path in sources],
                                 [("PRODUCT_PAGE_HEADER_ASSET", "header.png"), ("APP_STORE_SEARCH_RESULTS_ASSET", name)])
            (self.search.parent / name).unlink()
            self.search.write_bytes(creative_png(1920, 1280))

    def test_a_slot_takes_one_image_and_at_least_one_slot_needs_one(self) -> None:
        (self.header.parent / "header-2.png").write_bytes(creative_png(3840, 1646))
        fake = CreativeFake()
        self.assertEqual(self.run_main(fake), 1)
        self.assertEqual(fake.calls, [])
        (self.header.parent / "header-2.png").unlink()
        # Other files (notes, .DS_Store) do not count; an empty slot is left alone.
        (self.header.parent / "README.md").write_text("notes")
        self.header.unlink()
        self.assertEqual([p for p, _, _ in quiet(asc_release.creative_sources, self.dir)],
                         ["APP_STORE_SEARCH_RESULTS_ASSET"])
        self.search.unlink()
        fake = CreativeFake()
        self.assertEqual(self.run_main(fake), 1)
        self.assertEqual(fake.calls, [])

    def test_the_repository_images_pass_the_local_checks(self) -> None:
        sources = quiet(asc_release.creative_sources, asc_release.DEFAULT_CREATIVE_DIR)
        self.assertEqual([(placement, path.name) for placement, _, path in sources],
                         [("PRODUCT_PAGE_HEADER_ASSET", "fud-ai-header-orb-horizon.png"),
                          ("APP_STORE_SEARCH_RESULTS_ASSET", "fud-ai-search-voice.png")])
        # The live byte sizes (1763332, 2670930) are pinned by ios.creative.sizes in Fud AI's config and
        # checked by config check (Store checks and every prepare).

    def preflight(self, fake: FakeAsc, *, submit: bool = False) -> str:
        return quiet(ios_release.version_preflight, fake, asc_release, version=VERSION, metadata=True,
                     submit=submit, creative=True, creative_dir=self.dir)

    def test_the_preflight_stops_before_the_build_when_the_version_cannot_take_the_images(self) -> None:
        # In a review submission the version takes no new image: found before the build, not after.
        for library in ([], [self.image("H", self.header, "PREPARE_FOR_SUBMISSION")]):
            fake = CreativeFake(state="READY_FOR_REVIEW", library=library,
                                drafts=["MINE"], draft_items={"MINE": [version_item()]})
            with self.subTest(library=bool(library)), self.assertRaises(SystemExit):
                self.preflight(fake)
            self.assertEqual(writes(fake), [])
        # A rejected image stops it in any state.
        rejected = [self.image("H", self.header, "REJECTED"), self.image("S", self.search, "APPROVED")]
        with self.assertRaises(SystemExit):
            self.preflight(CreativeFake(library=rejected))

    def test_the_preflight_passes_what_the_store_step_can_do(self) -> None:
        cases = [
            # An editable version takes new images (uploaded by the store step, not here).
            ("PREPARE_FOR_SUBMISSION", []),
            # Images in review or approved wait for a later run without failing.
            ("READY_FOR_REVIEW", [self.image("H", self.header, "IN_REVIEW"), self.image("S", self.search, "APPROVED")]),
        ]
        for state, library in cases:
            fake = CreativeFake(state=state, library=library, drafts=["MINE"], draft_items={"MINE": [version_item()]})
            with self.subTest(state=state):
                self.assertEqual(self.preflight(fake, submit=True), state)
                self.assertEqual(writes(fake), [])

    def test_the_preflight_checks_a_ready_for_review_versions_draft(self) -> None:
        library = [self.image("H", self.header, "APPROVED"), self.image("S", self.search, "IN_REVIEW")]
        placements = {"P": {"type": "PRODUCT_PAGE_HEADER_ASSET", "image": "H", "loc": "LOC1"}}
        for drafts, items in (([], {}), (["MIXED"], {"MIXED": [version_item(), image_item("X")]})):
            fake = CreativeFake(state="READY_FOR_REVIEW", library=library, placements=placements,
                                drafts=drafts, draft_items=items)
            with self.subTest(drafts=drafts), self.assertRaises(SystemExit):
                self.preflight(fake, submit=True)
            self.assertEqual(writes(fake), [])
            # Without review submission the draft does not matter.
            self.assertEqual(self.preflight(fake, submit=False), "READY_FOR_REVIEW")

    def test_dry_run_checks_the_images_without_calls(self) -> None:
        out = io.StringIO()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("UPLOAD_", "SUBMIT_", "PUBLIC_"))}
        for creative_dir, expected in ((self.dir, 0), (asc_release.DEFAULT_CREATIVE_DIR, 0)):
            with mock.patch.dict(os.environ, {**env, **self.ENV}, clear=True), \
                    mock.patch.object(sys, "argv", ["asc_release.py", "--dry-run", "--creative-dir", str(creative_dir)]), \
                    mock.patch.object(asc_release, "client_from_environment") as client, \
                    redirect_stdout(out), redirect_stderr(out):
                asc_release.main()
            client.assert_not_called()
        self.assertIn("creative=True", out.getvalue())
        self.header.write_bytes(creative_png(3840, 1646, 6))
        with mock.patch.dict(os.environ, {**env, **self.ENV}, clear=True), \
                mock.patch.object(sys, "argv", ["asc_release.py", "--dry-run", "--creative-dir", str(self.dir)]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            asc_release.main()


class RedactionTests(unittest.TestCase):
    """IOS-REL-6: failure artifacts never carry the key or issuer ID."""

    KEY = "TESTKEY0001"
    ISSUER = "00000000-test-4000-8000-issuer000001"

    def secrets(self) -> dict[str, str]:
        return {"ASC_KEY_ID": self.KEY, "ASC_ISSUER_ID": self.ISSUER}

    def test_text_binary_and_utf16_copies_never_survive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "logs"
            dist = logs / "Fud.xcdistributionlogs"
            dist.mkdir(parents=True)
            (logs / "archive.log").write_text(
                f"-authenticationKeyID {self.KEY} -authenticationKeyIssuerID {self.ISSUER}\nAuthKey_{self.KEY}.p8\n"
            )
            (dist / "options.plist").write_bytes(
                b"bplist00\x00\x01" + self.KEY.encode() + b"\x00" + self.ISSUER.upper().encode() + b"\xff"
            )
            (dist / "upload.log").write_bytes(f"key {self.KEY}".encode("utf-16-le"))
            (logs / "clean.log").write_text("nothing to hide")
            outside = Path(tmp) / "outside.txt"
            outside.write_text(self.KEY)
            (logs / "link.txt").symlink_to(outside)

            changed, removed = redact_credential_ids.redact_folder(logs, self.secrets())

            text = (logs / "archive.log").read_text()
            self.assertEqual(
                text,
                "-authenticationKeyID <ASC_KEY_ID> -authenticationKeyIssuerID <ASC_ISSUER_ID>\nAuthKey_<ASC_KEY_ID>.p8\n",
            )
            plist = (dist / "options.plist").read_bytes()
            self.assertTrue(plist.startswith(b"bplist00\x00\x01<ASC_KEY_ID>\x00<ASC_ISSUER_ID>"))
            self.assertFalse((dist / "upload.log").exists(), "UTF-16 copies are removed")
            self.assertFalse((logs / "link.txt").exists(), "links out of the folder are removed")
            self.assertEqual(outside.read_text(), self.KEY, "the link target is untouched")
            self.assertEqual((logs / "clean.log").read_text(), "nothing to hide")
            self.assertEqual(changed, 2)
            self.assertEqual(len(removed), 2)
            for path in logs.rglob("*"):
                if path.is_file():
                    self.assertFalse(
                        redact_credential_ids.remaining_ids(path.read_bytes(), [self.KEY, self.ISSUER]), path
                    )

    def test_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "export.log").write_text(f"--apiKey {self.KEY}")
            out = io.StringIO()
            with mock.patch.dict(os.environ, self.secrets()), redirect_stdout(out):
                self.assertEqual(redact_credential_ids.main(["redact", tmp]), 0)
            self.assertEqual((Path(tmp) / "export.log").read_text(), "--apiKey <ASC_KEY_ID>")
            with mock.patch.dict(os.environ, {"ASC_KEY_ID": "", "ASC_ISSUER_ID": ""}), redirect_stdout(io.StringIO()):
                self.assertEqual(redact_credential_ids.main(["redact", tmp]), 0)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(redact_credential_ids.main(["redact"]), 2)


class PrintGatesTests(unittest.TestCase):
    """P-21: the printed summary never shows an invalid switch as off."""

    def run_print(self, env: dict[str, str]) -> str:
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("IOS_", "ANDROID_", "STORE_"))}
        clean.update(env)
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean, clear=True), \
                mock.patch.object(sys, "argv", ["print_gates.py", "--platform", "all"]), redirect_stdout(out):
            print_gates.main()
        return out.getvalue()

    def test_invalid_values_are_shown_as_invalid(self) -> None:
        output = self.run_print({"IOS_SUBMIT_REVIEW": "maybe", "ANDROID_RELEASE_AUTOMATION": " ON "})
        self.assertIn("IOS_SUBMIT_REVIEW=INVALID 'maybe' (a release run fails)", output)
        self.assertIn("ANDROID_RELEASE_AUTOMATION=true", output)
        self.assertIn("IOS_UPLOAD_BUILD=false (unset)", output)
        self.assertIn("invalid value", output)
        self.assertIn("one or more live gates are on", output)

    def test_create_version_switch_is_listed(self) -> None:
        output = self.run_print({"IOS_RELEASE_AUTOMATION": "true", "IOS_CREATE_VERSION": "true"})
        self.assertIn("IOS_CREATE_VERSION=true\n", output)
        self.assertIn("one or more live gates are on", output)
        self.assertIn("IOS_CREATE_VERSION=INVALID", self.run_print({"IOS_CREATE_VERSION": "maybe"}))

    def test_everything_off(self) -> None:
        output = self.run_print({"IOS_RELEASE_AUTOMATION": "false"})
        self.assertIn("IOS_RELEASE_AUTOMATION=false\n", output)
        self.assertIn("all gates off", output)
        self.assertNotIn("INVALID", output)


class ReleaseNotesTests(unittest.TestCase):
    TEXT = (
        "# Release notes\n\n## Unreleased\n\nWork in progress.\n\n"
        "## ios-v7.2\n\nShipped.\n\n## android-v7.2\n\nBeta.\n\n## ios-v7.3\n\n## v7.0\n\nOld.\n"
    )

    def run_cli(self, *args: str, text: str | None = TEXT) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as root:
            if text is not None:
                (Path(root) / "RELEASE_NOTES.md").write_text(text, encoding="utf-8")
            with mock.patch.object(release_notes, "ROOT", Path(root)), redirect_stdout(out), redirect_stderr(err):
                try:
                    release_notes.main(list(args))
                except SystemExit as exc:
                    return (exc.code if isinstance(exc.code, int) else 1), out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def test_exact_tag_sections(self) -> None:
        self.assertEqual(release_notes.notes_for_tag("ios-v7.2", self.TEXT), "Shipped.")
        self.assertEqual(release_notes.notes_for_tag("android-v7.2", self.TEXT), "Beta.")
        self.assertEqual(release_notes.notes_for_tag("v7.0", self.TEXT), "Old.")
        self.assertIsNone(release_notes.section_for_tag("ios-v7.4", self.TEXT))
        with self.assertRaisesRegex(ValueError, "Add a reviewed ## ios-v7.4"):
            release_notes.notes_for_tag("ios-v7.4", self.TEXT)

    def test_empty_section_and_unreleased_always_fail(self) -> None:
        for strict in (True, False):
            lookup = release_notes.notes_for_tag if strict else release_notes.section_for_tag
            with self.subTest(strict=strict):
                with self.assertRaisesRegex(ValueError, "empty"):
                    lookup("ios-v7.3", self.TEXT)
                with self.assertRaisesRegex(ValueError, "Unreleased"):
                    lookup("Unreleased", self.TEXT)

    def test_missing_notes_fail_unless_optional(self) -> None:
        code, out, _ = self.run_cli("ios-v7.4")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        # A tag without notes still gets a GitHub Release (generated notes).
        code, out, err = self.run_cli("--if-present", "ios-v7.4")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("no ## ios-v7.4 section", err)
        code, out, _ = self.run_cli("--if-present", "ios-v7.2")
        self.assertEqual((code, out), (0, "Shipped.\n"))
        code, _, _ = self.run_cli("--if-present", "ios-v7.3")
        self.assertEqual(code, 2, "an empty section is malformed even when notes are optional")

    def test_duplicate_sections_fail(self) -> None:
        text = self.TEXT + "\n## ios-v7.2\n\nShipped again.\n"
        for lookup in (release_notes.notes_for_tag, release_notes.section_for_tag):
            with self.subTest(lookup=lookup.__name__), self.assertRaisesRegex(ValueError, "2 ## ios-v7.2 sections"):
                lookup("ios-v7.2", text)
        self.assertEqual(release_notes.notes_for_tag("android-v7.2", text), "Beta.")
        code, out, err = self.run_cli("--if-present", "ios-v7.2", text=text)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("keep exactly one", err)

    def test_missing_notes_file_is_missing_notes(self) -> None:
        code, out, err = self.run_cli("--if-present", "ios-v7.2", text=None)
        self.assertEqual((code, out), (0, ""))
        self.assertIn("no ## ios-v7.2 section", err)
        code, out, err = self.run_cli("ios-v7.2", text=None)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Add a reviewed ## ios-v7.2", err)


class IosWhatsNewTests(unittest.TestCase):
    def prepare(self, appstore: str) -> tuple[int, str, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "APPSTORE.md").write_text(appstore, encoding="utf-8")
        argv = ["prepare_whats_new.py", "--platform", "ios", "--tag", TAG, "--out", str(root / "out")]
        out = io.StringIO()
        with mock.patch.object(prepare_whats_new, "ROOT", root), mock.patch.object(sys, "argv", argv), \
                redirect_stdout(out), redirect_stderr(out):
            try:
                prepare_whats_new.main()
            except SystemExit as exc:
                return (exc.code if isinstance(exc.code, int) else 1), out.getvalue(), root
        return 0, out.getvalue(), root

    def test_writes_whats_new_for_asc(self) -> None:
        code, output, root = self.prepare("## What's New (v7.2)\n```\n  Fixes.\n```\n")
        self.assertEqual(code, 0, output)
        written = root / "out" / "ios" / "en-US" / "whats_new.txt"
        self.assertEqual(written.read_text(encoding="utf-8"), "Fixes.\n")

    def test_missing_empty_or_too_long_text_fails(self) -> None:
        cases = {
            "no heading": "## Description\n```\nApp\n```\n",
            "no fence": "## What's New\nFixes.\n## Privacy URL\n",
            "empty": "## What's New\n```\n\n```\n",
            "too long": "## What's New\n```\n" + "x" * 4001 + "\n```\n",
        }
        for label, text in cases.items():
            with self.subTest(label):
                code, _, _ = self.prepare(text)
                self.assertEqual(code, 1)
        code, output, _ = self.prepare("## What's New\n```\n" + "x" * 4000 + "\n```\n")
        self.assertEqual(code, 0, output)

    def test_markdown_is_rejected_plain_bullets_are_fine(self) -> None:
        for label, body in {
            "bold": "**New** logging",
            "link": "Read [the notes](https://fud-ai.app)",
            "code": "Use `Settings` to switch",
            "heading": "# What changed",
        }.items():
            with self.subTest(label):
                code, output, _ = self.prepare(f"## What's New\n```\n{body}\n```\n")
                self.assertEqual(code, 1)
                self.assertIn("plain text", output)
        plain = "NEW\n• Faster logging → fewer taps\n- Fixes\n5*3 = 15, snake_case stays"
        code, output, _ = self.prepare(f"## What's New\n```\n{plain}\n```\n")
        self.assertEqual(code, 0, output)


if __name__ == "__main__":
    unittest.main()
