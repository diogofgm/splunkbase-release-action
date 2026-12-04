# Splunkbase Release Github Action

This repository provides a reusable workflow that builds a Splunk app and publishes it to Splunkbase.

Existing callers keep working without changes. New inputs default to the previous behavior: the package is uploaded with `visibility=true`, and a GitHub release is created only when the caller opts in.

## Usage

### Repo structure

The caller repository needs a `package` folder with the Splunk app contents, a `.splunkbase` file, and a workflow that calls this one.

```
.github/
├─ workflows/
│  ├─ splunkbase_release.yml
package/
├─ default/
├─ metadata/
├─ app.manifest
├─ README
├─ LICENSE
.splunkbase
```

#### Caller workflow

```yaml
name: Release to Splunkbase
on: workflow_dispatch

jobs:
  publish:
    uses: diogofgm/splunkbase-release-action/.github/workflows/splunkbase-release-action.yml@<tag>
    secrets:
      SPLUNKBASE_USER: ${{ secrets.SPLUNKBASE_USER }}
      SPLUNKBASE_PASSWORD: ${{ secrets.SPLUNKBASE_PASSWORD }}
```

#### Caller workflow with a GitHub release

The release is created on the **caller** repository after Splunkbase reports that validation passed. `contents: write` is required only when `create_github_release` is true.

```yaml
name: Release to Splunkbase
on: workflow_dispatch

permissions:
  contents: write

jobs:
  publish:
    uses: diogofgm/splunkbase-release-action/.github/workflows/splunkbase-release-action.yml@<tag>
    with:
      create_github_release: true
      # Optional. Defaults are listed under Inputs.
      # github_release_tag: v1.2.3
      # github_release_notes: "Shipped to Splunkbase."
      # github_release_generate_notes: true
      # github_release_draft: false
      # github_release_prerelease: false
    secrets:
      SPLUNKBASE_USER: ${{ secrets.SPLUNKBASE_USER }}
      SPLUNKBASE_PASSWORD: ${{ secrets.SPLUNKBASE_PASSWORD }}
      # Optional. Omit it to use the caller GITHUB_TOKEN.
      # A PAT is needed when the new release should trigger other workflows,
      # because events created with GITHUB_TOKEN do not start workflows.
      # GH_TOKEN: ${{ secrets.RELEASE_PAT }}
```

#### `.splunkbase`

```
SPLUNKBASE_ID=XXXX
SPLUNKBASE_SPLUNK_VERSION=8.1,8.2,9.0
SPLUNKBASE_SPLUNK_CIM_VERSION=4.x
```

`SPLUNKBASE_ID` is the numeric id in the app's Splunkbase URL (`https://splunkbase.splunk.com/app/XXXX/`). `SPLUNKBASE_SPLUNK_CIM_VERSION` may be omitted.

The add-on id and version still come from `package/default/app.conf` (`id` and `version`). The GitHub release tag defaults to `v` plus that version.

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `ucc_gen_version` | `5.10.2` | `ucc-gen` version installed to build the app. |
| `create_github_release` | `false` | Create a GitHub release and attach the built package after Splunkbase validation passes. |
| `github_release_tag` | `v<version>` | Tag to create. |
| `github_release_name` | `<add-on id> <version>` | Release title. |
| `github_release_notes` | empty | Release notes. Prepended to generated notes when both are set. |
| `github_release_generate_notes` | `true` | Ask GitHub to generate notes from commits. Used only when a release is created. |
| `github_release_draft` | `false` | Create the release as a draft. |
| `github_release_prerelease` | `false` | Mark the release as a prerelease. |
| `github_release_target` | caller commit (`github.sha`) | Commit or branch the tag points at. |
| `validation_timeout_seconds` | `900` | How long to wait for Splunkbase validation. Maximum `3600`. |
| `validation_poll_interval_seconds` | `15` | Delay between status checks. Minimum `1`. |

## Secrets

| Secret | Required | Description |
| --- | --- | --- |
| `SPLUNKBASE_USER` | yes | splunk.com username |
| `SPLUNKBASE_PASSWORD` | yes | splunk.com password |
| `GH_TOKEN` | no | Token used to create the GitHub release. Defaults to the caller `GITHUB_TOKEN`. |

Credentials are passed through the environment and are not printed. The Splunk API token is masked in the Actions log.

## Outputs

