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

from orchestrator.config import (
    ENVIRONMENT_PATTERN,
    REPO_PATH_PATTERN,
    REPO_PATTERN,
    WORKFLOW_PATTERN,
)

#: GitHub accepts environment wait timers from 0 to 43200 minutes (30 days).
MAX_WAIT_TIMER_MINUTES = 43_200
_INPUT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")

#: Executes ``gh <args>`` and returns stdout; raises :class:`GhError` on failure.
Runner = Callable[[Sequence[str]], str]

_RUN_STATUS = re.compile(r"^[a-z_]{3,32}$")
_HTTP_STATUS = re.compile(r"HTTP (\d{3})")


class GhError(RuntimeError):
    """A ``gh`` invocation failed. ``status`` holds the HTTP status when gh reported one."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def subprocess_runner(
    binary: str = "gh", timeout: float = 60.0, token: str | None = None
) -> Runner:
    """Return a runner that executes the real ``gh`` binary (argv list, never a shell).

    ``token`` authenticates this runner only (passed as ``GH_TOKEN`` in the child environment,
    never on the command line, so it cannot leak through process listings or error messages).
    """

    def run(args: Sequence[str]) -> str:
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
        if token:
            env["GH_TOKEN"] = token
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
        payload = self.api(f"repos/{repo}/pulls?state=open&per_page=100")
        if not isinstance(payload, list):
            raise GhError(f"gh api repos/{repo}/pulls: expected a JSON array")
        branches: list[str] = []
        for item in payload:
            head = item.get("head") if isinstance(item, dict) else None
            ref = head.get("ref") if isinstance(head, dict) else None
            if isinstance(ref, str):
                branches.append(ref)
        return branches

    def set_environment_wait_timer(self, repo: str, environment: str, minutes: int) -> None:
        """Create or update ``environment`` with a wait timer (needs Administration: write)."""
        validate_repo(repo)
        if not ENVIRONMENT_PATTERN.fullmatch(environment):
            raise ValueError(f"invalid environment name: {environment!r}")
        if not 0 <= minutes <= MAX_WAIT_TIMER_MINUTES:
            raise ValueError(f"wait timer out of range: {minutes}")
        self._run(
            [
                "api",
                "--method",
                "PUT",
                f"repos/{repo}/environments/{environment}",
                "-F",
                f"wait_timer={int(minutes)}",
            ]
        )

    def dispatch_workflow(self, repo: str, workflow: str, inputs: dict[str, str]) -> None:
        """``gh workflow run`` on the default branch (needs ``actions: write``)."""
        validate_repo(repo)
        if not WORKFLOW_PATTERN.fullmatch(workflow):
            raise ValueError(f"invalid workflow file: {workflow!r}")
        args = ["workflow", "run", workflow, "--repo", repo]
        for key, value in inputs.items():
            if not _INPUT_NAME.fullmatch(key) or "\n" in value:
                raise ValueError(f"invalid workflow input: {key!r}")
            args += ["-f", f"{key}={value}"]
        self._run(args)

    def workflow_runs(
        self, repo: str, workflow: str, statuses: Sequence[str]
    ) -> list[dict[str, Any]]:
        """Runs of ``workflow`` currently in one of ``statuses`` (``queued``, ``waiting``...).

        One request per status (the API filters on a single value); needs ``actions: read``.
        """
        validate_repo(repo)
        if not WORKFLOW_PATTERN.fullmatch(workflow):
            raise ValueError(f"invalid workflow file: {workflow!r}")
        runs: list[dict[str, Any]] = []
        for status in statuses:
            if not _RUN_STATUS.fullmatch(status):
                raise ValueError(f"invalid run status: {status!r}")
            payload = self.api(
                f"repos/{repo}/actions/workflows/{workflow}/runs?status={status}&per_page=30"
            )
            items = payload.get("workflow_runs") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise GhError(f"gh api repos/{repo}/actions/workflows/{workflow}/runs: bad payload")
            runs += [item for item in items if isinstance(item, dict)]
        return runs

    def open_pull_requests(self, repo: str) -> list[dict[str, Any]]:
        """Open pull requests of ``repo`` (first 100), as returned by the REST API."""
        validate_repo(repo)
        payload = self.api(f"repos/{repo}/pulls?state=open&per_page=100")
        if not isinstance(payload, list):
            raise GhError(f"gh api repos/{repo}/pulls: expected a JSON array")
        return [item for item in payload if isinstance(item, dict)]

    def update_pull_request_body(self, repo: str, number: int, body: str) -> None:
        """Replace the description of one pull request (REST PATCH, never touches anything else)."""
        validate_repo(repo)
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ValueError(f"invalid pull request number: {number!r}")
        self._run(
            ["api", "--method", "PATCH", f"repos/{repo}/pulls/{number}", "-f", f"body={body}"]
        )

    def releases(self, repo: str, per_page: int = 3) -> list[dict[str, Any]]:
        """Latest releases of ``repo`` (newest first)."""
        validate_repo(repo)
        payload = self.api(f"repos/{repo}/releases?per_page={int(per_page)}")
        if not isinstance(payload, list):
            raise GhError(f"{repo}: unexpected releases payload")
        return [item for item in payload if isinstance(item, dict)]
