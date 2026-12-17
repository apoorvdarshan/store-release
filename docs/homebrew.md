# Update a Homebrew tap

Call [publish-homebrew.yml](../.github/workflows/publish-homebrew.yml) after your release
job publishes a stable GitHub Release and uploads its asset. The job checks the asset
against GitHub's SHA-256 and previews the change by default. It needs no mobile config.

## Preview an existing release

Put this caller in the repository that owns the release. Replace `STORE_RELEASE_SHA`
with the full commit SHA of a reviewed store-release release and adapt the example names.
Run it manually from the default branch. No tap secret is needed for a preview.

```yaml
name: Preview Homebrew
on:
  workflow_dispatch:
    inputs:
      version:
        description: Published version without v, for example 1.10.0
        type: string
        required: true
permissions:
  contents: read
jobs:
  homebrew:
    uses: apoorvdarshan/store-release/.github/workflows/publish-homebrew.yml@STORE_RELEASE_SHA
    with:
      version: ${{ inputs.version }}
      tap: owner/homebrew-tools
      path: Casks/my-tool.rb
      asset: tool-${{ inputs.version }}.zip
```

## Publish on a protected tag

Protect `v*` tags against unauthorized creation, changes and deletion. Add this job to
your tag-push release workflow. Here `release` publishes the assets and outputs the bare
version. Keep the tap and recipe path fixed in reviewed workflow code. Use a fine-grained
token restricted to **Contents: Read and write** on that tap alone, saved as the caller's
`TAP_TOKEN` Actions secret. It must be allowed to update the tap's default branch directly.
Branch rules still apply. Pass only this secret.

```yaml
  homebrew:
    needs: release
    permissions:
      contents: read
    uses: apoorvdarshan/store-release/.github/workflows/publish-homebrew.yml@STORE_RELEASE_SHA
    with:
      version: ${{ needs.release.outputs.version }}
      tap: owner/homebrew-tools
      path: Casks/my-tool.rb
      asset: tool-${{ needs.release.outputs.version }}.zip
      dry-run: false
    secrets:
      TAP_TOKEN: ${{ secrets.TAP_TOKEN }}
```

Publishing requires creation of the matching protected `vX.Y.Z` tag (`push`) or a
`release: published` event on that protected tag. Releases created with `GITHUB_TOKEN`
normally do not trigger another workflow; prefer the dependent job above.
Default-branch dispatch is preview only. Pull requests and branch pushes cannot publish.
The job checks out only the pinned tooling. It never runs the caller's code, Ruby, Homebrew
or the downloaded asset.

## Supported inputs and recipes

- `version`: `X.Y.Z` or `vX.Y.Z`, three decimal components without leading zeros, up to
  nine digits each. The caller must own a public, published, non-prerelease `vX.Y.Z`.
- `asset`: one exact uploaded filename, including extension. Use ASCII letters, digits,
  `.`, `_` and `-`, starting with a letter or digit. The public download must be nonempty,
  at most 2 GiB, and have a GitHub `sha256:` digest. Generated source archive links lack
  asset metadata; upload an explicit archive instead.
- `tap`: exact `owner/repo` spelling of a public GitHub.com tap with a simple default
  branch name such as `main`. The tap's recursive tree must fit one GitHub API response.
- `path`: an existing regular, non-executable UTF-8 file up to 64 KiB with LF line endings,
  directly under `Casks` or `Formula`. Use lowercase kebab-case names starting with a
  letter. The first line must identify the same cask or corresponding CamelCase formula.
- `dry-run`: boolean, default `true`. Previews read the public tap anonymously and report
  the target, version, filename, digest and whether a change is needed.

For example, `Casks/my-tool.rb` in a tap for releases from `owner/tool`:

```ruby
cask "my-tool" do
  version "1.9.0"
  sha256 "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

  url "https://github.com/owner/tool/releases/download/v#{version}/tool-#{version}.zip"
  app "My Tool.app"
end
```

A formula such as `Formula/my-tool.rb` may omit `version` with a literal URL:

```ruby
class MyTool < Formula
  url "https://github.com/owner/tool/releases/download/v1.9.0/tool-1.9.0.zip"
  sha256 "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

  def install
    bin.install "my-tool"
  end
end
```

Use one two-space-indented, double-quoted declaration per field as shown. The URL must
point at the caller's exact GitHub release download. The filename may be constant or
contain one version (literal or `#{version}`); interpolation requires explicit `version`.
The updater preserves the rest of the recipe. It supports simple trusted recipes only:
no mirrors, alternate architectures, nested checksums, resources, bottles, revisions,
custom URL expressions or multiple assets per recipe. It does no Ruby syntax validation
or installation test. Review and test the recipe separately before enabling writes.

## Retry safely

The updater refuses downgrades and changed bytes for an already published version.
Identical content succeeds without a commit. It sends the existing file SHA with the
Contents API update and verifies the saved bytes at the returned commit. On conflict,
inspect the intervening change and rerun the failed job. If verification failed after
a write, inspect the tap first: the commit may already exist. A successful run confirms
the file in GitHub; it does not check local Homebrew caches or installability.
