from __future__ import annotations

import inspect
import io
import json
import subprocess
import urllib.error
from collections.abc import Sequence
from datetime import date, time
from typing import Any

import pytest

from orchestrator.gh import GhClient, GhError, subprocess_runner
from orchestrator.randomizer import Slot
from orchestrator.trigger import (
    ANTHROPIC_BETA,
    ANTHROPIC_VERSION,
    MAX_TEXT_LENGTH,
    CloudTaskTrigger,
    DryRunTrigger,
    GitHubScheduler,
    TriggerError,
    admin_gh_from_env,
    github_scheduler_from_env,
    routine_from_env,
    routine_text,
    schedule_next,
)
from tests.conftest import ActionsRunner, RecordingRunner, make_settings

ROUTINE_ID = "trig_01ABCdef-23"
TOKEN = "token-for-tests-only"
FIRE_URL = f"https://api.anthropic.com/v1/claude_code/routines/{ROUTINE_ID}/fire"
SESSION_URL = "https://claude.ai/code/session_01XYZ"
SLOT = Slot(day=date(2026, 12, 11), start=time(14, 37))
REPO = "Vaahidra/ai-portfolio-factory"


class FakeResponse(io.BytesIO):
    def __init__(self, status: int = 200, body: Any = None) -> None:
        payload = (
            body
            if body is not None
            else {
                "type": "routine_fire",
                "claude_code_session_id": "session_01XYZ",
                "claude_code_session_url": SESSION_URL,
            }
        )
        super().__init__(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.status = status

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def routine(opener: Any) -> CloudTaskTrigger:
    return CloudTaskTrigger(routine_id=ROUTINE_ID, token=TOKEN, opener=opener)


class TestCloudTaskTrigger:
    def test_request_matches_the_routine_fire_contract(self) -> None:
        seen: dict[str, Any] = {}

        def opener(request: Any, timeout: float) -> FakeResponse:
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["headers"] = {key.lower(): value for key, value in request.header_items()}
            seen["body"] = json.loads(request.data)
            seen["timeout"] = timeout
            return FakeResponse()

        receipt = routine(opener).fire("daily run 2026-12-11")
        assert seen["url"] == FIRE_URL
        assert seen["method"] == "POST"
        assert seen["headers"] == {
            "authorization": f"Bearer {TOKEN}",
            "anthropic-beta": ANTHROPIC_BETA,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        assert ANTHROPIC_BETA == "experimental-cc-routine-2026-04-01"
        assert ANTHROPIC_VERSION == "2023-06-01"
        assert seen["body"] == {"text": "daily run 2026-12-11"}
        assert seen["timeout"] == 30.0
        assert receipt.fired
        assert receipt.session_id == "session_01XYZ"
        assert receipt.session_url == SESSION_URL
        assert TOKEN not in json.dumps(receipt.to_dict())

    def test_text_is_truncated(self) -> None:
        seen: dict[str, Any] = {}

        def opener(request: Any, timeout: float) -> FakeResponse:
            seen["body"] = json.loads(request.data)
            return FakeResponse()

        routine(opener).fire("x" * 5000)
        assert len(seen["body"]["text"]) == MAX_TEXT_LENGTH

    def test_http_errors_do_not_leak_the_token(self) -> None:
        def opener(request: Any, timeout: float) -> FakeResponse:
            raise urllib.error.HTTPError(FIRE_URL, 401, "unauthorized", {}, None)  # type: ignore[arg-type]

        with pytest.raises(TriggerError) as error:
            routine(opener).fire("text")
        assert "HTTP 401" in str(error.value)
        assert TOKEN not in str(error.value)

    def test_network_errors(self) -> None:
        def opener(request: Any, timeout: float) -> FakeResponse:
            raise urllib.error.URLError("name resolution failed")

        with pytest.raises(TriggerError, match="unreachable"):
            routine(opener).fire("text")

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            (FakeResponse(302), "HTTP 302"),
            (FakeResponse(200, b"<html>"), "invalid JSON"),
            (FakeResponse(200, {"type": "error"}), "routine_fire"),
            (FakeResponse(200, ["routine_fire"]), "routine_fire"),
        ],
    )
    def test_unexpected_answers(self, response: FakeResponse, message: str) -> None:
        with pytest.raises(TriggerError, match=message):
            routine(lambda request, timeout: response).fire("text")

    def test_missing_session_fields_are_tolerated(self) -> None:
        trigger = routine(lambda request, timeout: FakeResponse(200, {"type": "routine_fire"}))
        receipt = trigger.fire("text")
        assert receipt.fired
        assert receipt.session_url is None

    @pytest.mark.parametrize("routine_id", ["", "../etc", "a/b", "id with space", "x" * 129])
    def test_routine_id_is_validated(self, routine_id: str) -> None:
        with pytest.raises(TriggerError, match="FACTORY_ROUTINE_ID"):
            CloudTaskTrigger(routine_id=routine_id, token=TOKEN)

    def test_empty_token_is_refused(self) -> None:
        with pytest.raises(TriggerError, match="FACTORY_TRIGGER_TOKEN"):
            CloudTaskTrigger(routine_id=ROUTINE_ID, token="")

    def test_token_is_never_in_the_repr(self) -> None:
        assert TOKEN not in repr(CloudTaskTrigger(routine_id=ROUTINE_ID, token=TOKEN))


