# Splunkbase Release Github Action

This repository provides a reusable workflow that builds a Splunk app and publishes it to Splunkbase.

Existing callers keep working without changes. The package is still uploaded with `visibility=true`. The workflow now waits until Splunkbase reports that validation finished, and the job fails when the package was not accepted.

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

#### `.splunkbase`

```
SPLUNKBASE_ID=XXXX
SPLUNKBASE_SPLUNK_VERSION=8.1,8.2,9.0
SPLUNKBASE_SPLUNK_CIM_VERSION=4.x
```

`SPLUNKBASE_ID` is the numeric id in the app's Splunkbase URL (`https://splunkbase.splunk.com/app/XXXX/`). `SPLUNKBASE_SPLUNK_CIM_VERSION` may be omitted.

The add-on id and version come from `package/default/app.conf` (`id` and `version`).

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `ucc_gen_version` | `5.10.2` | `ucc-gen` version installed to build the app. |
| `validation_timeout_seconds` | `900` | How long to wait for Splunkbase validation. Maximum `3600`. |
| `validation_poll_interval_seconds` | `15` | Delay between status checks. Minimum `1`. |

## Secrets

| Secret | Required | Description |
| --- | --- | --- |
| `SPLUNKBASE_USER` | yes | splunk.com username |
| `SPLUNKBASE_PASSWORD` | yes | splunk.com password |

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

The publish job writes a markdown summary to the workflow run (`GITHUB_STEP_SUMMARY`).

## What the publish step does

1. Build and package the app the same way as before (`ucc-gen`, then `slim package`).
2. Authenticate with `SPLUNKBASE_USER` and `SPLUNKBASE_PASSWORD`. The workflow requests a JWT from `GET https://api.splunk.com/2.0/rest/login/splunk`. If that login is unavailable, it uses HTTP Basic on the Splunkbase v1 calls, which is how this workflow authenticated before.
3. Upload the package **once** to `POST https://splunkbase.splunk.com/api/v1/app/<id>/new_release/` with `files[]`, `filename`, `splunk_versions`, `cim_versions`, and `visibility=true`.
4. Read the package id from the JSON body and treat a non-2xx response, a missing id, or an error payload as a failure.
5. Poll `GET https://splunkbase.splunk.com/api/v1/package/<package id>/` until `result` is terminal (`pass` / `fail` and the same words in a few spellings), the request is unauthorized, or the timeout is reached. `ready` and `processing` stay in progress.
6. Succeed only when the status is a pass **and** the body includes a release id (`message.release_file`). The job fails with Splunkbase's `detail`, `errors`, and `message` text when validation fails.

The upload request is not retried. A 5xx response can still have created the release, and Splunkbase rejects another upload while validation is in progress. Re-running the workflow sends another upload, which Splunkbase can reject as a duplicate or as a release that is still pending.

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
