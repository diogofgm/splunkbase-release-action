"""Mocked Splunkbase upload and validation tests. No test contacts splunkbase.splunk.com."""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import splunkbase_publish as sb  # noqa: E402

# Distinctive stand-in values. They are not credentials.
MARKER = "fixture-marker"
ACCOUNT = "fixture-account"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeTransport:
    def __init__(self, login_status=200, login_body=None, upload_status=200, upload_body=None, polls=None):
        self.calls = []
        self.login_status = login_status
        self.login_body = {"status": "success", "data": {"token": "jwt-token-value"}} if login_body is None else login_body
        self.upload_status = upload_status
        self.upload_body = {"id": "pkg-77"} if upload_body is None else upload_body
        self.polls = list(polls or [{"result": "pass", "message": {"release_file": 9911}}])

    def __call__(self, method, url, headers=None, data=None, timeout=120):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data, "timeout": timeout})
        if url.endswith("/2.0/rest/login/splunk"):
            return self.login_status, {}, _as_bytes(self.login_body)
        if method == "POST" and url.endswith("/new_release/"):
            return self.upload_status, {}, _as_bytes(self.upload_body)
        if method == "GET" and "/api/v1/package/" in url:
            item = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            if isinstance(item, tuple):
                status, headers, body = item
                return status, headers, _as_bytes(body)
            return 200, {}, _as_bytes(item)
        return 500, {}, b'{"detail":"not routed"}'

    def posts(self):
        return [call for call in self.calls if call["method"] == "POST"]

    def package_gets(self):
        return [call for call in self.calls if call["method"] == "GET" and "/api/v1/package/" in call["url"]]


