#!/usr/bin/env python3
"""Create a GitHub release for the caller repository and attach the app package.

Invoked only after Splunkbase validation has passed. ``gh release create``
prints the release URL. The token is read from ``GH_TOKEN`` and is never
placed on the command line.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from typing import Callable, Mapping, Optional, Sequence

from splunkbase_publish import append_summary, write_outputs
from splunkbase_publish import emit_error as _emit_error


def emit_error(message: str) -> None:
    _emit_error(message, title="GitHub release")

REPO_RE = re.compile(r"^[^/\s]+/[^/\s]+$")
Run = Callable[..., subprocess.CompletedProcess]


class ReleaseError(Exception):
    def __init__(self, message: str, summary: Optional[str] = None) -> None:
        super().__init__(message)
        self.summary = summary if summary is not None else message


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def default_tag(version: str) -> str:
    return f"v{version}"


def default_title(addon_name: str, version: str) -> str:
    return f"{addon_name} {version}"


def resolve_notes(notes: str, generate: bool, addon_name: str, version: str) -> str:
    """Return notes for ``--notes``. Empty when generated notes should stand alone."""
    cleaned = notes.strip()
    if cleaned:
        return notes
    if generate:
        return ""
    return f"Release {addon_name} {version}."


def build_gh_command(
    *,
    tag: str,
    title: str,
    target: str,
    package: str,
    notes: str,
    generate_notes: bool,
    draft: bool,
    prerelease: bool,
    repo: str,
    gh: str = "gh",
) -> list[str]:
    command = [
        gh,
        "release",
        "create",
        tag,
        package,
        "--repo",
        repo,
        "--target",
        target,
        "--title",
        title,
    ]
    if draft:
        command.append("--draft")
    if prerelease:
        command.append("--prerelease")
    if generate_notes:
        command.append("--generate-notes")
    if notes:
        command.extend(["--notes", notes])
    return command


def parse_release_url(stdout: str) -> str:
    urls = [line.strip() for line in stdout.splitlines() if line.strip().startswith("https://")]
    return urls[-1] if urls else ""


def _validate_tokenish(label: str, value: str) -> str:
    value = value.strip()
    if not value or any(char.isspace() for char in value) or value.startswith("-"):
        raise ReleaseError(f"{label} is empty or not a usable git ref.")
    return value


def _permission_hint(stderr: str) -> str:
    lowered = stderr.lower()
    if (
        "resource not accessible" in lowered
        or "http 403" in lowered
        or "http 401" in lowered
        or "requires authentication" in lowered
        or "missing required scopes" in lowered
        or "contents: write" in lowered
    ):
        return (
            " The caller workflow needs `permissions: contents: write` on its "
            "GITHUB_TOKEN, or a GH_TOKEN secret with permission to create releases."
        )
    return ""


def _failure_summary(tag: str, detail: str, splunkbase_url: str) -> str:
    lines = [
        "### GitHub release failed",
        "",
        f"Splunkbase already accepted this package. Tag `{tag}` was not created by this step.",
        "Re-run the failed GitHub release job to retry the release without uploading to Splunkbase again.",
        "",
        "```",
        detail.replace("```", "'''"),
        "```",
        "",
    ]
    if splunkbase_url:
        lines.append(f"Splunkbase listing: {splunkbase_url}")
        lines.append("")
    return "\n".join(lines)


def _success_summary(
    *,
    tag: str,
    title: str,
    url: str,
    draft: bool,
    prerelease: bool,
    package_name: str,
    splunkbase_url: str,
) -> str:
    lines = [
        "### GitHub release",
        "",
        "| | |",
        "| --- | --- |",
        f"| Tag | `{tag}` |",
        f"| Title | {title} |",
        f"| URL | {url or '(created, URL not printed by gh)'} |",
        f"| Draft | {str(draft).lower()} |",
        f"| Prerelease | {str(prerelease).lower()} |",
        f"| Asset | `{package_name}` |",
    ]
    if splunkbase_url:
        lines.append(f"| Splunkbase | {splunkbase_url} |")
    lines.append("")
    return "\n".join(lines)


def create_release(
    *,
    tag: str,
    title: str,
    target: str,
    package: str,
    notes: str,
    generate_notes: bool,
    draft: bool,
    prerelease: bool,
    repo: str,
    splunkbase_url: str = "",
    run: Optional[Run] = None,
    gh: str = "gh",
    env: Optional[Mapping[str, str]] = None,
) -> str:
    tag = _validate_tokenish("Release tag", tag)
    target = _validate_tokenish("Release target", target)
    if not REPO_RE.match(repo or ""):
        raise ReleaseError(f"GITHUB_REPOSITORY {repo!r} is not an owner/name repository.")
    if not os.path.isfile(package):
        raise ReleaseError(f"Package file not found: {package}")
    if not notes and not generate_notes:
        raise ReleaseError("GitHub release notes are empty and note generation is off.")
    command = build_gh_command(
        tag=tag,
        title=title,
        target=target,
        package=package,
        notes=notes,
        generate_notes=generate_notes,
        draft=draft,
        prerelease=prerelease,
        repo=repo,
        gh=gh,
    )
    if run is None:
        if shutil.which(gh) is None:
            raise ReleaseError(
                "gh was not found. GitHub-hosted runners include it. "
                "It is required to create the GitHub release."
            )
        run = subprocess.run
    result = run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=dict(env) if env is not None else None,
    )
    stdout = result.stdout or ""
    stderr = result.stderr or ""
    if result.returncode != 0:
        detail = (stderr or stdout).strip() or f"gh exited {result.returncode}"
        detail = detail + _permission_hint(detail)
        raise ReleaseError(
            "GitHub release creation failed after Splunkbase accepted the package.\n"
            f"{detail}\n"
            "Re-run the failed GitHub release job to retry without uploading to Splunkbase again.",
            summary=_failure_summary(tag, detail, splunkbase_url),
        )
    url = parse_release_url(stdout)
    append_summary(
        _success_summary(
            tag=tag,
            title=title,
            url=url,
            draft=draft,
            prerelease=prerelease,
            package_name=os.path.basename(package),
            splunkbase_url=splunkbase_url,
        )
    )
    if url:
        print(url, flush=True)
    return url


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def main(argv: Optional[Sequence[str]] = None) -> int:
    del argv  # The workflow passes configuration through the environment, not argv.
    addon_name = _env("ADDON_NAME").strip()
    version = _env("ADDON_VERSION").strip()
    if not addon_name or not version:
        emit_error("ADDON_NAME and ADDON_VERSION must be set to create a GitHub release.")
        return 1
    tag = _env("RELEASE_TAG").strip() or default_tag(version)
    title = _env("RELEASE_NAME").strip() or default_title(addon_name, version)
    generate = parse_bool(_env("RELEASE_GENERATE_NOTES"), default=True)
    notes = resolve_notes(_env("RELEASE_NOTES"), generate, addon_name, version)
    draft = parse_bool(_env("RELEASE_DRAFT"), default=False)
    prerelease = parse_bool(_env("RELEASE_PRERELEASE"), default=False)
    target = _env("RELEASE_TARGET").strip()
    package = _env("PACKAGE_PATH").strip()
    repo = _env("GH_REPO").strip() or _env("GITHUB_REPOSITORY").strip()
    token = _env("GH_TOKEN").strip()
    if not token:
        message = (
            "GH_TOKEN is empty. The caller workflow needs permissions: contents: write, "
            "or must pass a GH_TOKEN secret that can create releases."
        )
        append_summary(_failure_summary(tag, message, _env("SPLUNKBASE_URL")))
        emit_error(message)
        return 1
    # gh reads GH_TOKEN from the environment. Do not copy it onto argv.
    try:
        url = create_release(
            tag=tag,
            title=title,
            target=target,
            package=package,
            notes=notes,
            generate_notes=generate,
            draft=draft,
            prerelease=prerelease,
            repo=repo,
            splunkbase_url=_env("SPLUNKBASE_URL"),
            env=os.environ.copy(),
        )
    except ReleaseError as exc:
        append_summary(exc.summary)
        emit_error(str(exc))
        return 1
    write_outputs({"github_release_url": url})
    return 0


if __name__ == "__main__":
    sys.exit(main())
