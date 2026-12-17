"""The reusable workflows and the job-setup action: interfaces, permissions, pins and shell hygiene (PyYAML)."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

TOOL_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = TOOL_ROOT / ".github" / "workflows"
ASC = ("APP_STORE_CONNECT_API_KEY_ID", "APP_STORE_CONNECT_ISSUER_ID", "APP_STORE_CONNECT_API_KEY_P8")
KEYSTORE = ("ANDROID_KEYSTORE_BASE64", "ANDROID_KEYSTORE_PASSWORD", "ANDROID_KEY_ALIAS", "ANDROID_KEY_PASSWORD")
# The third-party actions the reusable workflows and job-setup may use. Their pins are not listed
# here: Dependabot bumps them (one grouped PR moves every file), and test_pins keeps them consistent.
RELEASE_ACTIONS = {"actions/checkout", "actions/setup-python", "actions/cache", "actions/upload-artifact",
                   "actions/setup-java", "gradle/actions/setup-gradle", "sigstore/cosign-installer",
                   "actions/attest-build-provenance", "r0adkll/upload-google-play",
                   # v0.2.0: the source archive hand-off (Scowld) and the Android SDK packages (Verceltics).
                   "actions/download-artifact", "android-actions/setup-android", "actions/setup-node"}
PUBLISHERS = {
    "publish-github.yml": ({"version", "artifact"}, {"contents": "write", "actions": "read"}),
    "publish-homebrew.yml": ({"version", "tap", "path", "asset"}, {"contents": "read"}),
    "publish-npm.yml": ({"version", "package", "artifact"}, {"contents": "read", "actions": "read", "id-token": "write"}),
    "publish-pypi.yml": ({"version", "package", "artifact"}, {"contents": "read"}),
}
SCALAR_OUTPUTS = {"mode", "create_version", "build", "upload_build", "listing", "whats_new", "screenshots", "creative",
                  "submit", "public_release", "asc", "poll_seconds", "wait_minutes", "marketing_version",
                  "build_number", "tool_sha", "upload_started_at", "build_id", "github_release", "production",
                  "play_upload", "play_tracks"}

# file: (job id, runner, timeout, permissions, inputs {name: required}, secrets {name: required}, outputs)
INTERFACES = {
    "ios-prepare.yml": ("prepare", "ubuntu-latest", 15, {"contents": "read"},
                        {"config": False, "marketing_version": False}, {name: False for name in ASC},
                        ["mode", "create_version", "build", "upload_build", "listing", "whats_new", "screenshots",
                         "creative", "submit", "public_release", "asc", "poll_seconds", "wait_minutes",
                         "marketing_version", "build_number", "tool_sha"]),
    "ios-build.yml": ("build", "${{ inputs.runner }}", 90, {"contents": "read"},
                      {"config": False, "runner": False, "gates": True, "mode": True, "marketing_version": True,
                       "build_number": True, "tool_sha": True},
                      {**{name: True for name in ASC}, "IOS_DEV_SIGNING_P12_BASE64": True,
                       "IOS_DEV_SIGNING_P12_PASSWORD": True}, ["upload_started_at"]),
    "ios-wait-for-build.yml": ("wait-for-build", "ubuntu-latest", 310, {"contents": "read"},
                               {"config": False, "marketing_version": True, "build_number": True,
                                "upload_started_at": True, "wait_minutes": True, "poll_seconds": True,
                                "tool_sha": True}, {name: True for name in ASC}, ["build_id"]),
    "ios-app-store-connect.yml": ("app-store-connect", "ubuntu-latest", 60, {"contents": "read"},
                                  {"config": False, **{name: True for name in (
                                      "gates", "marketing_version", "build_number", "build_id", "upload_build",
                                      "listing", "whats_new", "screenshots", "creative", "submit", "public_release",
                                      "tool_sha")}}, {name: True for name in ASC}, []),
    "ios-github-release.yml": ("github-release", "ubuntu-latest", 10, {"contents": "write"},
                               {"config": False, "gates": True, "marketing_version": True, "uploaded_build": True,
                                "tool_sha": True}, {}, []),
    "ios-source-archive.yml": ("source-archive", "ubuntu-latest", 10,
                               {"contents": "read", "id-token": "write", "attestations": "write"},
                               {"config": False, "gates": True, "marketing_version": True, "uploaded_build": True,
                                "tool_sha": True}, {}, []),
    "ios-store-plan.yml": ("store-plan", "ubuntu-latest", 15, {"contents": "read"},
                           {"config": False, "marketing_version": True, "tool_sha": True},
                           {name: True for name in ASC}, []),
    "android-gates.yml": ("gates", "ubuntu-latest", 10, {"contents": "read", "actions": "read"}, {"config": False},
                          {"PLAY_SERVICE_ACCOUNT_JSON": False},
                          ["mode", "build", "github_release", "listing", "whats_new", "screenshots", "production",
                           "play_upload", "play_tracks", "tool_sha"]),
    "android-publish.yml": ("release", "ubuntu-latest", 60,
                            {"contents": "write", "id-token": "write", "attestations": "write", "actions": "read"},
                            {"config": False, "keystore_only": False, **{name: True for name in (
                                "gates", "mode", "build", "github_release", "listing", "whats_new", "screenshots",
                                "production", "play_upload", "play_tracks", "tool_sha")}},
                            # The key alias and password: only keystore-properties signing uses them.
                            {"ANDROID_KEYSTORE_BASE64": True, "ANDROID_KEYSTORE_PASSWORD": True,
                             "ANDROID_KEY_ALIAS": False, "ANDROID_KEY_PASSWORD": False,
                             "PLAY_SERVICE_ACCOUNT_JSON": False}, []),
    "android-store-plan.yml": ("store-plan", "ubuntu-latest", 15, {"contents": "read"},
                               {"config": False, "tool_sha": True}, {"PLAY_SERVICE_ACCOUNT_JSON": False}, []),
    "checks.yml": ("checks", "ubuntu-latest", 15, {"contents": "read"}, {"config": False}, {}, []),
}
FIRST_JOBS = {"ios-prepare.yml", "android-gates.yml", "checks.yml"}
SETUP_JOBS = {"ios-prepare.yml": "ios-prepare", "ios-build.yml": "ios-build", "ios-wait-for-build.yml": "ios-wait-for-build",
              "ios-app-store-connect.yml": "ios-app-store-connect", "ios-github-release.yml": "ios-github-release",
              "ios-store-plan.yml": "ios-store-plan", "android-gates.yml": "android-gates",
              "android-publish.yml": "android-publish", "android-store-plan.yml": "android-store-plan",
              "checks.yml": "checks"}


PIN = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")


def collect_pins(files: list[tuple[str, str]]) -> tuple[dict[str, set[tuple[str, str]]], list[str]]:
    """({action: {(sha, version)}}, malformed pins) over (file name, text) pairs; local and
    store-release refs are skipped (the probe pins this repository's own commit)."""
    pins: dict[str, set[tuple[str, str]]] = {}
    malformed: list[str] = []
    for name, text in files:
        for number, line in enumerate(text.splitlines(), 1):
            match = PIN.match(line)
            if not match:
                continue
            target, rest = match.groups()
            if target.startswith("./") or target.startswith("apoorvdarshan/store-release/"):
                continue
            action, _, ref = target.partition("@")
            comment = rest.strip()
            if not re.fullmatch(r"[0-9a-f]{40}", ref) or not re.fullmatch(r"# v\d+\.\d+\.\d+", comment):
                malformed.append(f"{name} line {number}: {target}{rest}")
                continue
            pins.setdefault(action, set()).add((ref, comment[2:]))
    return pins, malformed


def load(name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / name).read_text())
    data["on"] = data.pop(True)
    return data


