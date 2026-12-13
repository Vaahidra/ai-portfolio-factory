from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Any

import pytest

from orchestrator.config import (
    ConfigError,
    FactoryPaths,
    kill_switch_engaged,
    load_projects,
    load_settings,
    parse_projects,
)
from tests.conftest import REPO_ROOT, make_settings


def test_repository_configs_are_valid() -> None:
    paths = FactoryPaths(REPO_ROOT)
    settings = load_settings(paths, env={})
    projects = load_projects(paths)
    assert settings.enabled
    assert settings.mode == "claude_code_session"
    assert settings.model == "claude-sonnet-5-5"
    assert settings.timezone == "Europe/Paris"
    assert (settings.window.start, settings.window.end) == (time(8, 0), time(18, 0))
    assert settings.budget.api_daily_eur == 0
    assert settings.budget.api_monthly_eur == 0
    assert settings.max_runtime_minutes == 45
    assert settings.max_runs_per_day == 1
    assert settings.github.state_branch == "state"
    assert settings.trigger.environment == "factory-slot"
    assert settings.trigger.fire_workflow == "fire.yml"
    assert settings.trigger.fallback == "dispatch"
    assert len(settings.watch.repos) == 12
    assert [p.name for p in projects] == [
        "agentic-workflow-engine",
        "advanced-rag-engine",
        "secure-agent",
        "llm-evaluation-benchmark",
        "foundation-models-chemistry",
        "ai-engineering-lab",
    ]
    assert all(p.repo == f"Vaahidra/{p.name}" and 1 <= p.priority <= 5 for p in projects)


def test_unquoted_yaml_times_are_accepted() -> None:
    # YAML 1.1 reads an unquoted 18:00 as the sexagesimal integer 1080 (= minutes).
    settings = make_settings(window={"start": "08:00", "end": 1080})
    assert settings.window.end == time(18, 0)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"window": {"start": "18:00", "end": "08:00"}}, "start must be earlier"),
        ({"window": {"start": "8h", "end": "18:00"}}, "expected a time"),
        ({"mode": "openai"}, "settings.mode"),
        ({"timezone": "Mars/Olympus"}, "unknown time zone"),
        ({"budget": {"api_daily_eur": -1}}, "must be >= 0"),
        ({"budget": {"api_daily_euro": 5}}, "unknown key"),
        ({"max_runtime_minutes": 0}, "max_runtime_minutes"),
        ({"enabled": "yes"}, "expected true or false"),
        ({"github": {"factory_repo": "not a repo"}}, "owner/name"),
        ({"github": {"factory_repo": "Vaahidra/x", "state_branch": "main"}}, "refusing"),
        ({"watch": {"repos": ["ok/repo", "--bad"]}}, "owner/name"),
        ({"trigger": {"environment": "../prod"}}, "invalid name"),
        ({"trigger": {"fire_workflow": "fire.sh"}}, "file name"),
        ({"trigger": {"fallback": "retry"}}, "dispatch, skip"),
        ({"trigger": {"retrigger_after_minutes": 60}}, "unknown key"),
        ({"unexpected": 1}, "unknown key"),
    ],
)
def test_invalid_settings_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        make_settings(**overrides)


def test_kill_switch_environment_can_only_disable() -> None:
    assert kill_switch_engaged({"FACTORY_ENABLED": "false"})
    assert kill_switch_engaged({"FACTORY_ENABLED": " OFF "})
    assert not kill_switch_engaged({"FACTORY_ENABLED": ""})
    assert not kill_switch_engaged({"FACTORY_ENABLED": "true"})
    assert not make_settings(env={"FACTORY_ENABLED": "0"}).enabled
    assert not make_settings(enabled=False, env={"FACTORY_ENABLED": "true"}).enabled


def project(**overrides: Any) -> dict[str, Any]:
    return {"name": "demo", "repo": "Vaahidra/demo", "priority": 2, "themes": ["x"], **overrides}


@pytest.mark.parametrize(
    ("item", "message"),
    [
        (project(priority=6), "priority"),
        (project(name="Not Kebab"), "kebab-case"),
        (project(repo="demo"), "owner/name"),
        (project(roadmap="../../etc/passwd"), "safe repository path"),
        (project(colour="blue"), "unknown key"),
    ],
)
def test_invalid_projects_are_rejected(item: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_projects({"projects": [item]})


def test_duplicate_projects_are_rejected() -> None:
    with pytest.raises(ConfigError, match="duplicate"):
        parse_projects({"projects": [project(), project()]})


def test_local_roadmap_is_resolved_against_the_root(tmp_path: Path) -> None:
    (parsed,) = parse_projects({"projects": [project(local_roadmap="fx/R.md")]}, tmp_path)
    assert parsed.local_roadmap == tmp_path / "fx" / "R.md"


def test_missing_and_malformed_files(tmp_path: Path) -> None:
    paths = FactoryPaths(tmp_path)
    with pytest.raises(ConfigError, match="not found"):
        load_settings(paths)
    paths.configs_dir.mkdir()
    paths.settings_file.write_text("enabled: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_settings(paths)


def test_paths_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_HOME", raising=False)
    assert FactoryPaths.discover().root == REPO_ROOT
    monkeypatch.setenv("FACTORY_HOME", str(tmp_path))
    assert FactoryPaths.discover().root == tmp_path.resolve()
    assert FactoryPaths.discover(REPO_ROOT).root == REPO_ROOT
