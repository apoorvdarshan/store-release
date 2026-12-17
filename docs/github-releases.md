# GitHub Releases for packages and downloads

Use `publish-github.yml` to publish files built and tested in the same Actions run.
It accepts stable versions like `1.2.3` and creates `v1.2.3` at the caller's commit
with GitHub-generated notes. It also accepts a push creating the matching protected tag. It never
moves a tag or replaces files. Protect your default branch and release tags.

## Try it

Save this as `.github/workflows/download.yml`. Replace `FULL_SHA` with the full
commit of the store-release version you reviewed. For v0.7.0, look it up with:

```sh
gh api repos/apoorvdarshan/store-release/commits/v0.7.0 --jq .sha
```

This example makes a source archive. Replace the example test and build commands
with your own checks and signed build. The caller is responsible for checking the
version inside its binaries. Only put distributable files in the artifact.

```yaml
name: Download
on:
  workflow_dispatch:
    inputs:
      version:
        description: Stable version X.Y.Z
        type: string
        required: true
      publish:
        description: Publish after the build passes
        type: boolean
        default: false
permissions:
  contents: read
concurrency:
  group: download-release
  cancel-in-progress: false
jobs:
  build:
    if: github.ref == format('refs/heads/{0}', github.event.repository.default_branch)
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - run: git fsck --no-dangling
      - run: git archive --format=zip --output=source.zip HEAD
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: downloads
          path: source.zip
          if-no-files-found: error
  release:
    needs: build
    uses: apoorvdarshan/store-release/.github/workflows/publish-github.yml@FULL_SHA
    permissions:
      contents: write
      actions: read
    with:
      version: ${{ inputs.version }}
      artifact: downloads
      dry-run: ${{ !inputs.publish }}
```

Use a flat directory of nonempty files. Names must start with an ASCII letter
or digit and contain only letters, digits, dots, underscores and hyphens.
No subdirectories, symlinks, configuration files or credentials. The workflow
does not run the files. GitHub's default token needs permission to create
releases and tags. Restricted tags can require a pre-existing, authorized tag.

## Verification and retries

The job checks the commit behind the tag and compares all uploaded file names
and SHA-256 digests with the artifact. A different commit, missing digest, extra
file or changed binary stops the job. Verify the existing release before deciding
whether to ship a new version. If an interrupted upload left an unpublished draft,
inspect it before retrying. This workflow never deletes drafts.

For a [Homebrew tap](homebrew.md), make the tap job depend on the published
release. For [npm](npm.md) or [PyPI](pypi.md), reuse the same build artifact
when it contains exactly the files the registry expects. Never rebuild signed
files just to retry a failed upload.
