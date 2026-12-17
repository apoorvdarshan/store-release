# Publish a Python package with Trusted Publishing

[PyPA requires the upload job in the top-level workflow](https://github.com/pypa/gh-action-pypi-publish#trusted-publishing).
Call [publish-pypi.yml](../.github/workflows/publish-pypi.yml) to validate the build, then
run the pinned PyPA action in your own workflow. Only that job needs `id-token: write`.
There is no PyPI password or token secret.

1. In GitHub, restrict creation, updates and deletion of `v*` tags to trusted releasers.
   Create a `pypi` environment restricted to release tags and require review. A tag ruleset
   alone cannot establish that the tagged code was reviewed.
2. In the project's [PyPI publishing settings](https://docs.pypi.org/trusted-publishers/adding-a-publisher/),
   add the GitHub owner, repository, **caller** workflow filename (e.g. `release.yml`)
   and environment `pypi`. Use a pending publisher for a new project.
3. Build and test on a separate runner without OIDC. Have the `build` job expose `version`
   (bare `X.Y.Z`, no leading zeroes) and upload one artifact named `python-dists` in this run.
   Use `actions/upload-artifact` with the contents of the distribution directory at the
   artifact root. Include exactly one modern `.tar.gz` sdist and one wheel, for example
   `example_lib-1.2.3.tar.gz` and `example_lib-1.2.3-py3-none-any.whl`. Keep checksums
   and signatures in a separate artifact. Use a reproducible build or retain these bytes for retries.

## Caller

Add these jobs under `jobs:` in the top-level release workflow. Replace `STORE_RELEASE_SHA`
with a reviewed 40-character store-release commit containing this workflow and `example-lib`
with the normalized project name (lowercase, each run of `.`, `-` or `_` becomes one `-`).
Use a public repository with GitHub-hosted runners. Trigger on `workflow_dispatch` from
the default branch for validation and on pushes creating protected `vX.Y.Z` tags for releases.
Serialize releases in the caller and make `build` depend on your release tests.

```yaml
  check-pypi:
    needs: build
    permissions:
      contents: read
    uses: apoorvdarshan/store-release/.github/workflows/publish-pypi.yml@STORE_RELEASE_SHA
    with:
      version: ${{ needs.build.outputs.version }}
      artifact: python-dists
      package: example-lib
      dry-run: ${{ github.event_name != 'push' }}

  publish-pypi:
    needs: [build, check-pypi]
    if: >-
      needs.check-pypi.outputs.publish == 'true' && github.event_name == 'push' &&
      github.event.created && github.ref_protected &&
      github.ref == format('refs/tags/v{0}', needs.build.outputs.version)
    runs-on: ubuntu-latest
    timeout-minutes: 20
    environment: pypi
    permissions:
      contents: read
      id-token: write
    env:
      PACKAGE: example-lib
      VERSION: ${{ needs.build.outputs.version }}
      MANIFEST: ${{ needs.check-pypi.outputs.manifest }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: apoorvdarshan/store-release
          ref: ${{ needs.check-pypi.outputs.tool_sha }}
          path: .store-release
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.13"
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: python-dists
          path: ${{ runner.temp }}/dists
          digest-mismatch: error
      - id: plan
        run: >-
          python3 -I -u .store-release/scripts/publish_pypi.py plan "$RUNNER_TEMP/dists"
          --package "$PACKAGE" --version "$VERSION" --manifest "$MANIFEST" --upload-dir pypi-upload
      - uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3
        if: steps.plan.outputs.upload == 'true'
        with:
          packages-dir: pypi-upload/
          attestations: true
          print-hash: true
      - name: Verify both files and their publisher on PyPI
        run: >-
          python3 -I -u .store-release/scripts/publish_pypi.py verify "$RUNNER_TEMP/dists"
          --package "$PACKAGE" --version "$VERSION" --manifest "$MANIFEST"
```

## Behavior and retries

- `dry-run` defaults to `true`. Validation reads PyPI and reports each file's status and
  SHA-256. A manual run is always validation-only; explicitly disabling dry run on a
  manual run fails. Pull requests, branches other than a manual default-branch run, tag
  edits and mismatched tags fail before artifact download. Artifact names start with a
  letter or digit and otherwise allow ASCII letters, digits, dots, underscores and hyphens.
- `publish` is `true` only after successful validation with `dry-run: false`. `tool_sha`
  selects the same helper commit. `manifest` binds both filenames and SHA-256 hashes.
  The [helper](../scripts/publish_pypi.py) reads `PKG-INFO` and `METADATA` without
  installing, importing or unpacking the package to disk. It does not assess package code.
- **Re-run failed jobs** with the original artifact after a partial upload. `plan`
  checks the manifest again and compares the latest PyPI response before copying only
  missing files into a fresh workspace directory. A partial release must already show
  the expected publisher for the existing file. An unexpected file, yanked file or
  changed digest stops publication. Investigate any conflict; PyPI filenames cannot be reused.
- Even if there is nothing to upload, `verify` checks both hashes and PyPI's PEP 740
  publisher records for this repository, workflow and environment for up to ten minutes.
  This checks what PyPI reports, without independently verifying the signatures. A timeout
  leaves publication unconfirmed; check the PyPI release and rerun with the original files.