def _as_bytes(body) -> bytes:
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode()
    return json.dumps(body).encode()


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.logs: list[str] = []
        self.masked: list[str] = []
        self.clock = Clock()
        self.package = None

    def tearDown(self):
        if self.package is not None:
            self.package.unlink(missing_ok=True)

    def _package(self, contents=b"package-bytes") -> Path:
        path = ROOT / "tests" / "_fixture_app.tar.gz"
        path.write_bytes(contents)
        self.package = path
        return path

    def _publish(self, transport, **overrides):
        package = overrides.pop("package_path", None) or self._package()
        kwargs = dict(
            app_id="42",
            package_path=str(package),
            splunk_versions="8.1,8.2,9.0",
            cim_versions="4.x",
            visibility="true",
            username=ACCOUNT,
            password=MARKER,
            timeout=30,
            poll_interval=5,
            transport=transport,
            sleep=self.clock.sleep,
            clock=self.clock,
            log=self.logs.append,
            mask=self.masked.append,
        )
        kwargs.update(overrides)
        return sb.publish_package(**kwargs)

    def test_happy_path_uses_bearer_and_existing_form_fields(self):
        transport = FakeTransport(polls=[{"result": ""}, {"result": "pass", "message": {"release_file": 9911}}])
        result = self._publish(transport, package_path=self._package(b"hello-package"))
        self.assertEqual(result.package_id, "pkg-77")
        self.assertEqual(result.release_id, "9911")
        self.assertEqual(result.status, "pass")
        self.assertEqual(result.splunkbase_url, "https://splunkbase.splunk.com/app/42/")
        self.assertEqual(len(transport.posts()), 1)
        post = transport.posts()[0]
        self.assertEqual(post["headers"]["Authorization"], "Bearer jwt-token-value")
        body = post["data"]
        self.assertIn(b'name="visibility"\r\n\r\ntrue', body)
        self.assertIn(b'name="splunk_versions"\r\n\r\n8.1,8.2,9.0', body)
        self.assertIn(b'name="cim_versions"\r\n\r\n4.x', body)
        self.assertIn(b'name="filename"\r\n\r\n_fixture_app.tar.gz', body)
        self.assertIn(b'name="files[]"; filename="_fixture_app.tar.gz"', body)
        self.assertIn(b"hello-package", body)
        self.assertNotIn(MARKER.encode(), body)
        self.assertIn(MARKER, self.masked)
        self.assertIn("jwt-token-value", self.masked)
        self.assertNotIn(MARKER, "\n".join(self.logs))
        self.assertNotIn("jwt-token-value", "\n".join(self.logs))
        self.assertEqual(len(transport.package_gets()), 2)

    def test_upload_error_includes_splunkbase_errors_and_redacts_password(self):
        transport = FakeTransport(
            upload_status=400,
            upload_body={"detail": f"pending validation for {MARKER}", "errors": ["check_python_sdk failed"]},
        )
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport)
        message = str(caught.exception)
        self.assertIn("HTTP 400", message)
        self.assertIn("pending validation", message)
        self.assertIn("check_python_sdk failed", message)
        self.assertNotIn(MARKER, message)
        self.assertNotIn(MARKER, caught.exception.summary)
        self.assertEqual(transport.package_gets(), [])
        self.assertEqual(len(transport.posts()), 1)

    def test_upload_without_package_id_fails(self):
        transport = FakeTransport(upload_body={"message": "accepted without an id"})
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport)
        self.assertIn("without a package id", str(caught.exception))

    def test_upload_non_json_fails(self):
        transport = FakeTransport(upload_status=502, upload_body=b"<html>bad gateway</html>")
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport)
        self.assertIn("no JSON object", str(caught.exception))
        self.assertIn("bad gateway", str(caught.exception))

    def test_upload_http_500_is_not_retried(self):
        transport = FakeTransport(upload_status=500, upload_body={"detail": "timeout"})
        with self.assertRaises(sb.SplunkbaseError):
            self._publish(transport)
        self.assertEqual(len(transport.posts()), 1)

    def test_validation_failure_includes_message(self):
        transport = FakeTransport(
            polls=[{"result": "fail", "message": {"error": "check_x failed", "details": ["bin/a.py"]}}]
        )
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport)
        text = str(caught.exception)
        self.assertIn("validation failed", text)
        self.assertIn("check_x failed", text)
        self.assertIn("bin/a.py", text)

    def test_string_failure_message_is_kept(self):
        transport = FakeTransport(polls=[{"result": "failed", "message": "AppInspect rejected the package"}])
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport)
        self.assertIn("AppInspect rejected the package", str(caught.exception))

    def test_pass_without_release_id_is_not_success(self):
        transport = FakeTransport(polls=[{"result": "pass", "message": "Validation passed"}])
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport)
        self.assertIn("release id", str(caught.exception))

    def test_ready_status_is_still_pending(self):
        transport = FakeTransport(
            polls=[{"status": "ready"}, {"result": "Pass", "message": {"release_file": "12"}}]
        )
        result = self._publish(transport)
        self.assertEqual(result.release_id, "12")
        self.assertEqual(result.status, "pass")

    def test_timeout_names_the_package_and_last_status(self):
        transport = FakeTransport(polls=[{"result": "processing"}])
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport, timeout=10, poll_interval=6)
        text = str(caught.exception)
        self.assertIn("pkg-77", text)
        self.assertIn("processing", text)
        self.assertIn("another upload", text)
        self.assertGreaterEqual(len(transport.package_gets()), 2)

    def test_retry_after_is_honored(self):
        transport = FakeTransport(
            polls=[
                (429, {"Retry-After": "30"}, {"detail": "slow down"}),
                {"result": "pass", "message": {"release_file": "5"}},
            ]
        )
        result = self._publish(transport, timeout=100, poll_interval=5)
        self.assertEqual(result.release_id, "5")
        self.assertIn(30, self.clock.slept)

    def test_server_error_while_polling_is_retried(self):
        transport = FakeTransport(
            polls=[
                (503, {}, b"unavailable"),
                {"result": "success", "message": {"release_id": "8"}},
            ]
        )
        result = self._publish(transport, timeout=30, poll_interval=5)
        self.assertEqual(result.release_id, "8")

    def test_repeated_404_fails(self):
        transport = FakeTransport(polls=[(404, {}, b'{"detail":"gone"}')])
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport, timeout=60, poll_interval=1)
        self.assertIn("HTTP 404", str(caught.exception))
        self.assertEqual(len(transport.package_gets()), 3)

    def test_poll_unauthorized_fails_immediately(self):
        transport = FakeTransport(polls=[(401, {}, b'{"detail":"denied"}')])
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(transport, timeout=60, poll_interval=1)
        self.assertIn("HTTP 401", str(caught.exception))
        self.assertEqual(len(transport.package_gets()), 1)

    def test_jwt_rejection_falls_back_to_basic_auth_once(self):
        transport = FakeTransport(login_status=401, login_body={"msg": f"nope {MARKER}"})
        result = self._publish(transport)
        post = transport.posts()[0]
        self.assertTrue(post["headers"]["Authorization"].startswith("Basic "))
        self.assertEqual(len(transport.posts()), 1)
        self.assertNotIn(MARKER, "\n".join(self.logs))
        self.assertIn(MARKER, self.masked)
        self.assertEqual(result.status, "pass")

    def test_login_5xx_is_retried_then_succeeds(self):
        transport = FakeTransport()
        original = transport.login_status
        calls = {"n": 0}

        def flappy(method, url, headers=None, data=None, timeout=120):
            if url.endswith("/2.0/rest/login/splunk"):
                calls["n"] += 1
                if calls["n"] < 3:
                    return 504, {}, b'{"msg":"timeout"}'
            return FakeTransport.__call__(transport, method, url, headers=headers, data=data, timeout=timeout)

        transport.login_status = original
        result = self._publish(flappy)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(result.package_id, "pkg-77")
        self.assertEqual(self.clock.slept[:2], [1, 2])

    def test_missing_credentials(self):
        with self.assertRaises(sb.SplunkbaseError) as caught:
            self._publish(FakeTransport(), username="", password="")
        self.assertIn("SPLUNKBASE_USER", str(caught.exception))
        self.assertNotIn(MARKER, str(caught.exception))

    def test_invalid_app_id(self):
        with self.assertRaises(sb.SplunkbaseError):
            self._publish(FakeTransport(), app_id="../42")

    def test_timeout_cap(self):
        with self.assertRaises(sb.SplunkbaseError):
            self._publish(FakeTransport(), timeout=99999)

    def test_empty_package(self):
        with self.assertRaises(sb.SplunkbaseError):
            self._publish(FakeTransport(), package_path=self._package(b""))

    def test_cli_defaults_keep_visibility_true(self):
        args = sb._parser().parse_args(["--app-id", "42", "--package", "dist/app.tar.gz", "--splunk-versions", "9.0"])
        self.assertEqual(args.visibility, "true")
        self.assertEqual(args.timeout, 900)
        self.assertEqual(args.poll_interval, 15)

    def test_main_writes_outputs_and_summary(self):
        result = sb.PublishResult("42", "app.tar.gz", "pkg-77", "9911", "pass", "https://splunkbase.splunk.com/app/42/")
        with self._output_env() as (summary, output):
            with patch("splunkbase_publish.publish_package", return_value=result):
                code = sb.main(["--app-id", "42", "--package", "dist/app.tar.gz", "--splunk-versions", "9.0"])
            text = output.read_text()
            summary_text = summary.read_text()
        self.assertEqual(code, 0)
        self.assertIn("package_id=pkg-77", text)
        self.assertIn("release_id=9911", text)
        self.assertIn("splunkbase_status=pass", text)
        self.assertIn("splunkbase_url=https://splunkbase.splunk.com/app/42/", text)
        self.assertIn("Package ID", summary_text)
        self.assertNotIn(MARKER, text)

    def test_main_failure_annotation_does_not_include_password(self):
        error = sb.SplunkbaseError("validation failed", summary="### Splunkbase publish failed\n\ncheck failed\n")
        with self._output_env() as (summary, _output):
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                with patch("splunkbase_publish.publish_package", side_effect=error):
                    with patch("sys.stderr"):
                        code = sb.main(["--app-id", "42", "--package", "x", "--splunk-versions", "9.0"])
            summary_text = summary.read_text()
        self.assertEqual(code, 1)
        self.assertIn("check failed", summary_text)
        self.assertNotIn(MARKER, summary_text)

    def _output_env(self):
        summary = ROOT / "tests" / "_summary.md"
        output = ROOT / "tests" / "_output.txt"
        summary.write_text("")
        output.write_text("")
        return _Env(summary, output)


