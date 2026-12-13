"""Contract of the GitHub workflows: one daily planner, no polling, a gated fire job."""

from __future__ import annotations

import re
from typing import Any

import pytest
import yaml

from tests.conftest import REPO_ROOT

WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def load(name: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    data["on"] = data.pop(True, data.get("on"))  # YAML 1.1 reads the `on` key as True
    return data


def run_scripts(data: dict[str, Any]) -> str:
    return "\n".join(
        str(step.get("run", "")) for job in data["jobs"].values() for step in job["steps"]
    )


def test_plan_runs_once_a_day_before_the_window() -> None:
    plan = load("plan.yml")
    assert plan["on"]["schedule"] == [{"cron": "5 5 * * *"}]
    assert "workflow_dispatch" in plan["on"]
    assert plan["permissions"] == {"contents": "write", "actions": "write"}
    assert "orchestrator schedule" in run_scripts(plan)


def test_no_workflow_polls() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        data = load(path.name)
        for entry in data["on"].get("schedule", []) if isinstance(data["on"], dict) else []:
            minute, hour = entry["cron"].split()[:2]
            assert minute.isdigit(), f"{path.name}: one run per day only"
            assert hour.isdigit(), f"{path.name}: one run per day only"


def test_fire_waits_on_the_environment_without_a_runner() -> None:
    fire = load("fire.yml")
    assert set(fire["on"]) == {"workflow_dispatch"}
    assert fire["on"]["workflow_dispatch"]["inputs"]["date"]["required"] is True
    job = fire["jobs"]["fire"]
    assert job["environment"] == "factory-slot"
    assert job["concurrency"] == {"group": "factory", "cancel-in-progress": False}
    assert job["timeout-minutes"] == 5
    assert fire["permissions"] == {"contents": "write"}
    assert 'fire --date "${RUN_DATE}" --sync' in run_scripts(fire)


@pytest.mark.parametrize("name", ["plan.yml", "fire.yml"])
def test_secrets_never_reach_a_command_line(name: str) -> None:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    scripts = run_scripts(load(name))
    assert "${{" not in scripts, "pass expressions through env, never inline in scripts"
    for secret in ("FACTORY_ADMIN_TOKEN", "FACTORY_TRIGGER_TOKEN"):
        assert not re.search(rf"echo[^\n]*\${{?{secret}\}}?[^\n]*$", scripts, re.M)
        assert not re.search(rf"--\S+[ =]\"?\${{?{secret}", scripts)
    assert "set -x" not in text


def test_actions_are_pinned_to_a_commit() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        for job in load(path.name)["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step


def test_settings_match_the_workflow_names() -> None:
    settings = yaml.safe_load((REPO_ROOT / "configs" / "settings.yaml").read_text())
    assert (WORKFLOWS / settings["trigger"]["fire_workflow"]).is_file()
    assert load("fire.yml")["jobs"]["fire"]["environment"] == settings["trigger"]["environment"]
