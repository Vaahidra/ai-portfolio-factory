"""Thin, injectable wrapper around the GitHub CLI (``gh``).

The orchestrator never talks to GitHub through anything else, so tests replace the
:class:`Runner` with a fake and never touch the network.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from orchestrator.config import REPO_PATH_PATTERN, REPO_PATTERN

#: Executes ``gh <args>`` and returns stdout; raises :class:`GhError` on failure.
Runner = Callable[[Sequence[str]], str]

_HTTP_STATUS = re.compile(r"HTTP (\d{3})")


class GhError(RuntimeError):
    """A ``gh`` invocation failed. ``status`` holds the HTTP status when gh reported one."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def subprocess_runner(binary: str = "gh", timeout: float = 60.0) -> Runner:
    """Return a runner that executes the real ``gh`` binary (argv list, never a shell)."""

    def run(args: Sequence[str]) -> str:
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
        try:
            completed = subprocess.run(
                [binary, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=env,
            )
        except FileNotFoundError:
            raise GhError(f"{binary!r} not found: install the GitHub CLI") from None
        except subprocess.TimeoutExpired:
            raise GhError(f"gh {' '.join(args[:2])} timed out after {timeout:.0f}s") from None
        if completed.returncode != 0:
            stderr = completed.stderr.strip()
            match = _HTTP_STATUS.search(stderr)
            status = int(match.group(1)) if match else None
            message = stderr.splitlines()[-1] if stderr else f"exit code {completed.returncode}"
            raise GhError(f"gh {' '.join(args[:2])}: {message}", status=status)
        return completed.stdout

    return run


def validate_repo(repo: str) -> str:
    if not REPO_PATTERN.fullmatch(repo):
        raise ValueError(f"invalid repository name: {repo!r}")
    return repo


class GhClient:
    """The handful of read-only GitHub queries the orchestrator needs."""

    def __init__(self, runner: Runner | None = None) -> None:
        self._run = runner if runner is not None else subprocess_runner()

    def api(self, endpoint: str) -> Any:
        """``gh api <endpoint>`` (GET) parsed as JSON."""
        if endpoint.startswith("-"):
            raise ValueError("endpoint must not start with '-'")
        output = self._run(["api", endpoint])
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            raise GhError(f"gh api {endpoint}: response is not JSON") from None

    def file_text(self, repo: str, path: str) -> str:
        """Content of ``path`` on the default branch (``gh api repos/{repo}/contents/{path}``)."""
        validate_repo(repo)
        if not REPO_PATH_PATTERN.fullmatch(path) or ".." in path:
            raise ValueError(f"unsafe repository path: {path!r}")
        payload = self.api(f"repos/{repo}/contents/{path}")
        if not isinstance(payload, dict) or payload.get("type") != "file":
            raise GhError(f"{repo}/{path}: not a regular file")
        if payload.get("encoding") != "base64" or not isinstance(payload.get("content"), str):
            raise GhError(f"{repo}/{path}: unsupported encoding (file too large?)")
        try:
            return base64.b64decode(payload["content"]).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise GhError(f"{repo}/{path}: cannot decode content ({exc})") from None

    def open_pr_branches(self, repo: str) -> list[str]:
        """Head branch names of the open pull requests of ``repo``."""
        validate_repo(repo)
        output = self._run(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                "200",
                "--json",
                "headRefName",
            ]
        )
        try:
            items = json.loads(output or "[]")
        except json.JSONDecodeError:
            raise GhError(f"gh pr list --repo {repo}: response is not JSON") from None
        if not isinstance(items, list):
            raise GhError(f"gh pr list --repo {repo}: expected a JSON array")
        return [
            item["headRefName"]
            for item in items
            if isinstance(item, dict) and isinstance(item.get("headRefName"), str)
        ]

    def releases(self, repo: str, per_page: int = 3) -> list[dict[str, Any]]:
        """Latest releases of ``repo`` (newest first)."""
        validate_repo(repo)
        payload = self.api(f"repos/{repo}/releases?per_page={int(per_page)}")
        if not isinstance(payload, list):
            raise GhError(f"{repo}: unexpected releases payload")
        return [item for item in payload if isinstance(item, dict)]
