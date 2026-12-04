"""Tests for GitHub release creation. gh is not executed."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import github_release as gr  # noqa: E402

TOKEN = "fixture-release-token"


class CommandTests(unittest.TestCase):
    def test_notes_are_prepended_when_generation_is_also_requested(self):
        command = gr.build_gh_command(
            tag="v1.0.2",
            title="TA-ibm_datapower 1.0.2",
            target="abc123",
            package="dist/TA-ibm_datapower-1.0.2.tar.gz",
            notes="Shipped\nsecond line",
            generate_notes=True,
            draft=True,
            prerelease=True,
            repo="acme/app",
        )
        self.assertEqual(command[0], "gh")
        self.assertEqual(command[3], "v1.0.2")
        self.assertIn("--draft", command)
        self.assertIn("--prerelease", command)
        self.assertIn("--generate-notes", command)
        self.assertEqual(command[command.index("--notes") + 1], "Shipped\nsecond line")
        self.assertEqual(command[command.index("--target") + 1], "abc123")
        self.assertEqual(command[command.index("--repo") + 1], "acme/app")
        self.assertNotIn(TOKEN, command)

    def test_generated_notes_alone_omit_the_notes_flag(self):
        command = gr.build_gh_command(
            tag="v1.0.2",
            title="TA 1.0.2",
            target="abc",
            package="app.tar.gz",
            notes="",
            generate_notes=True,
            draft=False,
            prerelease=False,
            repo="acme/app",
        )
        self.assertIn("--generate-notes", command)
        self.assertNotIn("--notes", command)
        self.assertNotIn("--draft", command)
        self.assertNotIn("--prerelease", command)

    def test_explicit_notes_when_generation_is_off(self):
        notes = gr.resolve_notes("", generate=False, addon_name="TA-ibm_datapower", version="1.0.2")
        self.assertEqual(notes, "Release TA-ibm_datapower 1.0.2.")
        self.assertEqual(gr.resolve_notes("", generate=True, addon_name="TA", version="1.0.2"), "")
        self.assertEqual(gr.default_tag("1.0.2"), "v1.0.2")
        self.assertEqual(gr.default_title("TA-ibm_datapower", "1.0.2"), "TA-ibm_datapower 1.0.2")

    def test_release_url_is_the_last_https_line(self):
        self.assertEqual(
            gr.parse_release_url("creating\nhttps://github.com/acme/app/releases/tag/v1.0.2\n"),
            "https://github.com/acme/app/releases/tag/v1.0.2",
        )


class CreateReleaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT / "tests" / "_release"
        self.directory.mkdir(exist_ok=True)
        self.package = self.directory / "TA-ibm_datapower-1.0.2.tar.gz"
        self.package.write_bytes(b"pkg")
        self.summary = self.directory / "summary.md"
        self.output = self.directory / "output.txt"
        self.summary.write_text("")
        self.output.write_text("")

    def tearDown(self):
        for path in (self.package, self.summary, self.output):
            path.unlink(missing_ok=True)
        self.directory.rmdir()

    def _env(self, **extra):
        env = {
            "ADDON_NAME": "TA-ibm_datapower",
            "ADDON_VERSION": "1.0.2",
            "PACKAGE_PATH": str(self.package),
            "RELEASE_TARGET": "deadbeef",
            "GH_REPO": "acme/app",
            "GH_TOKEN": TOKEN,
            "RELEASE_GENERATE_NOTES": "true",
            "RELEASE_NOTES": "",
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_ACTIONS": "true",
            "SPLUNKBASE_URL": "https://splunkbase.splunk.com/app/42/",
            "PATH": os.environ.get("PATH", ""),
        }
        env.update(extra)
        return env

    def test_main_creates_v_tag_and_hides_the_token(self):
        def fake_run(cmd, check=False, capture_output=True, text=True, env=None):
            fake_run.cmd = cmd
            fake_run.env = env
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/acme/app/releases/tag/v1.0.2\n", stderr=""
            )

        with patch.dict(os.environ, self._env(), clear=True):
            with patch("github_release.subprocess.run", fake_run):
                with patch("github_release.shutil.which", return_value="/usr/bin/gh"):
                    code = gr.main([])
        self.assertEqual(code, 0)
        self.assertNotIn(TOKEN, fake_run.cmd)
        self.assertEqual(fake_run.env.get("GH_TOKEN"), TOKEN)
        self.assertEqual(fake_run.cmd[3], "v1.0.2")
        self.assertEqual(fake_run.cmd[fake_run.cmd.index("--target") + 1], "deadbeef")
        self.assertIn("--generate-notes", fake_run.cmd)
        written = self.output.read_text()
        self.assertIn("github_release_url=https://github.com/acme/app/releases/tag/v1.0.2", written)
        self.assertNotIn(TOKEN, written)
        summary = self.summary.read_text()
        self.assertNotIn(TOKEN, summary)
        self.assertIn("v1.0.2", summary)
        self.assertIn("https://splunkbase.splunk.com/app/42/", summary)

    def test_custom_tag_draft_and_prerelease(self):
        def fake_run(cmd, check=False, capture_output=True, text=True, env=None):
            fake_run.cmd = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/app/releases/tag/1.0.2-rc.1\n", stderr="")

        env = self._env(
            RELEASE_TAG="1.0.2-rc.1",
            RELEASE_NAME="RC",
            RELEASE_DRAFT="true",
            RELEASE_PRERELEASE="true",
            RELEASE_GENERATE_NOTES="false",
            RELEASE_NOTES="candidate",
        )
        with patch.dict(os.environ, env, clear=True):
            with patch("github_release.subprocess.run", fake_run):
                with patch("github_release.shutil.which", return_value="/usr/bin/gh"):
                    code = gr.main([])
        self.assertEqual(code, 0)
        command = fake_run.cmd
        self.assertEqual(command[3], "1.0.2-rc.1")
        self.assertIn("--draft", command)
        self.assertIn("--prerelease", command)
        self.assertNotIn("--generate-notes", command)
        self.assertEqual(command[command.index("--notes") + 1], "candidate")
        self.assertEqual(command[command.index("--title") + 1], "RC")

    def test_permission_failure_says_splunkbase_already_published(self):
        def fake_run(cmd, check=False, capture_output=True, text=True, env=None):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="HTTP 403: Resource not accessible by integration"
            )

        with patch.dict(os.environ, self._env(), clear=True):
            with patch("github_release.subprocess.run", fake_run):
                with patch("github_release.shutil.which", return_value="/usr/bin/gh"):
                    code = gr.main([])
        self.assertEqual(code, 1)
        summary = self.summary.read_text()
        self.assertIn("Splunkbase already accepted this package", summary)
        self.assertIn("contents: write", summary)
        self.assertNotIn(TOKEN, summary)
        self.assertEqual(self.output.read_text(), "")

    def test_missing_token_explains_the_permission(self):
        env = self._env()
        env.pop("GH_TOKEN")
        with patch.dict(os.environ, env, clear=True):
            code = gr.main([])
        self.assertEqual(code, 1)
        self.assertIn("contents: write", self.summary.read_text())

    def test_missing_gh_is_reported(self):
        with self.assertRaises(gr.ReleaseError) as caught:
            with patch("github_release.shutil.which", return_value=None):
                gr.create_release(
                    tag="v1.0.2",
                    title="TA 1.0.2",
                    target="abc",
                    package=str(self.package),
                    notes="",
                    generate_notes=True,
                    draft=False,
                    prerelease=False,
                    repo="acme/app",
                )
        self.assertIn("gh", str(caught.exception))

    def test_bad_tag_is_rejected_before_gh_runs(self):
        with self.assertRaises(gr.ReleaseError):
            gr.create_release(
                tag="-evil",
                title="t",
                target="abc",
                package=str(self.package),
                notes="n",
                generate_notes=False,
                draft=False,
                prerelease=False,
                repo="acme/app",
                run=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("gh should not run")),
            )


class WorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/splunkbase-release-action.yml").read_text()

    def test_github_release_is_opt_in(self):
        self.assertIn("create_github_release:", self.workflow)
        self.assertRegex(self.workflow, r"create_github_release:[\s\S]*?default: false")
        self.assertIn("success() && inputs.create_github_release", self.workflow)

    def test_release_job_is_after_splunkbase_validation(self):
        publish = self.workflow.index("- name: Publish to Splunkbase")
        release = self.workflow.index("- name: Create GitHub release")
        self.assertLess(publish, release)
        self.assertIn("needs: [build, splunkbase-release]", self.workflow)

    def test_scripts_come_from_the_called_workflow_commit(self):
        self.assertIn("repository: ${{ job.workflow_repository }}", self.workflow)
        self.assertIn("ref: ${{ job.workflow_sha }}", self.workflow)

    def test_outputs_and_permissions_are_declared_for_callers(self):
        for name in (
            "package_id:",
            "release_id:",
            "splunkbase_status:",
            "splunkbase_url:",
            "github_release_url:",
        ):
            self.assertIn(name, self.workflow)
        self.assertIn("contents: write", self.workflow)
        self.assertRegex(self.workflow, r"GH_TOKEN:[\s\S]*?required: false")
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


if __name__ == "__main__":
    unittest.main()