def only_job(data: dict) -> tuple[str, dict]:
    (job_id, job), = data["jobs"].items()
    return job_id, job


class ReusableWorkflowTests(unittest.TestCase):
    def test_ci_triggers(self) -> None:
        self.assertEqual(set(load("ci.yml")["on"]), {"workflow_dispatch", "workflow_call"})

    def test_app_workflows(self) -> None:
        reusable = sorted(p.name for p in WORKFLOWS.glob("*.yml") if "workflow_call" in load(p.name)["on"]
                          and p.name != "ci.yml" and not p.name.startswith("probe"))
        self.assertEqual(reusable, sorted(INTERFACES.keys() | PUBLISHERS.keys()))

    def test_distribution_jobs_are_opt_in(self) -> None:
        for name, (inputs, permissions) in PUBLISHERS.items():
            with self.subTest(workflow=name):
                data = load(name)
                self.assertEqual(list(data["on"]), ["workflow_call"])
                spec = data["on"]["workflow_call"]["inputs"]
                self.assertEqual(set(spec), inputs | {"dry-run"})
                self.assertIs(spec["dry-run"]["default"], True)
                self.assertEqual(spec["dry-run"]["type"], "boolean")
                for key in inputs:
                    self.assertIs(spec[key]["required"], True)
                job = only_job(data)[1]
                self.assertEqual(job["permissions"], permissions)
                self.assertLessEqual(job["timeout-minutes"], 15)
                checkout, = [s["with"] for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
                self.assertEqual(checkout["repository"], "${{ job.workflow_repository }}")
                self.assertEqual(checkout["ref"], "${{ job.workflow_sha }}")
                self.assertIs(checkout["persist-credentials"], False)
                for _, script in self.run_scripts(name):
                    self.assertNotIn("${{", script)

    def test_interfaces_permissions_and_timeouts(self) -> None:
        for name, (job_id, runner, timeout, permissions, inputs, secrets, outputs) in INTERFACES.items():
            with self.subTest(workflow=name):
                data = load(name)
                self.assertEqual(list(data["on"]), ["workflow_call"])
                call = data["on"]["workflow_call"]
                self.assertEqual({key: bool(value.get("required", False)) for key, value in (call.get("inputs") or {}).items()},
                                 inputs)
                self.assertEqual(call["inputs"]["config"]["default"], "store/store-release.toml")
                self.assertEqual({key: value["required"] for key, value in (call.get("secrets") or {}).items()}, secrets)
                self.assertEqual(list(call.get("outputs") or {}), outputs)
                for output, spec in (call.get("outputs") or {}).items():
                    self.assertEqual(spec["value"], f"${{{{ jobs.{job_id}.outputs.{output} }}}}")
                self.assertEqual(data["permissions"], {"contents": "read"})
                self.assertEqual(data["defaults"], {"run": {"shell": "bash"}})
                self.assertNotIn("concurrency", data)
                found_id, job = only_job(data)
                self.assertEqual(found_id, job_id)
                self.assertEqual(job["runs-on"], runner)
                self.assertEqual(job["timeout-minutes"], timeout)
                self.assertEqual(job["permissions"], permissions)
                self.assertNotIn("concurrency", job)
                self.assertTrue(set(job.get("outputs") or {}) <= SCALAR_OUTPUTS)
                self.assertEqual(sorted(job.get("outputs") or {}), sorted(outputs))
                for value in (job.get("env") or {}).values():
                    self.assertNotIn("secrets.", str(value), "secrets live in step env, never at job level")
        self.assertGreater(INTERFACES["ios-wait-for-build.yml"][2], 300)

    def test_every_job_starts_with_the_setup_sequence(self) -> None:
        for name, job_name in SETUP_JOBS.items():
            with self.subTest(workflow=name):
                steps = only_job(load(name))[1]["steps"]
                start = next(i for i, step in enumerate(steps) if step.get("name") == "Check out the app's store-release config")
                for step in steps[:start]:
                    self.assertIn("secrets", step["name"].lower(), "only a secret presence check comes before setup")
                    self.assertNotIn("python3", step.get("run", ""))
                app, tool, setup = steps[start:start + 3]
                self.assertEqual(app["with"], {"path": "app", "persist-credentials": False, "filter": "blob:none",
                                               "sparse-checkout-cone-mode": False,
                                               "sparse-checkout": "/${{ inputs.config }}"})
                self.assertEqual(tool["with"], {"repository": "${{ job.workflow_repository }}",
                                                "ref": "${{ job.workflow_sha }}", "path": ".store-release",
                                                "persist-credentials": False})
                self.assertEqual(setup["uses"], "./.store-release/.github/actions/job-setup")
                expected = {"job": job_name, "config": "${{ inputs.config }}", "tool-sha": "${{ job.workflow_sha }}"}
                if name not in FIRST_JOBS:
                    expected["expected-tool-sha"] = "${{ inputs.tool_sha }}"
                self.assertEqual(setup["with"], expected)

    def test_pins(self) -> None:
        """Every third-party action is pinned to a full commit SHA with a # vX.Y.Z comment, and each action
        to the same SHA and version in every file, so a half-applied bump fails while a Dependabot bump
        (which moves every file at once) passes."""
        files = [(path.name, path.read_text()) for path in
                 sorted(WORKFLOWS.glob("*.yml")) + [TOOL_ROOT / ".github/actions/job-setup/action.yml"]]
        pins, malformed = collect_pins(files)
        self.assertEqual(malformed, [])
        for action, found in sorted(pins.items()):
            with self.subTest(action=action):
                self.assertEqual(len(found), 1, f"{action} is pinned to {sorted(found)}; use one pin everywhere")
        release, _ = collect_pins([(name, text) for name, text in files if name in INTERFACES or name in PUBLISHERS or name == "action.yml"])
        self.assertEqual(set(release), RELEASE_ACTIONS, "a new action in the release path needs review here")

    def test_the_pin_rule(self) -> None:
        old, new = "3" * 40, "1" * 40
        bumped = [("a.yml", f"      - uses: actions/checkout@{new} # v7.0.2\n"),
                  ("b.yml", f"      - uses: actions/checkout@{new} # v7.0.2\n")]
        self.assertEqual(collect_pins(bumped), ({"actions/checkout": {(new, "v7.0.2")}}, []))
        half = [bumped[0], ("b.yml", f"      - uses: actions/checkout@{old} # v7.0.1\n")]
        self.assertEqual(collect_pins(half)[0], {"actions/checkout": {(new, "v7.0.2"), (old, "v7.0.1")}})
        loose = [("c.yml", "    uses: actions/checkout@v7\n    uses: actions/setup-python@" + new + "\n"
                           "    uses: ./.github/actions/job-setup\n"
                           "    uses: apoorvdarshan/store-release/.github/workflows/x.yml@" + old + " # probe\n")]
        self.assertEqual(collect_pins(loose), ({}, ["c.yml line 1: actions/checkout@v7",
                                                    f"c.yml line 2: actions/setup-python@{new}"]))

    def test_every_job_declares_its_permissions(self) -> None:
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for job_id, job in load(path.name)["jobs"].items():
                with self.subTest(workflow=path.name, job=job_id):
                    self.assertIn("permissions", job, "explicit permissions on every job")

    def run_scripts(self, name: str) -> list[tuple[str, str]]:
        return [(step.get("name", "?"), step["run"]) for step in only_job(load(name))[1]["steps"] if "run" in step]

    def test_shell_hygiene(self) -> None:
        for name in INTERFACES:
            for step, script in self.run_scripts(name):
                with self.subTest(workflow=name, step=step):
                    self.assertNotIn("${{", script, "expressions reach shell only through env:")
                    for match in re.finditer(r"python3(\s+\S+){0,3}", script):
                        invocation = match.group(0)
                        self.assertTrue(invocation.startswith(("python3 -I -u .store-release/run.py",
                                                               "python3 -m pip install", "python3 -m pip check",
                                                               "python3 -I -c")), invocation)
                    for install in re.findall(r"python3 -m pip install[^\n]*(?:\\\n[^\n]*)*", script):
                        self.assertIn("--require-hashes", install)
                    for command in ("screenshots stage", "listing prepare", "whats-new prepare"):
                        for call in re.findall(rf"{command}[^\n]*", script):
                            self.assertRegex(call, r'--out "\$RUNNER_TEMP/')

    def test_secrets_never_inherit(self) -> None:
        for path in sorted(WORKFLOWS.glob("*.yml")):
            self.assertNotIn("secrets: inherit", path.read_text(), path.name)

    def test_store_checks_pass_without_listing_or_whats_new(self) -> None:
        # An app without [*.listing] and [*.whats_new] prepares no files; the inspection upload
        # must not fail its Store checks for that (Coincide's first iOS version has neither).
        _, job = only_job(load("checks.yml"))
        (upload,) = [step for step in job["steps"] if step.get("name") == "Upload prepared artifacts (inspection only)"]
        self.assertEqual(upload["with"]["if-no-files-found"], "ignore")
        self.assertEqual(upload["with"]["path"].split(), ["${{", "runner.temp", "}}/whatsnew", "${{", "runner.temp",
                                                          "}}/listing"])

    def test_the_android_release_job_contract(self) -> None:
        job_id, job = only_job(load("android-publish.yml"))
        self.assertEqual(job_id, "release")
        uploads = [step["name"] for step in job["steps"] if step.get("name", "").startswith("Upload to Play")]
        # Two per flow: the standard flow's (plaintext key) and the verceltics flow's (key file).
        self.assertEqual(len(uploads), 4)
        for step in job["steps"]:
            if step.get("name", "").startswith("Upload to Play"):
                flow = "!=" if "ported flow" in step["name"] else "=="
                self.assertIn(f"env.STORE_RELEASE_ANDROID_FLOW {flow} 'standard'", step["if"])
        for step in job["steps"]:
            if step.get("uses", "").startswith("r0adkll/upload-google-play"):
                self.assertIn("inputs.play_tracks != ''", step["if"])
                self.assertNotIn("releaseName", step["with"])

    def test_what_can_fail_runs_before_anything_is_built(self) -> None:
        def steps(name: str) -> list[dict]:
            return only_job(load(name))[1]["steps"]

        def index(found: list[dict], name: str) -> int:
            return [step.get("name") for step in found].index(name)

        # The config's pins on every iOS prepare (fud-ai's unit tests checked these facts there).
        prepare = steps("ios-prepare.yml")
        pinned = prepare[index(prepare, "Check the app files the config pins")]
        self.assertNotIn("if", pinned)
        self.assertEqual(pinned["run"], "python3 -I -u .store-release/run.py --app-root app config check --pinned")
        self.assertLess(index(prepare, "Check the app files the config pins"), index(prepare, "Resolve iOS release switches"))
        self.assertIn("config check --files", "\n".join(step.get("run", "") for step in steps("checks.yml")))
        # STORE_SYNC_REVENUECAT on every Android tag run, before anything is built; the gate stays in the release job.
        gates = steps("android-gates.yml")
        switch = gates[index(gates, "Check the RevenueCat switch")]
        self.assertEqual(switch["if"], "github.event_name == 'push' && env.STORE_RELEASE_ANDROID_FLOW == 'standard'")
        self.assertEqual(switch["env"], {"STORE_SYNC_REVENUECAT": "${{ vars.STORE_SYNC_REVENUECAT }}"})
        self.assertIn("revenuecat-gate --check-switch", switch["run"])
        publish = steps("android-publish.yml")
        gate = publish[index(publish, "RevenueCat catalog sync (gated)")]
        self.assertEqual(gate["run"], "python3 -I -u .store-release/run.py --app-root app revenuecat-gate")
        self.assertLess(index(publish, "Play listing / screenshots upload"), index(publish, "RevenueCat catalog sync (gated)"))

    def test_the_plans_name_store_releases_own_commit(self) -> None:
        for name in ("ios-store-plan.yml", "android-store-plan.yml"):
            plan = [step for step in only_job(load(name))[1]["steps"] if step.get("name", "").startswith("Plan what")]
            with self.subTest(workflow=name):
                self.assertEqual(len(plan), 1)
                self.assertEqual(plan[0]["env"]["TOOL_SHA"], "${{ job.workflow_sha }}")

    def test_the_build_job_never_installs_the_lock(self) -> None:
        for _, script in self.run_scripts("ios-build.yml"):
            self.assertNotIn("pip install", script)

    def test_job_setup_action(self) -> None:
        action = yaml.safe_load((TOOL_ROOT / ".github/actions/job-setup/action.yml").read_text())
        self.assertEqual(sorted(action["inputs"]), ["config", "expected-tool-sha", "job", "tool-sha"])
        self.assertEqual(action["runs"]["using"], "composite")
        steps = action["runs"]["steps"][1:]
        scripts = [step["run"] for step in steps]
        for script in scripts:
            self.assertNotIn("${{", script)
        order = ["tool check --tool-sha", "config check", "paths --job", "fetch-app-files.sh", "config export --job"]
        joined = "\n".join(scripts)
        self.assertEqual(sorted(order, key=joined.index), order)
        # The job token reaches the lazy blob fetch (private app repositories) and nothing else: only the
        # fetch step has it, and its script runs git alone, with the token as environment config.
        with_token = [step for step in steps if "github.token" in str(step.get("env", {}))]
        self.assertEqual(len(with_token), 1)
        fetch = with_token[0]
        self.assertEqual(fetch["env"], {"FETCH_TOKEN": "${{ github.token }}"})
        self.assertEqual(fetch["run"], 'bash "$GITHUB_ACTION_PATH/fetch-app-files.sh" app '
                                       '"$RUNNER_TEMP/store-release-paths.txt"')
        script = (TOOL_ROOT / ".github/actions/job-setup/fetch-app-files.sh").read_text()
        self.assertIn('GIT_CONFIG_KEY_0="http.${GITHUB_SERVER_URL:-https://github.com}/.extraheader"', script)
        self.assertIn('echo "::add-mask::$auth"', script)
        self.assertIn("unset FETCH_TOKEN", script)
        commands = [line.strip() for line in script.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertFalse([line for line in commands if "python" in line or "git config" in line or "curl" in line])
        self.assertEqual([line for line in commands if line.startswith("git ")],
                         ['git -C "$app" sparse-checkout set --no-cone --stdin < "$patterns"'])

    def test_the_fetch_script_checks_out_the_patterns(self) -> None:
        """fetch-app-files.sh against a local blobless clone (the token part needs GitHub: CI runs it there)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / "origin"
            origin.mkdir()
            env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "HOME": tmp, "GIT_AUTHOR_NAME": "t",
                   "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
            env.pop("FETCH_TOKEN", None)

            def git(*args, cwd=origin):
                subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)

            git("init", "-q", "-b", "main")
            git("config", "uploadpack.allowFilter", "true")
            for name in ("store/store-release.toml", "ios/App/main.swift", "big/corpus.bin"):
                (origin / name).parent.mkdir(parents=True, exist_ok=True)
                (origin / name).write_text(name)
            git("add", ".")
            git("commit", "-q", "-m", "x")
            git("clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{origin}", "app", cwd=tmp_path)
            git("sparse-checkout", "set", "--no-cone", "/store/store-release.toml", cwd=tmp_path / "app")
            git("checkout", "-q", "main", cwd=tmp_path / "app")
            (tmp_path / "paths.txt").write_text("/store/store-release.toml\n/ios/\n")
            subprocess.run(["bash", str(TOOL_ROOT / ".github/actions/job-setup/fetch-app-files.sh"),
                            str(tmp_path / "app"), str(tmp_path / "paths.txt")], env=env, check=True,
                           capture_output=True)
            self.assertTrue((tmp_path / "app/ios/App/main.swift").is_file())
            self.assertFalse((tmp_path / "app/big").exists())
            self.assertNotIn("extraheader", (tmp_path / "app/.git/config").read_text())

if __name__ == "__main__":
    unittest.main()
