"""CLI contract: JSON on stdout and documented exit codes. Offline only (local roadmaps)."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
import yaml

from agents.reviewer import PR_SECTIONS
from orchestrator.cli import main, parse_now
from orchestrator.config import FactoryPaths
from orchestrator.trigger import TriggerReceipt
from tests.conftest import PARIS, REPO_ROOT, roadmap_text

SECRET = "routine-token-for-tests-only"


@pytest.fixture
def offline_root(factory_root: FactoryPaths) -> FactoryPaths:
    """Every project reads a local roadmap: the CLI never calls `gh` in these tests."""
    (factory_root.root / "fixtures").mkdir()
    (factory_root.root / "fixtures" / "ROADMAP.md").write_text(
        roadmap_text("## Phase 1", "- [x] Done", "- [ ] Ship the CLI (P1)"), encoding="utf-8"
    )
    data = yaml.safe_load(factory_root.projects_file.read_text(encoding="utf-8"))
    for project in data["projects"]:
        project["local_roadmap"] = "fixtures/ROADMAP.md"
    factory_root.projects_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    return factory_root


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_full_day_through_the_cli(
    offline_root: FactoryPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(offline_root.root)
    code, plan = run(capsys, "--root", root, "--now", "2026-12-11T07:00", "plan")
    assert code == 0
    assert plan["status"] == "ok"
    assert plan["created"] is True

    code, early = run(capsys, "--root", root, "--now", "2026-12-11T07:01", "next")
    assert code == 3
    assert early["status"] == "not_due"

    due = f"2026-12-11T{plan['time']}"
    code, ready = run(capsys, "--root", root, "--now", due, "next")
    assert code == 0
    assert ready["status"] == "ready"
    assert ready["task"]["title"] == "Ship the CLI"
    assert offline_root.brief_file.exists()

    code, status = run(capsys, "--root", root, "--now", due, "status")
    assert code == 0
    assert status["today"]["status"] == "running"

    code, recorded = run(
        capsys,
        "--root",
        root,
        "--now",
        f"2026-12-11T{plan['time']}:00+01:00",
        "record",
        "--outcome",
        "aborted",
        "--notes",
        "blocked: missing access",
    )
    assert code == 0
    assert recorded["slot_status"] == "failed"
    assert recorded["next_slot"]["date"] == "2026-12-12"


def test_schedule_dry_run_reports_the_delay(
    offline_root: FactoryPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(offline_root.root)
    code, result = run(capsys, "--root", root, "--now", "2026-12-11T07:05", "schedule", "--dry-run")
    assert code == 0
    assert result["status"] == "dry_run"
    assert result["delay_minutes"] >= 55
    assert result["expected_start"].startswith(f"2026-12-11T{result['time']}")


def test_chain_dry_run_reports_tomorrow(
    offline_root: FactoryPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(offline_root.root)
    code, result = run(capsys, "--root", root, "--now", "2026-12-11T14:10", "chain", "--dry-run")
    assert code == 0
    assert result["status"] == "dry_run"
    assert result["date"] == "2026-12-12"
    assert result["delay_minutes"] >= 17 * 60 + 50
    assert result["dispatched_at"] is None


def test_chain_without_admin_token_dispatches_nothing(
    offline_root: FactoryPaths,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FACTORY_ADMIN_TOKEN", raising=False)
    root = str(offline_root.root)
    code, result = run(capsys, "--root", root, "--now", "2026-12-11T14:10", "chain")
    assert code == 3
    assert result["status"] == "no_admin_token"


def test_clean_prs_without_admin_token_touches_nothing(
    offline_root: FactoryPaths,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FACTORY_ADMIN_TOKEN", raising=False)
    code, result = run(capsys, "--root", str(offline_root.root), "clean-prs")
    assert code == 3
    assert result["status"] == "no_admin_token"


def test_fire_without_secrets_is_a_dry_run(
    offline_root: FactoryPaths,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FACTORY_ROUTINE_ID", raising=False)
    monkeypatch.setenv("FACTORY_TRIGGER_TOKEN", SECRET)
    code = main(
        [
            "--root",
            str(offline_root.root),
            "--now",
            "2026-12-11T12:00",
            "fire",
            "--date",
            "2026-12-11",
        ]
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert code == 0
    assert result["status"] == "dry_run"
    assert "not configured" in result["receipt"]["detail"]
    assert SECRET not in captured.out + captured.err


def test_fire_with_a_malformed_routine_id_never_prints_the_token(
    offline_root: FactoryPaths,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FACTORY_ROUTINE_ID", "../../admin")
    monkeypatch.setenv("FACTORY_TRIGGER_TOKEN", SECRET)
    code = main(["--root", str(offline_root.root), "fire", "--date", "2026-12-11"])
    captured = capsys.readouterr()
    assert code == 1
    assert json.loads(captured.out)["status"] == "error"
    assert SECRET not in captured.out + captured.err


def test_fire_then_the_session_claims_through_the_cli(
    offline_root: FactoryPaths,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    class Routine:
        name = "fake_routine"

        def fire(self, text: str) -> TriggerReceipt:
            sent.append(text)
            return TriggerReceipt(self.name, True, 200, "session_01", "https://claude.ai/code/s")

    monkeypatch.setattr("orchestrator.cli.routine_from_env", lambda: Routine())
    root = str(offline_root.root)
    code, fired = run(
        capsys, "--root", root, "--now", "2026-12-11T12:00", "fire", "--date", "2026-12-11"
    )
    assert code == 0
    assert fired["status"] == "fired"
    assert "Ship the CLI" in sent[0]
    code, claimed = run(capsys, "--root", root, "--now", "2026-12-11T12:02", "next")
    assert code == 0
    assert claimed["status"] == "ready"
    assert claimed["run_id"] == fired["run_id"]
    code, again = run(
        capsys, "--root", root, "--now", "2026-12-11T12:03", "fire", "--date", "2026-12-11"
    )
    assert code == 3
    assert again["status"] == "already_running"
    assert len(sent) == 1


def test_fire_rejects_a_malformed_date(
    offline_root: FactoryPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--root", str(offline_root.root), "fire", "--date", "tomorrow; rm -rf /"])
    assert exit_info.value.code == 2


def test_record_without_run_is_a_usage_error(
    offline_root: FactoryPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = run(capsys, "--root", str(offline_root.root), "record", "--outcome", "success")
    assert code == 1
    assert result["status"] == "error"
    assert "--project" in result["error"]


def test_invalid_configuration_is_reported_as_json(
    factory_root: FactoryPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    factory_root.settings_file.write_text("mode: gpt\n", encoding="utf-8")
    code, result = run(capsys, "--root", str(factory_root.root), "status")
    assert code == 1
    assert result["status"] == "error"


def test_lint_pr(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    good = tmp_path / "good.md"
    good.write_text("\n\n".join(f"## {s}\n\nContent." for s in PR_SECTIONS), encoding="utf-8")
    assert run(capsys, "lint-pr", str(good)) == (0, {"status": "ok", "problems": []})
    bad = tmp_path / "bad.md"
    bad.write_text("## What was implemented?\n\nStuff\n\nCo-Authored-By: Bot <x@y.z>\n")
    code, result = run(capsys, "lint-pr", str(bad))
    assert code == 1
    assert result["status"] == "invalid"
    assert len(result["problems"]) >= 2


def test_parse_now_defaults_to_the_factory_timezone() -> None:
    assert parse_now("2026-12-11T10:00", PARIS).utcoffset() is not None
    assert parse_now("2026-12-11T10:00+00:00", PARIS).hour == 10
    assert parse_now(None, PARIS).tzinfo is PARIS


def test_module_entry_point() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "orchestrator", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    commands = (
        "plan",
        "next",
        "record",
        "watch",
        "status",
        "schedule",
        "chain",
        "clean-prs",
        "fire",
        "sync",
        "lint-pr",
    )
    for command in commands:
        assert command in completed.stdout