| Output | Description |
| --- | --- |
| `addon_name` | Add-on id from `package/default/app.conf`. |
| `addon_version` | Version from `package/default/app.conf`. |
| `package_id` | Id returned by the Splunkbase upload. |
| `release_id` | Splunkbase release id (`message.release_file`) after validation passes. |
| `splunkbase_status` | Terminal validation result (`pass`). |
| `splunkbase_url` | `https://splunkbase.splunk.com/app/<id>/` |
| `github_release_url` | Release URL, or empty when no GitHub release was requested. |

The publish and release jobs also write a markdown summary to the workflow run (`GITHUB_STEP_SUMMARY`).

## Permissions

Leave the caller workflow permissions as they are when `create_github_release` is false. This reusable workflow does not declare its own `permissions` block, so it cannot raise or lower the caller's token.

Creating a release needs `contents: write` on the caller workflow:

```yaml
permissions:
  contents: write
```

That scope lets `GITHUB_TOKEN` create the tag, the release, and the package asset. Pass `GH_TOKEN` when the release should start other workflows.

## What the publish step does

1. Build and package the app the same way as before (`ucc-gen`, then `slim package`).
2. Authenticate with `SPLUNKBASE_USER` and `SPLUNKBASE_PASSWORD`. The workflow requests a JWT from `GET https://api.splunk.com/2.0/rest/login/splunk`. If that login is unavailable, it uses HTTP Basic on the Splunkbase v1 calls, which is how this workflow authenticated before.
3. Upload the package **once** to `POST https://splunkbase.splunk.com/api/v1/app/<id>/new_release/` with `files[]`, `filename`, `splunk_versions`, `cim_versions`, and `visibility=true`.
4. Read the package id from the JSON body and treat a non-2xx response, a missing id, or an error payload as a failure.
5. Poll `GET https://splunkbase.splunk.com/api/v1/package/<package id>/` until `result` is terminal (`pass` / `fail` and the same words in a few spellings), the request is unauthorized, or the timeout is reached. `ready` and `processing` stay in progress.
6. Succeed only when the status is a pass **and** the body includes a release id (`message.release_file`). The job fails with Splunkbase's `detail`, `errors`, and `message` text when validation fails.

The upload request is not retried. A 5xx response can still have created the release, and Splunkbase rejects another upload while validation is in progress.

### Why the GitHub release waits for Splunkbase

The GitHub release is a separate job that runs only after the Splunkbase job succeeds. The tag and release are the caller's record that this version shipped, and the asset is the package Splunkbase accepted. Creating them first would leave a tag for a version Splunkbase rejected, and a re-run would fail on the existing tag while the app was still unpublished.

If the release job fails, Splunkbase has already accepted the package. Re-run the failed **GitHub release** job from the workflow run. That retries the release and does not upload to Splunkbase again. Re-running the whole workflow sends another upload, which Splunkbase can reject as a duplicate or as a release that is still pending.

## API behavior that was not verified live

This was checked against Splunk's current publisher documentation and against public clients that call the same `new_release` endpoint (Splunk's `ucc-gen publish` and the SignalFx collector publish script). It was not executed against a live Splunkbase account.

- The v1 package status is expected to look like `{"result":"pass","message":{"release_file":"<release id>"}}` on success and `{"result":"fail","message":{...}}` on failure. Error objects also show up as `detail` or `errors`. Other JSON shapes are included in the job log, but a pass without `release_file` / `release_id` fails the job rather than being treated as published.
- `visibility=true` on the upload is unchanged. Splunk's `ucc-gen` documents that flag as "visible once validation succeeds." This workflow does not make a second call to flip visibility.
- Splunk's newer release guide uses `https://api.splunkbase.splunk.com` with a presigned upload, then `GET /api/v2/apps/validation/{package_id}/` (`Pending`, `Pass`, `Fail`) and `GET /api/v2/apps/{app_id}/packages/{package_id}/`. This workflow stays on the v1 `new_release` endpoint so existing username/password callers hit the same upload API as before. The v2 `validation_status` value `success` means the AppInspect run finished, including runs that found issues, so it is not used as the pass/fail signal.
- JWT login and the basic-auth fallback were not compared on a real account. Basic auth is the fallback when the Splunk API login returns a non-success response, including HTTP 401.
- The publish job checks out this repository's scripts with `job.workflow_repository` and `job.workflow_sha`, which GitHub.com provides for a reusable workflow. GitHub Enterprise Server does not provide those values.

## Tests

Unit tests mock the Splunkbase HTTP API and do not call it:

```bash
python3 -m unittest discover -s tests -v
```

`.github/workflows/unit-tests.yml` runs that command on push and pull request.