class TestRoutineFromEnv:
    @pytest.mark.parametrize(
        "env",
        [{}, {"FACTORY_ROUTINE_ID": ROUTINE_ID}, {"FACTORY_TRIGGER_TOKEN": TOKEN}],
    )
    def test_dry_run_when_a_secret_is_missing(self, env: dict[str, str]) -> None:
        backend = routine_from_env(env)
        assert isinstance(backend, DryRunTrigger)
        receipt = backend.fire("hello")
        assert not receipt.fired
        assert "not configured" in receipt.detail
        assert TOKEN not in receipt.detail

    def test_missing_secret_dry_run_carries_the_skip_reason(self) -> None:
        backend = routine_from_env({})
        assert isinstance(backend, DryRunTrigger)
        assert backend.code == "no_trigger_token"
        assert DryRunTrigger("dry run requested").code is None  # explicit --dry-run: no reason

    def test_cloud_trigger_with_both_secrets(self) -> None:
        backend = routine_from_env(
            {"FACTORY_ROUTINE_ID": f" {ROUTINE_ID} ", "FACTORY_TRIGGER_TOKEN": TOKEN}
        )
        assert isinstance(backend, CloudTaskTrigger)
        assert backend.url == FIRE_URL


def test_routine_text_carries_the_run_context() -> None:
    run = {
        "date": "2026-12-11",
        "repo": "Vaahidra/alpha",
        "branch": "factory/2026-12-11-add-retry-policy",
        "task": {"title": "Add retry policy"},
    }
    text = routine_text(run, "14:37", "Europe/Paris")
    for fragment in ("2026-12-11", "14:37 Europe/Paris", "Vaahidra/alpha", "Add retry policy"):
        assert fragment in text
    assert "daily_run.md" in text
    assert len(routine_text({**run, "task": {"title": "y" * 4000}}, "14:37", "UTC")) <= 1000


