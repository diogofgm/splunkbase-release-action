#!/usr/bin/env python3
"""Upload a Splunk app package to Splunkbase and wait until validation finishes.

The upload uses the same endpoint this workflow already called:

    POST https://splunkbase.splunk.com/api/v1/app/{app_id}/new_release/

Authentication prefers the current Splunk API JWT
(GET https://api.splunk.com/2.0/rest/login/splunk) and falls back to HTTP
Basic on the Splunkbase v1 calls when that login is unavailable. The package
id from the upload response is polled at:

    GET https://splunkbase.splunk.com/api/v1/package/{package_id}/

until ``result`` is a terminal pass or fail. A pass is accepted only when the
body also includes a release id (``message.release_file``), which is the field
current publishers of this endpoint read after vetting.

This was checked against Splunk's published API docs and against publishers
that call this same upload endpoint. It was not run against a live Splunkbase
account.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

SPLUNKBASE_ORIGIN = "https://splunkbase.splunk.com"
LOGIN_URL = "https://api.splunk.com/2.0/rest/login/splunk"
PASS_RESULTS = {"pass", "passed", "success"}
FAIL_RESULTS = {"fail", "failed", "failure", "error", "rejected"}
MAX_TIMEOUT_SECONDS = 3600
MIN_POLL_SECONDS = 1
BODY_LIMIT = 4000

Log = Callable[[str], None]
Sleep = Callable[[float], None]
Clock = Callable[[], float]
Mask = Callable[[str], None]
# status, headers, body
Transport = Callable[..., tuple]


class SplunkbaseError(Exception):
    """A publish failure that should fail the job. The message is safe to print."""

    def __init__(self, message: str, summary: Optional[str] = None) -> None:
        super().__init__(message)
        self.summary = summary if summary is not None else message


@dataclass
class PublishResult:
    app_id: str
    package_name: str
    package_id: str
    release_id: str
    status: str
    splunkbase_url: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def urllib_transport(method, url, headers=None, data=None, timeout=120):
    """Return ``(status, headers, body)``. Status ``0`` means the host was not reached.

    Redirects are not followed. The upload URL is on splunkbase.splunk.com and
    the login URL is on api.splunk.com; following a redirect would drop or
    forward the ``Authorization`` header.
    """
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, _header_map(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read() if exc.fp is not None else b""
        return exc.code, _header_map(exc.headers), payload
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, {}, f"network error: {exc}".encode()


def _header_map(headers) -> dict:
    if headers is None:
        return {}
    return {str(key): str(value) for key, value in headers.items()}


def _default_log(message: str) -> None:
    print(message, flush=True)


def _default_mask(value: str) -> None:
    if value and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{value}", flush=True)


def redact(text: str, secrets: Sequence[str]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def _decode(body: bytes) -> str:
    if isinstance(body, str):
        return body
    return body.decode("utf-8", "replace")


def _snippet(body: bytes, limit: int = 1500) -> str:
    text = _decode(body).strip()
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def parse_json(body: bytes):
    try:
        return json.loads(_decode(body))
    except (json.JSONDecodeError, UnicodeError):
        return None


def _present(value) -> bool:
    if value is None or isinstance(value, bool):
        return False
    text = str(value).strip()
    return text != "" and text.lower() != "null"


def _format_value(value) -> str:
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def failure_details(payload) -> str:
    """Pull the error text Splunkbase sends back, in a stable order."""
    if not isinstance(payload, dict):
        return _format_value(payload)[:BODY_LIMIT]
    parts: list[str] = []
    for key in ("detail", "error", "errors", "non_field_errors"):
        value = payload.get(key)
        if value not in (None, "", [], {}):
            parts.append(f"{key}: {_format_value(value)}")
    message = payload.get("message")
    if isinstance(message, dict):
        nested = []
        for key in ("error", "errors", "details", "failures", "message"):
            value = message.get(key)
            if value not in (None, "", [], {}):
                nested.append(f"{key}: {_format_value(value)}")
        if nested:
            parts.extend(nested)
        elif message:
            parts.append(_format_value(message))
    elif isinstance(message, str) and message.strip():
        parts.append(message.strip())
    if not parts:
        parts.append(_format_value(payload))
    return "\n".join(parts)[:BODY_LIMIT]


def classify_status(payload: Mapping) -> str:
    """Return ``pass``, ``fail``, or ``pending``.

    ``result`` is the field the v1 package endpoint uses. ``status`` is only
    consulted when ``result`` is absent. ``ready`` stays pending: on the
    package record it means "ready for validation", not "published".
    """
    if not isinstance(payload, Mapping):
        return "pending"
    if _present(payload.get("result")):
        value = str(payload.get("result")).strip().lower()
    elif _present(payload.get("status")):
        value = str(payload.get("status")).strip().lower()
    else:
        return "pending"
    if value in PASS_RESULTS:
        return "pass"
    if value in FAIL_RESULTS:
        return "fail"
    return "pending"


def release_id_from(payload: Mapping) -> str:
    if not isinstance(payload, Mapping):
        return ""
    message = payload.get("message")
    candidates = []
    if isinstance(message, dict):
        candidates.extend(message.get(key) for key in ("release_file", "release_id", "id"))
    candidates.extend(payload.get(key) for key in ("release_id", "release_file"))
    for value in candidates:
        if _present(value):
            return str(value).strip()
    return ""


def splunkbase_listing_url(app_id: str) -> str:
    return f"{SPLUNKBASE_ORIGIN}/app/{app_id}/"


def _retry_after_seconds(headers: Mapping) -> Optional[float]:
    if not headers:
        return None
    raw = headers.get("Retry-After", headers.get("retry-after"))
    if raw is None:
        return None
    try:
        return float(str(raw).strip())
    except ValueError:
        return None


def _token_from_login(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data")
    if isinstance(data, dict) and _present(data.get("token")):
        return str(data["token"]).strip()
    return ""


def _basic_token(username: str, password: str) -> str:
    return base64.b64encode(f"{username}:{password}".encode()).decode("ascii")


def encode_multipart(fields: Sequence[tuple[str, str]], filename: str, content: bytes) -> tuple[str, bytes]:
    """Build a multipart body. ``files[]`` is appended after the text fields."""
    for _ in range(5):
        boundary = uuid.uuid4().hex
        if boundary.encode() not in content:
            break
    else:
        raise SplunkbaseError("Could not choose a multipart boundary that is absent from the package.")
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.extend(
            [
                f"--{boundary}".encode(),
                f'Content-Disposition: form-data; name="{name}"'.encode(),
                b"",
                str(value).encode("utf-8"),
            ]
        )
    chunks.extend(
        [
            f"--{boundary}".encode(),
            f'Content-Disposition: form-data; name="files[]"; filename="{filename}"'.encode(),
            b"Content-Type: application/gzip",
            b"",
            content,
            f"--{boundary}--".encode(),
            b"",
        ]
    )
    return boundary, b"\r\n".join(chunks)


def _validate_app_id(app_id: str) -> str:
    app_id = app_id.strip()
    if not app_id or any(char in app_id for char in "/\\?# \t\r\n") or ".." in app_id:
        raise SplunkbaseError(
            f"SPLUNKBASE_ID {app_id!r} is not a usable Splunkbase app id. "
            "Use the numeric id from the app's Splunkbase URL."
        )
    return app_id


def _validate_timing(timeout: float, poll_interval: float) -> tuple[float, float]:
    if timeout != timeout or timeout < 0 or timeout > MAX_TIMEOUT_SECONDS:  # NaN or out of range
        raise SplunkbaseError(
            f"Validation timeout must be between 0 and {MAX_TIMEOUT_SECONDS} seconds."
        )
    if poll_interval != poll_interval or poll_interval < MIN_POLL_SECONDS:
        raise SplunkbaseError(f"Poll interval must be at least {MIN_POLL_SECONDS} second.")
    return timeout, poll_interval


class SplunkbaseClient:
    def __init__(
        self,
        username: str,
        password: str,
        *,
        transport: Transport = urllib_transport,
        sleep: Sleep = time.sleep,
        clock: Clock = time.monotonic,
        log: Log = _default_log,
        mask: Mask = _default_mask,
        splunkbase_origin: str = SPLUNKBASE_ORIGIN,
        login_url: str = LOGIN_URL,
    ) -> None:
        self.username = username
        self.password = password
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self.log = log
        self.mask = mask
        self.splunkbase_origin = splunkbase_origin.rstrip("/")
        self.login_url = login_url
        self.mode = ""
        self.token = ""

    def _secrets(self) -> list[str]:
        secrets = [self.password, self.token, _basic_token(self.username, self.password)]
        return [item for item in secrets if item]

    def _redact(self, text: str) -> str:
        return redact(text, self._secrets())

    def _auth_headers(self, extra: Optional[dict] = None) -> dict:
        if self.mode == "bearer":
            header = f"Bearer {self.token}"
        elif self.mode == "basic":
            header = f"Basic {_basic_token(self.username, self.password)}"
        else:
            raise SplunkbaseError("Splunkbase client is not authenticated.")
        headers = {"Authorization": header, "Accept": "application/json", "User-Agent": "splunkbase-release-action"}
        if extra:
            headers.update(extra)
        return headers

    def login(self) -> None:
        """Obtain a JWT, or record that later calls should use basic auth.

        Login is retried on HTTP 5xx and network errors. The package upload is
        never retried: a failed response can still have created the release.
        """
        basic = _basic_token(self.username, self.password)
        # Mask the password and the Basic credential before any response is logged.
        # GitHub auto-masks the secret string, not the base64 form sent on the wire.
        self.mask(self.password)
        self.mask(basic)
        delays = (1, 2, 4)
        last_status = 0
        last_body = b""
        last_token = ""
        for attempt, delay in enumerate(delays):
            status, _headers, body = self.transport(
                "GET",
                self.login_url,
                headers={
                    "Authorization": f"Basic {basic}",
                    "Accept": "application/json",
                    "User-Agent": "splunkbase-release-action",
                },
                timeout=60,
            )
            last_status, last_body = status, body
            token = _token_from_login(parse_json(body))
            if token:
                last_token = token
                self.mask(token)
            if status == 200 and token:
                self.mode = "bearer"
                self.token = token
                self.log("Authenticated to the Splunk API.")
                return
            transient = status == 0 or status >= 500
            if transient and attempt < len(delays) - 1:
                self.log(
                    f"Splunk API login did not complete (HTTP {status or 'network error'}). Retrying."
                )
                self.sleep(delay)
                continue
            break
        detail = ""
        if last_status != 200:
            snippet = self._redact(_snippet(last_body, 300))
            if last_token:
                snippet = snippet.replace(last_token, "***")
            if snippet:
                detail = f" Response: {snippet}"
        self.mode = "basic"
        self.log(
            "Splunk API JWT login was unavailable "
            f"(HTTP {last_status or 'network error'}). Using Splunkbase basic auth.{detail}"
        )

    def upload(self, app_id: str, package_path: Path, splunk_versions: str, cim_versions: str, visibility: str) -> str:
        filename = package_path.name
        if any(char in filename for char in '"\r\n\\'):
            raise SplunkbaseError(f"Package filename {filename!r} cannot be uploaded as a form field.")
        content = package_path.read_bytes()
        fields = [
            ("filename", filename),
            ("cim_versions", cim_versions),
            ("splunk_versions", splunk_versions),
            ("visibility", visibility),
        ]
        boundary, body = encode_multipart(fields, filename, content)
        url = f"{self.splunkbase_origin}/api/v1/app/{app_id}/new_release/"
        status, _headers, response = self.transport(
            "POST",
            url,
            headers=self._auth_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
            data=body,
            timeout=180,
        )
        payload = parse_json(response)
        safe_body = self._redact(_snippet(response))
        if not isinstance(payload, dict):
            raise SplunkbaseError(
                f"Splunkbase upload for app {app_id} returned HTTP {status} and no JSON object. Body: {safe_body}",
                summary=_upload_summary(app_id, filename, status, safe_body),
            )
        if status < 200 or status >= 300:
            raise SplunkbaseError(
                f"Splunkbase upload failed for app {app_id} (HTTP {status}).\n{self._redact(failure_details(payload))}",
                summary=_upload_summary(app_id, filename, status, self._redact(failure_details(payload))),
            )
        if classify_status(payload) == "fail" or _has_errors(payload):
            raise SplunkbaseError(
                f"Splunkbase rejected the upload for app {app_id} (HTTP {status}).\n"
                f"{self._redact(failure_details(payload))}",
                summary=_upload_summary(app_id, filename, status, self._redact(failure_details(payload))),
            )
        package_id = payload.get("id")
        if not _present(package_id):
            raise SplunkbaseError(
                f"Splunkbase upload for app {app_id} returned HTTP {status} without a package id.\n"
                f"{self._redact(failure_details(payload))}",
                summary=_upload_summary(app_id, filename, status, self._redact(failure_details(payload))),
            )
        package_id = str(package_id).strip()
        self.log(f"Uploaded {filename} to Splunkbase app {app_id}. Package id: {package_id}")
        return package_id

    def wait_for_validation(self, app_id: str, package_id: str, timeout: float, poll_interval: float) -> tuple[str, str]:
        url = f"{self.splunkbase_origin}/api/v1/package/{package_id}/"
        deadline = self.clock() + timeout
        started = self.clock()
        last_label = ""
        last_snippet = ""
        consecutive_404 = 0
        while True:
            status, headers, body = self.transport("GET", url, headers=self._auth_headers(), timeout=60)
            elapsed = self.clock() - started
            safe_body = self._redact(_snippet(body))
            if status in (401, 403):
                raise SplunkbaseError(
                    f"Splunkbase rejected the status check for package {package_id} (HTTP {status}).\n{safe_body}",
                    summary=_status_summary(app_id, package_id, f"HTTP {status}", safe_body, failed=True),
                )
            if status == 404:
                consecutive_404 += 1
                last_label = "HTTP 404"
                last_snippet = safe_body
                if consecutive_404 >= 3:
                    raise SplunkbaseError(
                        f"Splunkbase has no package {package_id} (HTTP 404) for app {app_id}.\n{safe_body}",
                        summary=_status_summary(app_id, package_id, "HTTP 404", safe_body, failed=True),
                    )
            elif status == 200:
                consecutive_404 = 0
                payload = parse_json(body)
                if not isinstance(payload, dict):
                    raise SplunkbaseError(
                        f"Package {package_id} status was not a JSON object.\n{safe_body}",
                        summary=_status_summary(app_id, package_id, "invalid JSON", safe_body, failed=True),
                    )
                kind = classify_status(payload)
                label = str(payload.get("result") or payload.get("status") or kind)
                self.log(f"Package {package_id}: result={label} ({int(elapsed)}s)")
                last_label = label
                last_snippet = self._redact(failure_details(payload))
                if kind == "pass":
                    release_id = release_id_from(payload)
                    if not release_id:
                        raise SplunkbaseError(
                            f"Splunkbase reported pass for package {package_id} (app {app_id}) "
                            "but did not include a release id (message.release_file). "
                            "The publish is not confirmed.\n"
                            f"{last_snippet}",
                            summary=_status_summary(app_id, package_id, "pass without release id", last_snippet, failed=True),
                        )
                    self.log(f"Splunkbase validation passed. Release id: {release_id}")
                    return "pass", release_id
                if kind == "fail":
                    raise SplunkbaseError(
                        f"Splunkbase validation failed for package {package_id} (app {app_id}).\n{last_snippet}\n"
                        "A GitHub release was not created.",
                        summary=_status_summary(app_id, package_id, "fail", last_snippet, failed=True),
                    )
            elif status == 429 or status == 0 or status >= 500:
                consecutive_404 = 0
                last_label = f"HTTP {status or 'network error'}"
                last_snippet = safe_body
                self.log(f"Package {package_id}: {last_label}, will keep polling ({int(elapsed)}s)")
            else:
                raise SplunkbaseError(
                    f"Status check for package {package_id} returned HTTP {status}.\n{safe_body}",
                    summary=_status_summary(app_id, package_id, f"HTTP {status}", safe_body, failed=True),
                )

            remaining = deadline - self.clock()
            if remaining <= 0:
                raise SplunkbaseError(
                    f"Timed out after {int(timeout)}s waiting for Splunkbase to finish validating "
                    f"package {package_id} (app {app_id}). Last status: {last_label or 'unknown'}.\n"
                    f"{last_snippet}\n"
                    "The package was uploaded. Re-running this workflow sends another upload. "
                    "Splunkbase rejects a new upload while a release is still pending validation.",
                    summary=_status_summary(
                        app_id,
                        package_id,
                        f"timed out ({last_label or 'unknown'})",
                        last_snippet,
                        failed=True,
                    ),
                )
            delay = poll_interval
            if status == 429:
                retry_after = _retry_after_seconds(headers)
                if retry_after is not None:
                    delay = max(poll_interval, retry_after)
            self.sleep(min(delay, remaining))


def _has_errors(payload: Mapping) -> bool:
    for key in ("errors", "detail", "non_field_errors"):
        value = payload.get(key)
        if value not in (None, "", [], {}):
            return True
    return False


def _upload_summary(app_id: str, filename: str, status: int, detail: str) -> str:
    return "\n".join(
        [
            "### Splunkbase publish failed",
            "",
            f"Upload of `{filename}` to app `{app_id}` failed (HTTP {status}).",
            "",
            "```",
            _fence(detail),
            "```",
            "",
            "A GitHub release was not created.",
            "",
        ]
    )


def _status_summary(app_id: str, package_id: str, status: str, detail: str, *, failed: bool) -> str:
    heading = "### Splunkbase publish failed" if failed else "### Splunkbase publish"
    lines = [
        heading,
        "",
        f"App `{app_id}` package id `{package_id}` status: {status}.",
        "",
        "```",
        _fence(detail),
        "```",
        "",
        f"Listing: {splunkbase_listing_url(app_id)}",
        "",
    ]
    if failed:
        lines.append("A GitHub release was not created.")
        lines.append("")
    return "\n".join(lines)


def _success_summary(result: PublishResult) -> str:
    return "\n".join(
        [
            "### Splunkbase publish",
            "",
            "| | |",
            "| --- | --- |",
            f"| App | `{result.app_id}` |",
            f"| Package | `{result.package_name}` |",
            f"| Package ID | `{result.package_id}` |",
            f"| Release ID | `{result.release_id}` |",
            f"| Status | {result.status} |",
            f"| Listing | {result.splunkbase_url} |",
            "",
        ]
    )


def _fence(text: str) -> str:
    return (text or "").replace("```", "'''")


def append_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or not markdown:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(markdown)
        if not markdown.endswith("\n"):
            handle.write("\n")


def write_outputs(values: Mapping[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            text = str(value).replace("\r", " ").replace("\n", " ")
            handle.write(f"{key}={text}\n")


def emit_error(message: str, title: str = "Splunkbase publish") -> None:
    flat = " ".join(message.split())
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Workflow commands are single-line. The full text goes to stderr and the summary.
        safe_title = title.replace("\n", " ")
        print(f"::error title={safe_title}::{flat[:1000]}", flush=True)
    print(message, file=sys.stderr, flush=True)


def publish_package(
    *,
    app_id: str,
    package_path: str,
    splunk_versions: str,
    cim_versions: str = "",
    visibility: str = "true",
    username: str,
    password: str,
    timeout: float = 900,
    poll_interval: float = 15,
    transport: Transport = urllib_transport,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    log: Log = _default_log,
    mask: Mask = _default_mask,
    splunkbase_origin: str = SPLUNKBASE_ORIGIN,
    login_url: str = LOGIN_URL,
) -> PublishResult:
    app_id = _validate_app_id(app_id)
    timeout, poll_interval = _validate_timing(timeout, poll_interval)
    if visibility not in ("true", "false"):
        raise SplunkbaseError("visibility must be 'true' or 'false'.")
    splunk_versions = splunk_versions.strip()
    if not splunk_versions:
        raise SplunkbaseError("SPLUNKBASE_SPLUNK_VERSION is empty. Set it in .splunkbase.")
    if not username or not password:
        raise SplunkbaseError("SPLUNKBASE_USER and SPLUNKBASE_PASSWORD must be set.")
    package = Path(package_path)
    if not package.is_file():
        raise SplunkbaseError(f"Package file not found: {package}")
    if package.stat().st_size <= 0:
        raise SplunkbaseError(f"Package file is empty: {package}")

    client = SplunkbaseClient(
        username,
        password,
        transport=transport,
        sleep=sleep,
        clock=clock,
        log=log,
        mask=mask,
        splunkbase_origin=splunkbase_origin,
        login_url=login_url,
    )
    client.login()
    package_id = client.upload(app_id, package, splunk_versions, cim_versions.strip(), visibility)
    status, release_id = client.wait_for_validation(app_id, package_id, timeout, poll_interval)
    return PublishResult(
        app_id=app_id,
        package_name=package.name,
        package_id=package_id,
        release_id=release_id,
        status=status,
        splunkbase_url=splunkbase_listing_url(app_id),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--splunk-versions", required=True)
    parser.add_argument("--cim-versions", default="")
    parser.add_argument("--visibility", default="true", choices=("true", "false"))
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--poll-interval", type=float, default=15)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = publish_package(
            app_id=args.app_id,
            package_path=args.package,
            splunk_versions=args.splunk_versions,
            cim_versions=args.cim_versions,
            visibility=args.visibility,
            username=os.environ.get("SPLUNKBASE_USER", ""),
            password=os.environ.get("SPLUNKBASE_PASSWORD", ""),
            timeout=args.timeout,
            poll_interval=args.poll_interval,
        )
    except SplunkbaseError as exc:
        append_summary(exc.summary)
        emit_error(str(exc))
        return 1
    write_outputs(
        {
            "package_id": result.package_id,
            "release_id": result.release_id,
            "splunkbase_status": result.status,
            "splunkbase_url": result.splunkbase_url,
        }
    )
    append_summary(_success_summary(result))
    print(
        f"Splunkbase app {result.app_id} package {result.package_id} "
        f"release {result.release_id}: {result.status}"
    )
    print(result.splunkbase_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