class _Env:
    def __init__(self, summary: Path, output: Path):
        self.summary = summary
        self.output = output
        self._patch = patch.dict(
            os.environ,
            {
                "GITHUB_STEP_SUMMARY": str(summary),
                "GITHUB_OUTPUT": str(output),
                "SPLUNKBASE_USER": ACCOUNT,
                "SPLUNKBASE_PASSWORD": MARKER,
            },
        )

    def __enter__(self):
        self._patch.start()
        return self.summary, self.output

    def __exit__(self, exc_type, exc, tb):
        self._patch.stop()
        self.summary.unlink(missing_ok=True)
        self.output.unlink(missing_ok=True)
        return False


class LocalApiTests(unittest.TestCase):
    def test_real_transport_against_local_server(self):
        server = _Server()
        host, port = server.server_address
        origin = f"http://{host}:{port}"
        package = ROOT / "tests" / "_live_fixture.tar.gz"
        package.write_bytes(b"local-package")
        logs: list[str] = []
        try:
            result = sb.publish_package(
                app_id="42",
                package_path=str(package),
                splunk_versions="9.0",
                cim_versions="",
                username=ACCOUNT,
                password=MARKER,
                timeout=10,
                poll_interval=1,
                transport=sb.urllib_transport,
                splunkbase_origin=origin,
                login_url=f"{origin}/2.0/rest/login/splunk",
                log=logs.append,
            )
        finally:
            server.shutdown()
            server.server_close()
            package.unlink(missing_ok=True)
        self.assertEqual(result.package_id, "pkg-9")
        self.assertEqual(result.release_id, "55")
        posted = server.posts[0]
        self.assertIn(b"local-package", posted)
        self.assertIn(b'name="visibility"\r\n\r\ntrue', posted)
        self.assertIn(b'name="cim_versions"\r\n\r\n', posted)
        self.assertNotIn(MARKER.encode(), posted)
        auths = [item[2] for item in server.hits if item[0] == "POST"]
        self.assertEqual(auths, ["Bearer jwt-from-server"])
        self.assertNotIn(MARKER, "\n".join(logs))

    def test_transport_does_not_follow_redirects(self):
        server = _Server()
        host, port = server.server_address
        try:
            status, _headers, _body = sb.urllib_transport("GET", f"http://{host}:{port}/redirect", timeout=5)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(status, 302)
        self.assertNotIn("/landed", [item[1] for item in server.hits])


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        self.server.hits.append(("GET", self.path, self.headers.get("Authorization", "")))
        if self.path == "/2.0/rest/login/splunk":
            self._send(200, json.dumps({"data": {"token": "jwt-from-server"}}).encode())
            return
        if self.path == "/api/v1/package/pkg-9/":
            body = json.dumps({"result": "pass", "message": {"release_file": "55"}}).encode()
            self._send(200, body)
            return
        if self.path == "/redirect":
            self.send_response(302)
            location = f"http://127.0.0.1:{self.server.server_address[1]}/landed"
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self._send(404, b'{"detail":"missing"}')

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length)
        self.server.hits.append(("POST", self.path, self.headers.get("Authorization", "")))
        self.server.posts.append(data)
        if self.path == "/api/v1/app/42/new_release/":
            self._send(200, b'{"id":"pkg-9"}')
            return
        self._send(404, b"{}")

    def _send(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A003
        return


class _Server(HTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.hits = []
        self.posts = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()


class WorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/splunkbase-release-action.yml").read_text()

    def test_workflow_only_publishes_to_splunkbase(self):
        self.assertNotIn("create_github_release", self.workflow)
        self.assertNotIn("github_release", self.workflow)
        self.assertNotIn("GH_TOKEN", self.workflow)
        self.assertNotIn("contents: write", self.workflow)
        self.assertNotIn("github_release.py", self.workflow)

    def test_scripts_come_from_the_called_workflow_commit(self):
        self.assertIn("repository: ${{ job.workflow_repository }}", self.workflow)
        self.assertIn("ref: ${{ job.workflow_sha }}", self.workflow)

    def test_outputs_are_splunkbase_only(self):
        for name in ("package_id:", "release_id:", "splunkbase_status:", "splunkbase_url:"):
            self.assertIn(name, self.workflow)
        self.assertNotIn("\npermissions:", "\n" + self.workflow)

    def test_existing_upload_contract_is_unchanged(self):
        self.assertIn("--visibility true", self.workflow)
        self.assertIn("needs.build.outputs.addon_name", self.workflow)
        self.assertNotIn("needs.build.outputs.ADDON_NAME", self.workflow)
        self.assertNotIn("::set-output", self.workflow)
        self.assertNotIn("curl", self.workflow)
        for line in self.workflow.splitlines():
            if "echo" in line and any(token in line for token in ("PASSWORD", "TOKEN", "SECRET", "SESSION")):
                self.fail(line)

    def test_publish_script_polls_the_v1_package_endpoint(self):
        script = (ROOT / "scripts/splunkbase_publish.py").read_text()
        self.assertIn("/api/v1/app/", script)
        self.assertIn("/new_release/", script)
        self.assertIn("/api/v1/package/", script)
        self.assertIn("https://api.splunk.com/2.0/rest/login/splunk", script)
        self.assertNotIn("github_release", script)


class RedirectOpenerTests(unittest.TestCase):
    def test_redirect_handler_refuses(self):
        handler = sb._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", None, "http://example.test"))


if __name__ == "__main__":
    unittest.main()