class TestScheduleNext:
    def scheduler(self, admin: RecordingRunner | None, actions: RecordingRunner) -> GitHubScheduler:
        return GitHubScheduler(
            repo=REPO,
            environment="factory-slot",
            workflow="fire.yml",
            actions=GhClient(actions),
            admin=GhClient(admin) if admin is not None else None,
        )

    def test_interface_keeps_the_slot_first(self) -> None:
        parameters = list(inspect.signature(schedule_next).parameters)
        assert parameters[0] == "slot"
        assert "GitHub Actions" in (inspect.getdoc(schedule_next) or "")

    def test_sets_the_wait_timer_then_dispatches(self) -> None:
        log: list[list[str]] = []
        admin, actions = RecordingRunner(log), RecordingRunner(log)
        receipt = schedule_next(SLOT, delay_minutes=187, scheduler=self.scheduler(admin, actions))
        assert receipt.dispatched
        assert receipt.wait_timer_minutes == 187
        assert receipt.warning is None
        assert log == [
            [
                "api",
                "--method",
                "PUT",
                f"repos/{REPO}/environments/factory-slot",
                "-F",
                "wait_timer=187",
            ],
            ["workflow", "run", "fire.yml", "--repo", REPO, "-f", "date=2026-12-11"],
        ]
        assert admin.calls == [log[0]]
        assert actions.calls == [log[1]]

    @pytest.mark.parametrize(("delay", "expected"), [(-5, 0), (0, 0), (99_999, 43_200)])
    def test_delay_is_clamped_to_the_github_range(self, delay: int, expected: int) -> None:
        admin, actions = RecordingRunner(), RecordingRunner()
        receipt = schedule_next(SLOT, delay_minutes=delay, scheduler=self.scheduler(admin, actions))
        assert receipt.wait_timer_minutes == expected
        assert admin.calls[0][-1] == f"wait_timer={expected}"

    def test_without_admin_token_dispatches_without_a_timer(self) -> None:
        actions = RecordingRunner()
        receipt = schedule_next(SLOT, delay_minutes=120, scheduler=self.scheduler(None, actions))
        assert receipt.dispatched
        assert receipt.wait_timer_minutes is None
        assert receipt.warning is not None
        assert "FACTORY_ADMIN_TOKEN" in receipt.warning
        assert [call[:2] for call in actions.calls] == [["workflow", "run"]]

    def test_without_admin_token_can_skip_the_day(self) -> None:
        actions = RecordingRunner()
        receipt = schedule_next(
            SLOT, delay_minutes=120, scheduler=self.scheduler(None, actions), fallback="skip"
        )
        assert not receipt.dispatched
        assert actions.calls == []
        assert "skip" in (receipt.warning or "")

    def test_failed_timer_update_never_dispatches(self) -> None:
        admin = RecordingRunner(error=GhError("gh api: HTTP 403", status=403))
        actions = RecordingRunner()
        with pytest.raises(GhError, match="403"):
            schedule_next(SLOT, delay_minutes=60, scheduler=self.scheduler(admin, actions))
        assert actions.calls == []

    def test_pending_fire_runs_lists_waiting_queued_and_pending(self) -> None:
        log: list[list[str]] = []
        actions = ActionsRunner(log, waiting=[11, 12])
        scheduler = self.scheduler(None, actions)
        assert [run["id"] for run in scheduler.pending_fire_runs()] == [11, 12]
        assert [call[1].split("status=")[1].split("&")[0] for call in log] == [
            "waiting",
            "queued",
            "pending",
        ]

    def test_admin_client_only_with_a_token(self) -> None:
        assert admin_gh_from_env({}) is None
        assert admin_gh_from_env({"FACTORY_ADMIN_TOKEN": "  "}) is None
        assert admin_gh_from_env({"FACTORY_ADMIN_TOKEN": TOKEN}) is not None

    def test_scheduler_from_env(self) -> None:
        settings = make_settings()
        without = github_scheduler_from_env(settings, {})
        assert without.admin is None
        assert without.repo == REPO
        assert (without.environment, without.workflow) == ("factory-slot", "fire.yml")
        assert github_scheduler_from_env(settings, {"FACTORY_ADMIN_TOKEN": TOKEN}).admin is not None


class TestGhCalls:
    def test_token_goes_to_the_child_environment_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        def fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen["argv"] = list(argv)
            seen["env"] = kwargs["env"]
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        GhClient(subprocess_runner(token=TOKEN)).set_environment_wait_timer(REPO, "factory-slot", 5)
        assert seen["env"]["GH_TOKEN"] == TOKEN
        assert TOKEN not in " ".join(seen["argv"])

    @pytest.mark.parametrize(
        ("environment", "minutes"),
        [("factory slot", 5), ("../admin", 5), ("factory-slot", -1), ("factory-slot", 43_201)],
    )
    def test_wait_timer_inputs_are_validated(self, environment: str, minutes: int) -> None:
        runner = RecordingRunner()
        with pytest.raises(ValueError, match=r"invalid|range"):
            GhClient(runner).set_environment_wait_timer(REPO, environment, minutes)
        assert runner.calls == []

    @pytest.mark.parametrize(
        ("workflow", "inputs"),
        [
            ("fire.sh", {"date": "2026-12-11"}),
            ("../fire.yml", {"date": "2026-12-11"}),
            ("fire.yml", {"date": "2026-12-11\nevil=1"}),
            ("fire.yml", {"da te": "2026-12-11"}),
        ],
    )
    def test_dispatch_inputs_are_validated(self, workflow: str, inputs: dict[str, str]) -> None:
        runner = RecordingRunner()
        with pytest.raises(ValueError, match="invalid"):
            GhClient(runner).dispatch_workflow(REPO, workflow, inputs)
        assert runner.calls == []
