# Changelog

All notable changes to store-release. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[SemVer](https://semver.org/) ([release process](docs/release-process.md)). Every
release section has an `Impact:` line: `checks-only`, `validation`, `release-path`
or `config-breaking`.

## [Unreleased]

## [0.7.0] - 2026-12-17

Impact: release-path

### Added

- Publish tested build artifacts as a GitHub Release, with a matching stable tag
  and SHA-256 verification. A retry checks existing assets instead of replacing them.
- Release JavaScript packages to npm, prepare and verify Python distributions for
  PyPI, and update a single-asset Homebrew cask or formula from a GitHub release.
  Each guide includes a dry run and the permissions needed to publish.

- Validate an extension ZIP and check or submit a Chrome Web Store release with a standalone helper.

### Changed

- Run store-release's CI manually on the release commit. The release workflow
  still requires all six checks to pass.

### App actions required

Existing iOS and Android callers need no changes. For other projects, choose the
[workflow for your distribution channel](https://github.com/apoorvdarshan/store-release/tree/v0.7.0#store-release)
and pin its release commit.

### Verification

The [release checks](https://github.com/apoorvdarshan/store-release/actions/workflows/ci.yml)
cover the package, mobile workflows, publishing safeguards and retry behavior.
Registry tests use fixtures and do not publish test packages.

## [0.6.1] - 2026-12-07

Impact: release-path

### Fixed

- Standard iOS releases with `IOS_UPLOAD_LISTING` on now upload the subtitle. It was read
  from APPSTORE.md (`## Subtitle (30 chars max)`) and capped at 30 characters before the
  build, but never sent, so a changed subtitle never reached App Store Connect. It goes to
  the `ios.locale` localization of the app info that ships with the version (the one App
  Store Connect lists that is neither on sale nor replaced), only when it differs. No such
  app info, more than one, or a missing localization stops the listing step before
  anything is written. A `WAITING_FOR_REVIEW` re-run compares the subtitle with the
  repository like the other listing fields, and the store plan lists the change with its
  lengths. The app name and privacy URL are still never uploaded; the ported flows are
  unchanged.
- The advisory `canary (fud-ai)` check passes again (Impact `checks-only`: store-release's
  own CI). `tests/canary/fud-ai.toml` expects Fud AI's current screenshot sets: 8 iPhone,
  8 iPad, 10 iPhone Duo, 1 Apple Watch and 8 Play frames. An expectation can now list
  more than one frame size in file name order, since the iPhone Duo set holds the inner
  screen's frames and then the outer one's. A malformed expectation stops the canary
  before any step runs.

### Security

- opentelemetry-api 1.45.2 in the runtime lock (`requirements.txt`, which reaches it
  through google-api-core; Dependabot, #36):
  [GHSA-xcq7-p3pf-p88h](https://github.com/advisories/GHSA-xcq7-p3pf-p88h) (medium,
  unbounded `tracestate` parsing, fixed in 1.45.1) and
  [GHSA-mf5v-w3w3-f6cg](https://github.com/advisories/GHSA-mf5v-w3w3-f6cg) (medium,
  quadratic-time `traceparent` parsing, fixed in 1.45.2).

### Changed

- The runtime lock takes google-api-python-client 2.202.0 and google-auth 2.63.1, inside
  the `android` extra's ranges; the checks lock takes PyYAML 6.0.4, the dist lock hatchling
  1.33.0 and the lint lock ruff 0.17.6 (Dependabot, #43).
- Actions (Dependabot, #42): actions/setup-python 7.1.0 (every job, through job-setup);
  actions/setup-java 6.3.0 and gradle/actions/setup-gradle 6.4.1 (`android-publish.yml`);
  sigstore/cosign-installer 4.1.3, which installs cosign 3.1.4 (`android-publish.yml`,
  `ios-source-archive.yml`, `release.yml`); github/codeql-action 4.39.4,
  actions/dependency-review-action 5.0.1. From setup-java
  6.3 on, Java compiler output is no longer turned into pull request annotations; the build
  log is unchanged.

### App actions required

None: no config, caller, switch or secret changes. Dependabot's store-release bump moves
the callers' pins and version comments; as a `release-path` release, validate it
([how apps receive a release](docs/release-process.md#how-apps-receive-a-release)). With
`IOS_UPLOAD_LISTING` on, the next tag run sets the App Store subtitle to APPSTORE.md's when
they differ, so check that section (or a validation run's store plan) before tagging.

### Verification

- CI on `main` at `93bdb7750930ea909d2a2a0d76fadb3d20363588`, the code this release tags
  (the release commit changes only this file, `__version__`, and the version in the
  examples' and templates' rendered callers and config header):
  [CI 47866194790](https://github.com/apoorvdarshan/store-release/actions/runs/47866194790)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `package`, `workflows`, and the
  advisory `canary (fud-ai)`, which ran the store checks on fud-ai's `main` and passes
  again),
  [CodeQL 47866194687](https://github.com/apoorvdarshan/store-release/actions/runs/47866194687)
  (`Analyze (python)`, `Analyze (actions)`) and
  [Fuzz 47866194813](https://github.com/apoorvdarshan/store-release/actions/runs/47866194813).
  `release.yml` checks the required ones again on the release commit.
- The subtitle upload (#44) has 16 new tests against a mocked App Store Connect client:
  how the editable app info is chosen, differ-only writes, `WAITING_FOR_REVIEW` re-runs, the
  30-character cap and the store plan. Breaking each of these checks on purpose failed a
  test. No test calls App Store Connect.
- Re-run probe: not run again. `probe-rerun.yml` and `probe-inner.yml` are unchanged since
  the v0.1.0 results ([docs/rerun.md](docs/rerun.md#results)); the reusable workflows changed
  only in action pins, and the callers call the same jobs the same way.
- No app validation dispatches yet: each app moves to v0.6.1 in its own Dependabot pull
  request, validated there
  ([how apps receive a release](docs/release-process.md#how-apps-receive-a-release)). A
  defect they find ships as v0.6.2 (tags never move).

## [0.6.0] - 2026-11-26

Impact: release-path

### Added

- Standard iOS releases can opt into `ios.creative.review_mode = "with-version"` to send
  the app version and artwork that needs review in one submission. The default remains
  separate review. Artwork-only and version-only runs remain independent.

### Fixed

- Standard iOS upload-only and artwork-only runs can leave `IOS_PUBLIC_RELEASE` enabled.
  It only changes the App Store version's release type when the version is submitted.
- Updated the runtime lock to pyasn1 0.6.5.

### App actions required

None for existing behavior. For combined review, set `review_mode = "with-version"` under
`[ios.creative]` and enable the artwork and app-review switches for the release.

### Verification

- [CI and Fud AI canary](https://github.com/apoorvdarshan/store-release/actions/runs/45717756750),
  [CodeQL](https://github.com/apoorvdarshan/store-release/actions/runs/45717756653),
  and [fuzz checks](https://github.com/apoorvdarshan/store-release/actions/runs/45717756670)
  passed on the reviewed implementation in PR #40.
- The local full suite passed 586 tests. App Review and publication were not exercised
  by these tests.

## [0.5.1] - 2026-11-02

Impact: checks-only

### Fixed

- Store checks no longer fail for an app without `[ios.listing]`, `[ios.whats_new]`,
  `[android.listing]` and `[android.whats_new]`: the inspection-only upload of the prepared
  listing and What's New text (`checks.yml`) failed when there was nothing to upload. The
  prepare steps before it still fail when a configured table's text is missing or invalid.

### App actions required

None: no config, caller, switch or secret changes. Dependabot's store-release bump moves
the callers' pins and version comments; as a `checks-only` release it can merge once its
Store checks pass ([how apps receive a release](docs/release-process.md#how-apps-receive-a-release)).

### Verification

- CI on `main` at `0102823aeab09320677b692af85ea1f743182c6d`, the code this release tags
  (the release commit changes only this file, `__version__`, and the version in the
  examples' and templates' rendered callers and config header):
  [CI 41410241234](https://github.com/apoorvdarshan/store-release/actions/runs/41410241234)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `package`, `workflows`, and the
  advisory `canary (fud-ai)`) and
  [CodeQL 41410241178](https://github.com/apoorvdarshan/store-release/actions/runs/41410241178)
  (`Analyze (python)`, `Analyze (actions)`). `release.yml` checks the required ones again on
  the release commit.
- `test_store_checks_pass_without_listing_or_whats_new` pins the upload setting. Coincide,
  whose config has no listing or What's New, runs its Store checks on v0.5.1 in
  [apoorvdarshan/coincide#214](https://github.com/apoorvdarshan/coincide/pull/214); on
  v0.5.0 they failed only at this upload.
- Re-run probe: not run again; `probe-rerun.yml` and `probe-inner.yml` are unchanged.

## [0.5.0] - 2026-11-02

Impact: release-path

Opt-in config for a repository that also ships another app (Coincide: a Mac app with its
own `APP_STORE_CONNECT_*` secrets and its own Latest release). Apps that use neither key
render byte-identical callers and get the same GitHub Releases as before. The
Impact is `release-path` because the iOS GitHub Release step's Latest choice moved into
one function, `github.ios_latest`, which the tag-only `ios-github-release.yml` job runs.

### Added

- `[ios.secrets]` and `[android.secrets]` (optional):
  `<workflow secret> = "<repository secret>"` for each secret a reusable workflow declares
  that the app keeps under another name, for a repository whose `APP_STORE_CONNECT_*`
  secrets already serve another app (a Mac app's notarization key, say). `callers render`
  passes each listed secret from the repository secret it names
  (`APP_STORE_CONNECT_API_KEY_ID: ${{ secrets.IOS_ASC_API_KEY_ID }}`), and
  `caller check --pr` (Store checks) holds the callers to it. The config check refuses an
  unknown workflow secret, a value that is not a repository secret name, two workflow
  secrets reading one repository secret, and the key alias or key password with
  `gradle-properties` signing ([config.md](docs/config.md#iossecrets-optional),
  [secrets.md](docs/secrets.md#other-repository-secret-names)). The reusable workflows do
  not change. Without the tables the callers are byte-identical to v0.4.0's (a test pins
  the SHA-256 of Fud AI's).
- `ios.github_release.latest = "never"`: every iOS GitHub Release is created and updated
  with `--latest=false`, so it never takes Latest from another app's release (a Mac app's
  update feed, download link or Homebrew livecheck reading `releases/latest`). The default
  stays `highest`.

### Fixed

- The store plan's GitHub Release line names the Latest flag the release step uses: with
  `ios.github_release.latest = "always"` (the ported flows) it said `--latest=false` for a
  tag below the highest one, although the release is created with `--latest`.

### Changed

- [Release process](docs/release-process.md#v040-was-uploaded-by-hand): v0.4.0 reached
  PyPI by hand. No trusted publisher was registered (a new project needs a pending
  publisher, and pypi.org asks for the account password before adding one), so the
  Release run's `pypi` job failed at the token exchange, and the release's own sdist and
  wheel were uploaded with the maintainer's PyPI API token. PyPI's 0.4.0 files are the
  release's assets but have no PEP 740 attestations, and that run's `pypi` job is not
  re-run. Once the trusted publisher is added to the project, releases publish through
  `release.yml`, with their attestations.

### App actions required

None for apps that use neither key: their callers render the same bytes, and Dependabot's
store-release bump moves only the pins and version comments. As a `release-path` release,
validate the bump ([how apps receive a release](docs/release-process.md#how-apps-receive-a-release)).
An app that adopts `[ios.secrets]`, `[android.secrets]` or `ios.github_release.latest` re-renders
its callers (`callers render`) in the same change.

### Verification

- CI on `main` at `c76e9602415be085a2d6822983159202f5d64a2d`, the code this release tags
  (the release commit changes only this file, `__version__`, and the version in the
  examples' and templates' rendered callers and config header):
  [CI 41400560291](https://github.com/apoorvdarshan/store-release/actions/runs/41400560291)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `package`, `workflows`, and the
  advisory `canary (fud-ai)`, which ran the store checks on fud-ai's `main`) and
  [CodeQL 41400560258](https://github.com/apoorvdarshan/store-release/actions/runs/41400560258)
  (`Analyze (python)`, `Analyze (actions)`). `release.yml` checks the required ones again on
  the release commit.
- `test_fud_ai_renders_exactly_what_v0_4_0_rendered` pins the SHA-256 of the three callers
  v0.4.0 rendered for Fud AI's config; this release renders the same bytes.
- Re-run probe: not run again. `probe-rerun.yml` and `probe-inner.yml` are unchanged since
  the v0.1.0 results ([docs/rerun.md](docs/rerun.md#results)), and the callers call the
  same jobs the same way.
- No app validation dispatches yet: Coincide adopts v0.5.0 in its own pull request, and its
  first validation dispatch runs once that is on its `main` (a workflow must be on the
  default branch to be dispatched). A defect it finds ships as v0.5.1 (tags never move).

## [0.4.0] - 2026-10-21

Impact: release-path

Published on PyPI: the `store-release` command (`pipx install store-release`), published
by the Release workflow with Trusted Publishing. Apps' callers and configs do not change,
and the workflows never install the package. The release path changes by one action bump
in `ios-github-release.yml` (below), hence the Impact.

### Added

- The `store-release` package (Python 3.11 or later), published to PyPI by `release.yml`
  from this release on: `pipx install store-release` (or `pipx run store-release init`)
  gives the `store-release` command, the same CLI as `run.py`, also run as
  `python3 -m store_release`. Without `--app-root` it works on the app in the current
  directory (`run.py` still requires the flag). `init`, `callers render` and the config,
  caller and pins checks need only the standard library; the extras `ios` (PyJWT),
  `android` (the Google API client), `images` (Pillow), `checks` (PyYAML) and `all` add the
  rest, each allowing one major version that holds the version `requirements.in` or
  `requirements-checks.in` locks (Dependabot's lock bumps within it leave `pyproject.toml`
  alone). A command that needs a missing extra says which one to install. The PyPI
  description is the README with its links pointed at the release tag (`hatch_build.py`).
- `release.yml` builds the sdist and the wheel in a `dists` job without write access or an
  OIDC token (`scripts/dists.py`, with hatchling, build and twine hash-locked in
  `requirements-dist.txt`), signs and attests them with the source archive and attaches them
  to the GitHub Release, which now carries eleven files. A `pypi` job then publishes those
  same files from the release to PyPI, in the `pypi` environment, with Trusted Publishing
  (OIDC: no API token or secret) and PEP 740 attestations, after checking their SHA-256 and
  build provenance, and checks what PyPI serves. A failed publish leaves the GitHub Release
  valid; re-running the job skips the files PyPI already has with the same SHA-256 and fails
  on a different one ([release process](docs/release-process.md#pypi)).
- CI's `package` job, a new required check (`scripts/release_check.py`): it builds the sdist
  and the wheel, runs `twine check --strict`, checks their files and metadata, and runs the
  wheel alone in a new environment on Python 3.11 to 3.15 (`--help`, `--version`,
  `python -m store_release`, every module importing, `smoke` naming the extra it lacks, and
  `init` writing exactly the templates).

### Changed

- The CLI's usage names how it was started (`run.py`, `store-release` or
  `python3 -m store_release`) and lists the global options; an unknown command is a usage
  error before anything reads the app; `init`'s next steps spell the command the same way;
  `selftest` outside a store-release checkout says the tests are not in the package; and a
  missing PyJWT, Google API client, Pillow or PyYAML is an `error:` line that names the
  extra (or, through `run.py`, the locks) instead of a traceback.
- The `release` job accepts a release that `gh release create` reported as failed only when
  it is published, immutable, tagged on the run's commit and carries exactly the run's files
  (`scripts/dists.py release-check`, which also replaces the tag check after a successful
  call, and reads and checks the release again for up to a minute before failing), so the
  PyPI step still runs for a release GitHub published anyway.
- The lint targets Python 3.11, the package's floor (`ruff.toml`).
- `actions/download-artifact` 8.0.2 (from 8.0.1; it retries a download that GitHub
  rate-limits with HTTP 429) in `ios-github-release.yml`, where it fetches the signed source
  archive on tag runs with `ios.github_release.source_archive` (Dependabot, #15).

### App actions required

None: no config, caller, switch or secret changes. Dependabot's store-release bump moves
the callers' pins and version comments; validate it as any `release-path` release
([how apps receive a release](docs/release-process.md#how-apps-receive-a-release)).

### Verification

- CI on `main` at `8c634eb8d45bb70516f8a6b6fdc164597d94d80d`, the code this release tags
  (the release commit changes only this file, `__version__`, and the version in the
  examples' and templates' rendered callers and config header):
  [CI 39526509358](https://github.com/apoorvdarshan/store-release/actions/runs/39526509358)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `package`, `workflows`, and the
  advisory `canary (fud-ai)`, which ran the store checks on fud-ai's `main`) and
  [CodeQL 39526509343](https://github.com/apoorvdarshan/store-release/actions/runs/39526509343)
  (`Analyze (python)`, `Analyze (actions)`). `release.yml` checks the required ones again on
  the release commit.
- The `package` job built the sdist and the wheel, passed `twine check --strict` and the
  contents check, and ran the wheel alone on Python 3.11 to 3.15. The Release run's `pypi`
  job publishes the release's own sdist and wheel and checks that PyPI serves them with
  attestations from `release.yml` in the `pypi` environment.
- Re-run probe: not run again. `probe-rerun.yml` and `probe-inner.yml` are unchanged since
  the v0.1.0 results ([docs/rerun.md](docs/rerun.md#results)), and the callers call the
  same jobs the same way.
- No app validation dispatches yet: each app moves to v0.4.0 in its own pull request
  (Dependabot), validated there. A defect they find ships as v0.4.1 (tags never move).

## [0.3.0] - 2026-10-21

Impact: release-path

store-release for any developer's apps: `run.py init` and templates set up a new app,
private repositories and generated Info.plists work, Store checks pass for apps without
listings or screenshots, the docs are written for anyone (and tested against the code),
and no app's values are left in the shared code. The six apps that use it keep their
behaviour, configs and callers.

### Added

- `run.py init`: scaffolds `store/store-release.toml`, the three caller workflows pinned to a
  release (the `vX.Y.Z` tag's commit, looked up on GitHub, or `--sha`) and
  `.github/dependabot.yml` for a new app, from flags or, in a terminal, answers. The config is
  validated before anything is written, a bad answer names its flag, and nothing is
  overwritten without `--force`.
- `examples/templates/` (`ios-only`, `android-only`, `ios-and-android`): what `init` writes
  for placeholder values; a test and `scripts/render_examples.py --check` keep them equal.
- `ios.build.runner` (optional): the build job's runner label, passed to `ios-build.yml`
  only when set, so every existing caller renders as before.
- Docs for any developer: a README with the features, a quickstart (config, callers,
  secrets, switches, validation, tags, Dependabot), release verification and the apps
  that use store-release; a complete config reference (every key with its type, default,
  example and meaning); how to get each secret; the switches with their defaults; a
  troubleshooting and FAQ page; the release assets, their verification and the
  stuck-draft recovery in [release-process.md](docs/release-process.md); and CONTRIBUTING
  for outside contributors. The history of the code, including the Fud AI parity notes,
  the six apps' shared CI signing identity and the per-app plan, moved to
  [provenance.md](docs/provenance.md).
- `tests/workflows/test_docs.py` keeps the docs from drifting: it fails when the parser
  reads a config key `config.md` does not list (or `config.md` lists one it does not read),
  when a config row lacks a type, default or TOML example, when a switch's documented
  default is wrong, when `secrets.md` and a reusable workflow's `secrets:` disagree, when
  the troubleshooting page quotes a message the code no longer prints, and when a
  user-facing page promises Fud AI parity.

### Changed

- The default flow is called `standard`; `fud-ai`, its old name, is still accepted in
  `ios.flow` and `android.flow` and means the same flow. Messages and
  `STORE_RELEASE_IOS_FLOW` / `STORE_RELEASE_ANDROID_FLOW` say `standard`.
- Private app repositories work: job-setup fetches a job's files with the job's read-only
  token, given only to that git command as environment config (never `.git/config` or
  argv). Public repositories fetch the same files as before.
- `ios.info_plist` is optional for the standard flow too, for an app whose Info.plist Xcode
  generates entirely; `config check --files` then checks the project sets no
  `INFOPLIST_FILE`.
- Store checks (standard flow) prepare and dry-run only the listing, What's New,
  screenshot, creative and review steps whose config table exists, so an app without them
  passes. `listing prepare`, `whats-new prepare` and `screenshots stage` with
  `--platform all` skip a platform without its table; an explicit platform is unchanged.
  An app with every table (Fud AI) runs exactly the same steps.
- `android.whats_new.version_file` is refused (only the quit-all flow, on iOS, reads a
  What's New version file); the verceltics flow accepted it and ignored it.
- No app's identity appears outside `store_release/flows/`: a test now checks the six
  apps' names, bundle ids, App Store Connect ids, team, packages, upload certificates and
  product prefixes, and any account or e-mail address, in the package, the reusable
  workflows and job-setup. `canary --expect` is required (store-release's CI passes it).

### Fixed

- The ported flows' iOS store plan reported CLEAN when the App Store version did not exist
  yet and `IOS_CREATE_VERSION` would create it, without running any later check: a tag
  whose What's New was still the live version's would create the version and then fail.
  The plan now runs every check that needs no version, as a tag run makes them: the
  catalog check and the local files (including Quit All's What's New version file), What's
  New against the live version (Scowld, PCM Notes), pending in-app products (Scowld), the
  catalog review items (ABYSM) and the review drafts. It lists, in a line and a notice,
  what only the created version can show. For an existing version it also runs the catalog
  and local-file checks before the preflight, and PCM Notes' store-step What's New check.
- The iOS caller's `marketing_version` hint says `e.g. 1.2` instead of an app's version.
  `caller check --pr` ignores the Run workflow inputs' descriptions, like comments, so
  callers rendered by v0.2.0 keep passing.

### Security

- certifi 2026.10.19 (shipped in v0.2.0, whose entry did not name the advisory):
  [GHSA-6q48-6c7w-9gw2](https://github.com/advisories/GHSA-6q48-6c7w-9gw2), critical:
  certifi before 2026.10.19 bundled emSign root certificates whose intermediate CA keys
  were compromised. `requirements.txt` pins the fixed release; anything still on v0.1.0
  should update.

### App actions required

None. Existing configs and callers keep working unchanged: the rendered callers differ
only in a comment (Android) and an input description (iOS), which `caller check --pr`
ignores. Re-render them to pick up the new wording. An app still configured with
`flow = "fud-ai"` keeps working; `"standard"` is the new name.

### Verification

- CI on `main` at `e2fbb27766ea6cfe9a26844b4936e43dd84ae3a5`, the code this release tags
  (the release commit changes only this file, `__version__`, and the version in the
  examples' and templates' rendered callers and config header):
  [CI 39514758881](https://github.com/apoorvdarshan/store-release/actions/runs/39514758881)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `workflows`, and the advisory
  `canary (fud-ai)`, which ran the store checks on fud-ai's `main`) and
  [CodeQL 39514758924](https://github.com/apoorvdarshan/store-release/actions/runs/39514758924)
  (`Analyze (python)`, `Analyze (actions)`). `release.yml` checks the required ones again on
  the release commit.
- job-setup's lazy blob fetch with a job token ran on GitHub in the `workflows` job (a
  blobless, credential-free checkout fetched its patterns; no credential reached
  `.git/config`).
- Apps scaffolded by `init` (iOS, Android, both, and a generated Info.plist) pass the
  whole Store checks sequence, `caller check --pr` and `pins check`
  (`tests/apps/test_checks_sequence.py`), and the templates are `init`'s output.
- Re-run probe: not run again. `probe-rerun.yml` and `probe-inner.yml` are unchanged since
  the v0.1.0 results ([docs/rerun.md](docs/rerun.md#results)), and the callers call the
  same jobs the same way.
- No app validation dispatches yet: each app moves to v0.3.0 in its own pull request
  (Dependabot), validated there. A defect they find ships as v0.3.1 (tags never move).

## [0.2.0] - 2026-10-21

Impact: release-path

The other five apps' pipelines: Scowld, Verceltics (iOS and Android), ABYSM, PCM
Notes and Quit All, each kept as it is ([flows](docs/flows.md)). Fud AI's behaviour,
config and rendered callers do not change.

### Added

- Ported flows (`store_release/flows/`), selected by `ios.flow` and `android.flow`
  (default `fud-ai`): each app's store scripts at the commit in
  [provenance](docs/provenance.md), with only the port's edits, proven by
  `tests/unit/test_flows.py`; the apps' own 900 store tests run unchanged against
  them (`tests/parity/test_parity_flows.py`), with the 101 left out listed with
  reasons in `tests/flows/*.inventory`.
- Config keys (all optional, defaults keep Fud AI's behaviour): `ios.gate_policy`,
  `ios.prepare.checks`/`checkout`, `ios.build.post_archive`/`extensions`/`app_groups`/
  `verify_ipa`, `ios.listing.dir`, `ios.whats_new.version_file`,
  `ios.screenshot_manifest`, `ios.catalog.storekit`/`products_source`,
  `ios.github_release.on_existing`/`latest`/`source_archive` and the title
  placeholders `{tag}`, `{build_suffix}`; `android.build.signing =
  "gradle-properties"` with its property names, `key_alias`, `sdk_packages`;
  release-notes What's New and file listings for Android; gate jobs' `with:` inputs;
  `unique_headings`.
- `ios-source-archive.yml` (the eleventh reusable workflow), the
  `keystore_only` input of `android-publish.yml`, `ios verify-bundles`, the
  `pre_archive`/`post_archive`/`prepare` hook stages, file names in the redactor.
- `examples/{scowld,verceltics,abysm,pcm-notes,quit-all}/` with rendered callers and
  [MIGRATING.md](examples/MIGRATING.md); CI lints every example's callers and the
  workflows in its `app-files/`.
- `examples/abysm/app-files/`: ABYSM's tests of `scripts/test-ios.sh`, moved unchanged
  from its store tests to `scripts/ci/test_test_ios.py`, and `test-ios-script.yml`,
  which runs them on pull requests that touch the script.
- `ios pr-checks` for ABYSM checks the committed project's export compliance first, as
  its pull request tests did; its config names `ios.info_plist`, so prepare and the store
  checks check that Info.plist out.
- Atheris fuzz targets (`fuzz/`) for the config loader, the PNG checks, the redactor,
  release notes and the switches, run by `fuzz.yml`.
- store-release's own releases ship the commit's source archive with its SHA-256, a
  Sigstore keyless signature bundle and a SLSA build provenance attestation
  (`release.yml`; verify commands in its header).

### Fixed

- certifi 2026.10.19 in `requirements.txt` (Dependabot alert #1: it shipped emSign root
  certificates whose intermediate keys were compromised).

### App actions required

None for Fud AI, which stays on v0.1.0 until it bumps its pin. Each of the other apps
moves in its own pull request ([examples/MIGRATING.md](examples/MIGRATING.md)); until
then it keeps its own pipeline. No switch, secret or variable changes.

### Verification

- CI on `main` at `3df2938902969b1ef2b2dc5d865c490fdbc98c02`, the code this release
  tags (the release commit changes only this file, `__version__`, the version in the
  README, `docs/plan.md` and the examples' rendered comments, and two tests that now
  read `__version__`):
  [CI 39505133218](https://github.com/apoorvdarshan/store-release/actions/runs/39505133218)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `workflows`, and the
  advisory `canary (fud-ai)`) and
  [CodeQL 39505133135](https://github.com/apoorvdarshan/store-release/actions/runs/39505133135)
  (`Analyze (python)`, `Analyze (actions)`). `release.yml` checks the required ones
  again on the release commit.
- The five apps' prepare gates and store checks ran on each app's real tree at its flow
  commit, cut down to each job's sparse checkout (PR #16, which fixed ABYSM's).
- Re-run probe: not run again. `probe-rerun.yml` and `probe-inner.yml` are unchanged
  since the v0.1.0 results ([docs/rerun.md](docs/rerun.md#results)), and the new jobs
  are called the same way.
- No app validation dispatches yet: they are step 4 of each app's migration pull request
  ([examples/MIGRATING.md](examples/MIGRATING.md)). A defect they find ships as v0.2.1
  (tags never move).

## [0.1.0] - 2026-10-20

Impact: release-path

The first release: Fud AI's release pipeline, moved into a shared repository with its
behaviour kept ([provenance](docs/provenance.md)).

### Added

- The `store_release` package: Fud AI's store tooling (fud-ai
  `a99591908d5f737405ca7251436d4669e32c90c6`) with its constants moved into
  `store/store-release.toml` (schema 1), plus config validation, per-job sparse
  checkout paths, job-boundary checks, caller rendering and checks, yanked versions,
  the hand-written App Store Connect client and a read-only store plan.
- Ten reusable workflows (`ios-prepare`, `ios-build`, `ios-wait-for-build`,
  `ios-app-store-connect`, `ios-github-release`, `ios-store-plan`, `android-gates`,
  `android-publish`, `android-store-plan`, `checks`) and the `job-setup` action.
- The 215 ported fud-ai store tests, new unit tests, fixture-app tests, a
  differential parity suite against the vendored fud-ai scripts, workflow tests,
  and docs tests.
- Fud AI's config and rendered callers in `examples/fud-ai/`.
- Pins on an app's own files, `ios.export_compliance` and `ios.creative.sizes`,
  checked by `config check --files` (Store checks) and `config check --pinned`
  (every iOS prepare): fud-ai's unit tests pinned these facts in its real files, and
  Fud AI's config pins them (export compliance `NO`; the two Asset Library images).
- `revenuecat-gate --check-switch` in Android gates: an invalid
  `STORE_SYNC_REVENUECAT` fails a tag run before anything is built.
- Store checks run each platform's steps only when the config has that platform
  (`STORE_RELEASE_HAS_IOS`, `STORE_RELEASE_HAS_ANDROID`), so single-platform apps pass.
- Pin checks against the release tag: `pins check` and `caller check --pr` (Store
  checks) fail unless store-release's `vX.Y.Z` tag points at the pinned commit,
  `caller check --runtime` (prepare, gates) warns, and `callers render` refuses an
  untagged commit unless `--allow-untagged` (store-release's own CI).
- CI (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `workflows`, and the
  advisory `canary (fud-ai)` against fud-ai's real store files), CodeQL
  (`Analyze (python)`, `Analyze (actions)`), dependency review, Dependabot (grouped,
  with a seven-day cooldown), the dispatch-only Release workflow
  (`scripts/release_check.py`: only GitHub Actions check runs from `ci.yml` and
  `codeql.yml` count; one `gh release create` makes the tag and the release) and the
  re-run probe. Every job, and every rendered caller job, declares its permissions.
- Docs: config, switches, secrets, workflows, re-runs, store plan, verification,
  release process, yanked versions, provenance and roadmap.

### App actions required

Fud AI's migration (one PR in fud-ai, validated by dispatches before merge):

- add `store/store-release.toml` (`examples/fud-ai/store-release.toml`);
- replace `ios-release.yml` and `android-release.yml` with the rendered callers at
  the release SHA, add `store-checks.yml`, delete `store-automation.yml`;
- move `scripts/store/validate_catalog.py` unchanged to `scripts/ci/check_catalog.py`;
  delete the rest of `scripts/store/`, `scripts/release_notes.py`,
  `requirements-store.in/.txt`, `store/gates.env.example` and the unused
  `store/metadata` placeholders;
- in `.github/dependabot.yml`, delete the root pip entry and add a `store-release`
  group before the catch-all github-actions group (a `cooldown` of 7 days on it is
  suggested: these pins run with the app's signing credentials);
- trim `store/README.md` to Fud AI facts, linking to these docs.

No switch, secret or variable changes.

### Verification

- CI on `main` at `6eaa676351feeb37ed42f0d648983feaaa051778`, the code this release
  tags (the release commit changes only this file and `docs/rerun.md`):
  [CI 39473468499](https://github.com/apoorvdarshan/store-release/actions/runs/39473468499)
  (`test (stdlib)`, `test (strict)`, `test (macos)`, `lint`, `workflows`, and the
  advisory `canary (fud-ai)`, which ran the store checks on fud-ai's `main` and found
  its pinned files intact) and
  [CodeQL 39473468458](https://github.com/apoorvdarshan/store-release/actions/runs/39473468458)
  (`Analyze (python)`, `Analyze (actions)`). `release.yml` checks the required ones
  again on the release commit.
- Re-run probe: passed with `--failed`
  ([39459054072](https://github.com/apoorvdarshan/store-release/actions/runs/39459054072),
  and again on `6eaa676`:
  [39473507701](https://github.com/apoorvdarshan/store-release/actions/runs/39473507701))
  and `--job`
  ([39459383671](https://github.com/apoorvdarshan/store-release/actions/runs/39459383671));
  see [docs/rerun.md](docs/rerun.md#results).
- Fud AI's validation dispatches and their store plans are the gate of Fud AI's
  migration PR, the next phase; they have not run yet. A defect they find ships as
  v0.1.1 (tags never move).

[Unreleased]: https://github.com/apoorvdarshan/store-release/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.7.0
[0.6.1]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.6.1
[0.6.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.6.0
[0.5.1]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.5.1
[0.5.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.5.0
[0.4.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.4.0
[0.3.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.3.0
[0.2.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.2.0
[0.1.0]: https://github.com/apoorvdarshan/store-release/releases/tag/v0.1.0
