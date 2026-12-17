# Publish a public npm package

`publish-npm.yml` takes one `npm pack` tarball from an earlier job in the same
GitHub Actions run. The publishing job checks out only its own pinned tooling.
It never builds the caller, installs its dependencies or runs lifecycle scripts.

For GitHub and npm together, use the [combined caller](../examples/packages/npm-release.yml).
It validates the tarball against npm, attaches those exact bytes to GitHub, then
publishes them to npm. Configure the caller filename in npm before publishing.
If the last step fails, retry just that job with the original artifact.

## Caller

Save this as `.github/workflows/npm-release.yml` in the package repository.
Replace `FULL_SHA` with the full 40-character commit of a reviewed
store-release release and `@example/widget` with the expected package name.
This example assumes a lockfile, a test script and a publish-ready package at
the repository root. Add any required build steps to `pack` before `npm pack`.

```yaml
name: npm release
on:
  workflow_dispatch:
    inputs:
      version:
        description: Bare version X.Y.Z
        required: true
        type: string
      dry-run:
        description: Check without publishing
        type: boolean
        default: true

permissions:
  contents: read

jobs:
  pack:
    if: github.ref == format('refs/heads/{0}', github.event.repository.default_branch)
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce # v7.2.0
        with:
          node-version: "24.24.0"
          package-manager-cache: false
      - run: npm ci
      - run: npm test
      - run: |
          mkdir "$RUNNER_TEMP/npm-dist"
          npm pack --ignore-scripts --pack-destination "$RUNNER_TEMP/npm-dist"
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: npm-dist
          path: ${{ runner.temp }}/npm-dist/*.tgz
          if-no-files-found: error

  publish:
    needs: pack
    permissions:
      contents: read
      actions: read
      id-token: write
    uses: apoorvdarshan/store-release/.github/workflows/publish-npm.yml@FULL_SHA
    with:
      artifact: npm-dist
      package: "@example/widget"
      version: ${{ inputs.version }}
      dry-run: ${{ inputs.dry-run }}
```

Run manually on the default branch. Leave **dry-run** checked to validate.
Only uncheck it for an authorized release. GitHub requires write access to
dispatch a workflow. Protect the default branch and review changes to the
caller and its build inputs. Keep the expected package name in the workflow,
independent of the uploaded package.

For a release workflow that already has a `pack` job and triggers on creation
of protected `vX.Y.Z` tags or `release: published`, use this job instead.
Have `pack` expose the bare version as a job output (for example, write
`echo "version=${GITHUB_REF_NAME#v}" >> "$GITHUB_OUTPUT"` in a step with
`id: version` and set `outputs.version` to `${{ steps.version.outputs.version }}`).
Choose one trigger and restrict creation of release tags to release managers.

```yaml
  publish:
    needs: pack
    permissions:
      contents: read
      actions: read
      id-token: write
    uses: apoorvdarshan/store-release/.github/workflows/publish-npm.yml@FULL_SHA
    with:
      artifact: npm-dist
      package: "@example/widget"
      version: ${{ needs.pack.outputs.version }}
      dry-run: false
```

## Authentication and retries

Configure [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/)
for the **caller** repository and workflow filename (`npm-release.yml` above).
Leave the environment blank. Both workflows grant `id-token: write` to the
publishing job only. For token authentication, add this block alongside `with`
in the caller's `publish` job, using a granular token with publish access:

```yaml
    secrets:
      NPM_TOKEN: ${{ secrets.NPM_TOKEN }}
```

- `version` is bare `X.Y.Z`; `package` is a lowercase npm name with an optional
  scope. `artifact` starts with a letter or digit and uses letters, digits,
  dots, underscores or hyphens. Upload one regular `.tgz` at its root.
- `package/package.json` must match both inputs and must not be private.
  Optional `publishConfig` settings are limited to public access, the registry
  `https://registry.npmjs.org/`, `latest` and `provenance: true`. Use trusted publishing for provenance.
- `dry-run` defaults to `true`. It checks npm and runs `npm publish --dry-run`
  for an absent version without passing publish credentials. This cannot
  confirm that npm will authorize a real publish.
- Only a registry 404 permits an upload. An existing identical name, version
  and SHA-512 `dist.integrity` is skipped. Missing or conflicting metadata
  fails the job. After one publish attempt the job checks npm again, allowing
  30 seconds for visibility even if the upload response was lost. If a check
  fails, re-run with the original artifact. A different tarball needs a new version.
