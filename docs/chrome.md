# Release a Chrome extension

Use [publish_chrome.py](../scripts/publish_chrome.py) from a pinned store-release
checkout with Python 3.11+. It uses the [Chrome Web Store API v2](https://developer.chrome.com/docs/webstore/api/reference/rest)
for updates to an existing, fully public item. This standalone script needs only
the standard library. It is separate from the mobile CLI and has no workflow trigger.

## Check the tested ZIP

Provide a short-lived Google OAuth access token through `CWS_ACCESS_TOKEN` in the
process environment only. Use `https://www.googleapis.com/auth/chromewebstore.readonly`
for checks and `https://www.googleapis.com/auth/chromewebstore` for submission.
Obtain the token separately with an authorized publisher identity, for example by
service account impersonation. Keep it out of arguments, logs and artifacts.

```bash
python3 -I scripts/publish_chrome.py --publisher-id "$PUBLISHER_ID" \
  --item-id "$ITEM_ID" --version "$VERSION" --zip "$ZIP"
```

Use the publisher ID and the 32-letter extension ID from the developer dashboard.
`VERSION` is the exact manifest version, without `v`. The script checks a regular
ZIP (stored or deflated, up to 128 MiB compressed and 512 MiB expanded), member
paths, checksums and a single root Manifest V3 `manifest.json` up to 1 MiB.
It prints the ZIP SHA-256 and the requested version's status. No code from the ZIP runs.

- `public`: Chrome reports the exact version published at 100% on one channel.
- `pending`: submitted for review. `staged`: approved and waiting for publication.
  Neither is public. Both prevent resubmission.
- `unsubmitted`: a newer version with no visible submission. Check the dashboard
  for an existing draft. The API cannot identify an unsubmitted draft's ZIP.
- `draft-unknown`: missing public baseline or evidence of a recent asynchronous
  upload. The command stops. Check the dashboard before proceeding.

A successful check can report a nonpublic state. Gate downstream publication on
**both** a successful exit and the final `status=public` field. The API reports
versions, not the published ZIP digest. Verify the public download separately
if you need proof of the files served.

## Submit once

Review the extension ID, permissions, privacy disclosures, tested ZIP digest and
dashboard draft before authorizing a write. For `unsubmitted`, the check prints
an `intent=` line binding the publisher, item, version and digest. Supply its
reviewed value as `APPROVED_INTENT`. Use a trusted, existing writable directory
for `STATE_DIR`, shared across retries for this item.

```bash
python3 -I scripts/publish_chrome.py --publisher-id "$PUBLISHER_ID" \
  --item-id "$ITEM_ID" --version "$VERSION" --zip "$ZIP" \
  --submit --intent "$APPROVED_INTENT" --state-dir "$STATE_DIR"
```

The script records the attempt before uploading, checks the upload identity
and version, then prints `uploaded-draft`. It requests normal review with
automatic publication on approval and blocks on warnings. It rechecks status
once. Repeat the read-only command after review. It never publishes an existing
draft, changes listings or rollout settings, or retries a write automatically.

For a release workflow, build and test without publisher credentials. Pass the
same artifact to a protected, approved release job, serialize jobs per item,
and give only that step a fresh write token. Keep the attempt directory on
durable storage supporting exclusive file creation. An ephemeral runner alone
cannot protect against retries across runs. If durable state is unavailable,
submit locally. Never auto-approve the intent from an untrusted build.

After an error, timeout or interrupted run, check status and inspect the dashboard.
Keep the `ITEM_ID-VERSION.attempt` marker (version padded to four components) unless
you confirm the upload never arrived. Resolve a partial upload or existing draft in the dashboard. The marker
cannot coordinate separate state directories or other publishers. First releases,
partial rollouts, tester-only releases and ambiguous revisions need manual review.
