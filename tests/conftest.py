"""Shared fixtures: an isolated factory root, settings builders and a fake ``gh``."""

from __future__ import annotations

import base64
import copy
import json
import shutil
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

from orchestrator.config import FactoryPaths, Settings, parse_settings
from orchestrator.gh import GhClient, GhError

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
PARIS = ZoneInfo("Europe/Paris")


def paris(text: str) -> datetime:
    """``paris("2026-12-11 14:30")`` -> aware datetime in Europe/Paris."""
    return datetime.fromisoformat(text).replace(tzinfo=PARIS)


def raw_settings() -> dict[str, Any]:
    data = yaml.safe_load((REPO_ROOT / "configs" / "settings.yaml").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def make_settings(env: dict[str, str] | None = None, **overrides: Any) -> Settings:
    return parse_settings(_deep_merge(raw_settings(), overrides), env or {})


class FakeGh:
    """Stands in for the ``gh`` binary: answers the few commands the orchestrator uses."""

    def __init__(self) -> None:
        self.files: dict[tuple[str, str], str] = {}
        self.prs: dict[str, list[str]] = {}
        self.releases: dict[str, list[dict[str, Any]]] = {}
        self.failures: dict[str, GhError] = {}
        self.calls: list[list[str]] = []

    def add_roadmap(self, repo: str, text: str, path: str = "ROADMAP.md") -> None:
        self.files[(repo, path)] = text

    def __call__(self, args: Sequence[str]) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] != "api":
            raise GhError(f"unsupported fake command: {argv}")
        endpoint = argv[1]
        if endpoint in self.failures:
            raise self.failures[endpoint]
        parts = endpoint.split("?")[0].split("/")
        repo = f"{parts[1]}/{parts[2]}"
        if parts[3] == "contents":
            path = "/".join(parts[4:])
            if (repo, path) not in self.files:
                raise GhError("gh api: Not Found (HTTP 404)", status=404)
            content = base64.b64encode(self.files[(repo, path)].encode()).decode()
            return json.dumps({"type": "file", "encoding": "base64", "content": content})
        if parts[3] == "pulls":
            if repo in self.failures:
                raise self.failures[repo]
            return json.dumps([{"head": {"ref": name}} for name in self.prs.get(repo, [])])
        if parts[3] == "releases":
            if repo not in self.releases:
                raise GhError("gh api: Not Found (HTTP 404)", status=404)
            return json.dumps(self.releases[repo])
        raise GhError(f"unsupported fake endpoint: {endpoint}")


class RecordingRunner:
    """A ``gh`` runner that records argv lists (optionally into a shared log) and can fail."""

    def __init__(self, log: list[list[str]] | None = None, *, error: GhError | None = None) -> None:
        self.calls: list[list[str]] = []
        self.log = log
        self.error = error

    def __call__(self, args: Sequence[str]) -> str:
        argv = list(args)
        self.calls.append(argv)
        if self.log is not None:
            self.log.append(argv)
        if self.error is not None:
            raise self.error
        return ""


class ActionsRunner(RecordingRunner):
    """Recording runner for the Actions client: lists fire runs (none unless ``waiting``)."""

    def __init__(
        self,
        log: list[list[str]] | None = None,
        *,
        error: GhError | None = None,
        waiting: Sequence[int] = (),
    ) -> None:
        super().__init__(log, error=error)
        self.runs_by_status: dict[str, list[dict[str, Any]]] = {
            "waiting": [{"id": run_id, "status": "waiting"} for run_id in waiting]
        }

    def __call__(self, args: Sequence[str]) -> str:
        super().__call__(args)
        argv = list(args)
        if argv[0] == "api" and "/actions/workflows/" in argv[1]:
            status = argv[1].split("status=")[1].split("&")[0]
            return json.dumps({"workflow_runs": self.runs_by_status.get(status, [])})
        return ""

    @property
    def dispatches(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["workflow", "run"]]


@pytest.fixture
def fake_gh() -> FakeGh:
    return FakeGh()


@pytest.fixture
def gh_client(fake_gh: FakeGh) -> GhClient:
    return GhClient(runner=fake_gh)


@pytest.fixture
def factory_root(tmp_path: Path) -> FactoryPaths:
    """A throwaway copy of the factory (configs, prompts, hooks) with empty state."""
    root = tmp_path / "factory"
    for folder in ("configs", "prompts", "scripts"):
        shutil.copytree(REPO_ROOT / folder, root / folder)
    (root / "state").mkdir()
    (root / "logs").mkdir()
    return FactoryPaths(root)


@pytest.fixture
def write_settings(factory_root: FactoryPaths) -> Callable[..., None]:
    """Rewrite ``configs/settings.yaml`` of the throwaway factory with overrides."""

    def write(**overrides: Any) -> None:
        data = _deep_merge(raw_settings(), overrides)
        factory_root.settings_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    return write


def roadmap_text(*lines: str) -> str:
    return "\n".join(lines) + "\n"
