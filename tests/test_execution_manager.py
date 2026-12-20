"""End-to-end behaviour of the orchestrator with a fake GitHub and a throwaway factory root."""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from agents.providers import Completion, ProviderUnavailableError
from orchestrator.budget import BudgetGuard, Ledger, RunLock
from orchestrator.config import FactoryPaths, Project, Settings
from orchestrator.execution_manager import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_STOP,
    ExecutionManager,
    UsageError,
)
from orchestrator.gh import GhClient, GhError
from orchestrator.randomizer import Slot
from orchestrator.storage import read_json, read_json_list, read_jsonl
from orchestrator.trigger import (
    DryRunTrigger,
    GitHubScheduler,
    TriggerError,
    TriggerReceipt,
    routine_from_env,
)
from tests.conftest import (
    PARIS,
    ActionsRunner,
    FakeGh,
    RecordingRunner,
    make_settings,
    paris,
    roadmap_text,
)

PROJECTS = (
    Project("alpha", "Vaahidra/alpha", 1, ("agents", "orchestration")),
    Project("beta", "Vaahidra/beta", 2, ("rag",)),
)

ALPHA_ROADMAP = roadmap_text(
    "# Roadmap",
    "## Phase 1: Core",
    "- [x] Bootstrap",
    "- [ ] Add retry policy (P1)",
    "- [ ] Add tracing",
)
BETA_ROADMAP = roadmap_text("## Phase 1", "- [ ] Hybrid retrieval", "- [x] Chunking")

ManagerFactory = Callable[..., ExecutionManager]


@pytest.fixture
def gh(fake_gh: FakeGh) -> FakeGh:
    fake_gh.add_roadmap("Vaahidra/alpha", ALPHA_ROADMAP)
    fake_gh.add_roadmap("Vaahidra/beta", BETA_ROADMAP)
    return fake_gh


@pytest.fixture
def make_manager(factory_root: FactoryPaths, gh: FakeGh) -> ManagerFactory:
    def build(settings: Settings | None = None, **kwargs: Any) -> ExecutionManager:
        return ExecutionManager(
            factory_root,
            settings or make_settings(),
            kwargs.pop("projects", PROJECTS),
            gh=GhClient(gh),
            rng=random.Random(42),
            **kwargs,
        )

    return build


def slot_time(manager: ExecutionManager, day: str = "2026-12-11") -> datetime:
    """A moment one minute after the (seeded) slot of ``day``."""
    decision = manager.scheduler.plan(paris(f"{day} 06:00"))
    return decision.slot.at(PARIS) + timedelta(minutes=1)


class TestNext:
    def test_ready_run_writes_brief_state_and_lock(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager()
        now = slot_time(manager)
        result = manager.next(now)
        assert result.status == "ready"
        assert result.exit_code == EXIT_OK
        payload = result.to_dict()
        assert payload["project"] == "alpha"  # priority 1, never worked
        assert payload["task"]["title"] == "Add retry policy"
        assert payload["branch"] == "factory/2026-12-11-add-retry-policy"
        assert payload["deadline"] == (now + timedelta(minutes=45)).astimezone(PARIS).isoformat()

        brief = factory_root.brief_file.read_text(encoding="utf-8")
        assert "| Task | Add retry policy |" in brief
        assert "### Role: researcher" in brief
        assert "### Role: reviewer" in brief
        assert 'git clone --depth 50 "https://github.com/Vaahidra/alpha.git"' in brief
        assert "gh repo clone Vaahidra/alpha" not in brief
        assert "{{" not in brief

        assert read_json(factory_root.current_run_file, None)["project"] == "alpha"
        slot = manager.scheduler.get(date(2026, 12, 11))
        assert slot is not None
        assert slot.status == "running"
        assert slot.project == "alpha"
        lease = manager.lock.active(now)
        assert lease is not None
        assert lease.run_id == payload["run_id"]

    def test_second_call_resumes_the_same_run(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        first = manager.next(now)
        again = manager.next(now + timedelta(minutes=3))
        assert again.status == "resumed"
        assert again.exit_code == EXIT_OK
        assert again.to_dict()["run_id"] == first.to_dict()["run_id"]

    def test_not_due_before_the_slot_unless_forced(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        early = slot_time(manager) - timedelta(minutes=30)
        result = manager.next(early)
        assert result.status == "not_due"
        assert result.exit_code == EXIT_STOP
        assert manager.next(early, force=True).status == "ready"

    def test_kill_switch_changes_nothing(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths, gh: FakeGh
    ) -> None:
        manager = make_manager(make_settings(enabled=False))
        result = manager.next(paris("2026-12-11 12:00"))
        assert result.status == "disabled"
        assert result.exit_code == EXIT_STOP
        assert gh.calls == []
        assert not factory_root.schedule_file.exists()
        assert not factory_root.brief_file.exists()

    def test_api_mode_is_refused_at_zero_budget(
        self, make_manager: ManagerFactory, gh: FakeGh
    ) -> None:
        manager = make_manager(make_settings(mode="anthropic_api"))
        result = manager.next(paris("2026-12-11 12:00"), force=True)
        assert result.status == "refused"
        assert result.exit_code == EXIT_REFUSED
        assert result.to_dict()["code"] == "api_budget_zero"
        assert gh.calls == []

    def test_funded_api_mode_still_cannot_open_pull_requests(
        self, make_manager: ManagerFactory
    ) -> None:
        settings = make_settings(
            mode="anthropic_api",
            budget={
                "api_daily_eur": 1,
                "api_monthly_eur": 5,
                "eur_per_mtok_in": 3,
                "eur_per_mtok_out": 15,
            },
        )
        result = make_manager(settings).next(paris("2026-12-11 12:00"), force=True)
        assert result.status == "refused"
        assert result.to_dict()["code"] == "mode_unsupported"

    def test_no_task_is_recorded_as_a_skipped_day(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths, gh: FakeGh
    ) -> None:
        gh.files.clear()  # neither repository has a roadmap
        manager = make_manager()
        now = slot_time(manager)
        result = manager.next(now)
        assert result.status == "no_task"
        assert result.exit_code == EXIT_STOP
        reasons = dict(result.to_dict()["skipped"])
        assert "not found" in reasons["alpha"]
        slot = manager.scheduler.get(date(2026, 12, 11))
        assert slot is not None
        assert slot.status == "skipped"
        assert read_jsonl(factory_root.ledger_file)[0]["outcome"] == "skipped"
        assert manager.lock.active(now) is None

    def test_open_pull_request_moves_to_the_next_task(
        self, make_manager: ManagerFactory, gh: FakeGh
    ) -> None:
        gh.prs["Vaahidra/alpha"] = ["factory/2026-12-10-add-retry-policy"]
        manager = make_manager()
        result = manager.next(slot_time(manager)).to_dict()
        assert result["project"] == "alpha"
        assert result["task"]["title"] == "Add tracing"

    def test_project_without_available_task_is_skipped(
        self, make_manager: ManagerFactory, gh: FakeGh
    ) -> None:
        gh.prs["Vaahidra/alpha"] = ["factory/x-add-retry-policy", "factory/y-add-tracing"]
        manager = make_manager()
        result = manager.next(slot_time(manager)).to_dict()
        assert result["project"] == "beta"
        assert ["alpha", "every open task already has an open pull request"] in result["skipped"]

    def test_run_started_elsewhere_is_not_duplicated(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.scheduler.update(now.date(), now, status="running", run_id="other-session")
        result = manager.next(now)
        assert result.status == "already_running"
        assert result.exit_code == EXIT_STOP

    def test_lock_held_by_another_run(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.lock.acquire("someone-else", now)
        result = manager.next(now)
        assert result.status == "locked"
        assert result.exit_code == EXIT_REFUSED

    def test_daily_quota(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.next(now)
        manager.record(now + timedelta(minutes=30), "success")
        result = manager.next(now + timedelta(minutes=40), force=True)
        assert result.status in {"already_done", "limit_reached"}
        assert result.exit_code == EXIT_STOP


class TestRecord:
    def test_success_updates_ledger_history_schedule_and_lock(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager()
        start = slot_time(manager)
        manager.next(start)
        result = manager.record(
            start + timedelta(minutes=50),
            "success",
            pr_url="https://github.com/Vaahidra/alpha/pull/7",
        )
        payload = result.to_dict()
        assert result.status == "recorded"
        assert payload["duration_s"] == 3000.0
        assert payload["overran"] is True
        assert payload["lock_released"] is True
        assert payload["next_slot"]["date"] == "2026-12-12"

        ledger = read_jsonl(factory_root.ledger_file)
        assert ledger[-1]["outcome"] == "success"
        assert ledger[-1]["est_cost_eur"] == 0.0
        history = read_json_list(factory_root.history_file)
        assert history[-1]["project"] == "alpha"
        assert history[-1]["pr_url"].endswith("/pull/7")
        slot = manager.scheduler.get(date(2026, 12, 11))
        assert slot is not None
        assert slot.status == "done"
        assert not factory_root.current_run_file.exists()
        assert manager.lock.active(start) is None

    @pytest.mark.parametrize(("outcome", "status"), [("failed", "failed"), ("aborted", "failed")])
    def test_failures_mark_the_slot_failed(
        self, make_manager: ManagerFactory, outcome: str, status: str
    ) -> None:
        manager = make_manager()
        start = slot_time(manager)
        manager.next(start)
        manager.record(start + timedelta(minutes=10), outcome, notes="quality gate failed")
        slot = manager.scheduler.get(date(2026, 12, 11))
        assert slot is not None
        assert slot.status == status
        assert slot.note == "quality gate failed"

    def test_record_without_a_run_needs_a_project(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        with pytest.raises(UsageError, match="--project"):
            manager.record(paris("2026-12-11 12:00"), "success")
        result = manager.record(paris("2026-12-11 12:00"), "success", project="beta")
        assert result.to_dict()["project"] == "beta"

    def test_input_validation(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = paris("2026-12-11 12:00")
        with pytest.raises(UsageError, match="outcome"):
            manager.record(now, "maybe")
        with pytest.raises(UsageError, match="pr-url"):
            manager.record(now, "success", project="beta", pr_url="http://evil.example/pr")
        with pytest.raises(UsageError, match="unknown project"):
            manager.record(now, "success", project="gamma")
        with pytest.raises(UsageError, match="tokens-in"):
            manager.record(now, "success", project="beta", tokens_in=-1)

    def test_anti_repeat_across_days(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        day_one = slot_time(manager, "2026-12-11")
        assert manager.next(day_one).to_dict()["project"] == "alpha"
        manager.record(day_one + timedelta(minutes=20), "success")
        day_two = slot_time(manager, "2026-12-12")
        assert manager.next(day_two).to_dict()["project"] == "beta"


class TestResearchProviders:
    def test_notes_from_a_text_only_provider(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        factory_root.watch_md_file.write_text("| qdrant/qdrant | v1.9.0 |\n", encoding="utf-8")
        prompts: list[str] = []

        class FakeOllama:
            name = "ollama"
            metered = False
            supports_tools = False

            def complete(self, prompt: str, *, max_tokens: int = 1024) -> Completion:
                prompts.append(prompt)
                return Completion(provider="ollama", text="- qdrant/qdrant v1.9.0: relevant")

        def factory(name: str, settings: Settings, guard: BudgetGuard, day: date) -> Any:
            if name == "ollama":
                return FakeOllama()
            from agents.providers import build_provider

            return build_provider(name, settings, guard, day)

        manager = make_manager(make_settings(research_provider="ollama"), provider_factory=factory)
        manager.next(slot_time(manager))
        brief = factory_root.brief_file.read_text(encoding="utf-8")
        assert "## Research notes (ollama, verify before use)" in brief
        assert "qdrant/qdrant v1.9.0: relevant" in brief
        assert "Add retry policy" in prompts[0]

    def test_unavailable_provider_never_blocks_the_run(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        factory_root.watch_md_file.write_text("digest\n", encoding="utf-8")

        class DownOllama:
            name = "ollama"
            metered = False
            supports_tools = False

            def complete(self, prompt: str, *, max_tokens: int = 1024) -> Completion:
                raise ProviderUnavailableError("connection refused")

        def factory(name: str, settings: Settings, guard: BudgetGuard, day: date) -> Any:
            from agents.providers import build_provider

            return DownOllama() if name == "ollama" else build_provider(name, settings, guard, day)

        manager = make_manager(make_settings(research_provider="ollama"), provider_factory=factory)
        assert manager.next(slot_time(manager)).status == "ready"
        assert "skipped: connection refused" in factory_root.brief_file.read_text(encoding="utf-8")


class TestWatchAndStatus:
    def test_watch_writes_digest_then_skips_while_fresh(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths, gh: FakeGh
    ) -> None:
        gh.releases["anthropics/claude-code"] = [
            {"tag_name": "v2.0.0", "published_at": "2026-12-10T08:00:00Z", "body": "Big release"}
        ]
        manager = make_manager()
        now = paris("2026-12-11 07:00")
        result = manager.watch(now, max_age_hours=12)
        assert result.status == "ok"
        assert len(result.to_dict()["errors"]) == len(manager.settings.watch.repos) - 1
        digest = factory_root.watch_md_file.read_text(encoding="utf-8")
        assert "v2.0.0 (new)" in digest
        assert len(digest.splitlines()) <= 40
        calls = len(gh.calls)
        assert manager.watch(now + timedelta(hours=2), max_age_hours=12).status == "fresh"
        assert len(gh.calls) == calls

    def test_watch_without_any_reachable_repo_keeps_previous_files(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        result = make_manager().watch(paris("2026-12-11 07:00"))
        assert result.status == "unavailable"
        assert not factory_root.watch_md_file.exists()

    def test_status(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.next(now)
        payload = manager.status(now).to_dict()
        assert payload["enabled"] is True
        assert payload["mode"] == "claude_code_session"
        assert payload["today"]["status"] == "running"
        assert payload["lock"]["run_id"] == payload["current_run"]["run_id"]
        assert payload["api_spent_month_eur"] == 0.0


SESSION_URL = "https://claude.ai/code/session_01XYZ"
FACTORY_REPO = "Vaahidra/ai-portfolio-factory"
TODAY = date(2026, 12, 11)


class FakeRoutine:
    """Stands in for the routine endpoint: records the context text it receives."""

    name = "fake_routine"

    def __init__(self, error: Exception | None = None) -> None:
        self.texts: list[str] = []
        self.error = error

    def fire(self, text: str) -> TriggerReceipt:
        self.texts.append(text)
        if self.error:
            raise self.error
        return TriggerReceipt(
            self.name,
            fired=True,
            status_code=200,
            session_id="session_01XYZ",
            session_url=SESSION_URL,
        )


def github(admin: RecordingRunner | None, actions: ActionsRunner | None = None) -> GitHubScheduler:
    return GitHubScheduler(
        repo=FACTORY_REPO,
        environment="factory-slot",
        workflow="fire.yml",
        actions=GhClient(actions or ActionsRunner()),
        admin=GhClient(admin) if admin is not None else None,
    )


def today_slot(manager: ExecutionManager) -> Slot:
    slot = manager.scheduler.get(TODAY)
    assert slot is not None
    return slot


class TestSchedule:
    def test_dry_run_reports_the_delay_and_calls_nothing(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        now = paris("2026-12-11 07:05")
        result = manager.schedule(now, dry_run=True)
        payload = result.to_dict()
        slot = today_slot(manager)
        expected = math.ceil((slot.at(PARIS) - now).total_seconds() / 60)
        assert result.status == "dry_run"
        assert payload["delay_minutes"] == expected
        assert payload["expected_start"] == slot.at(PARIS).isoformat(timespec="minutes")
        assert slot.dispatched_at is None

    def test_sets_the_timer_then_dispatches_fire(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        admin, actions = ActionsRunner(), ActionsRunner()
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(admin, actions))
        assert result.status == "scheduled"
        assert result.exit_code == EXIT_OK
        delay = result.to_dict()["delay_minutes"]
        assert 55 <= delay <= 655  # 08:00-18:00 seen from 07:05
        assert admin.calls[0][-1] == f"wait_timer={delay}"
        assert actions.dispatches == [
            ["workflow", "run", "fire.yml", "--repo", FACTORY_REPO, "-f", "date=2026-12-11"]
        ]
        slot = today_slot(manager)
        assert slot.dispatched_at is not None
        assert slot.wait_timer_minutes == delay
        assert slot.status == "planned"

    def test_planning_after_the_window_fires_without_delay(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        admin = RecordingRunner()
        result = manager.schedule(paris("2026-12-11 19:30"), github=github(admin))
        payload = result.to_dict()
        assert result.status == "scheduled"
        assert payload["catch_up"] is True
        assert payload["delay_minutes"] == 0
        assert admin.calls[0][-1] == "wait_timer=0"

    def test_a_finished_day_is_not_dispatched(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.scheduler.update(TODAY, now, status="done")
        admin, actions = ActionsRunner(), ActionsRunner()
        result = manager.schedule(now, github=github(admin, actions))
        assert result.status == "already_done"
        assert result.exit_code == EXIT_STOP
        assert admin.calls == actions.calls == []

    def test_fallback_skip_without_admin_token(self, make_manager: ManagerFactory) -> None:
        manager = make_manager(make_settings(trigger={"fallback": "skip"}))
        actions = ActionsRunner()
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(None, actions))
        assert result.status == "not_dispatched"
        assert result.exit_code == EXIT_STOP
        assert actions.dispatches == []
        assert "FACTORY_ADMIN_TOKEN" in (today_slot(manager).note or "")

    def test_fallback_dispatch_without_admin_token(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        actions = ActionsRunner()
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(None, actions))
        payload = result.to_dict()
        assert result.status == "scheduled"
        assert payload["wait_timer_minutes"] is None
        assert "FACTORY_ADMIN_TOKEN" in payload["warning"]
        assert "expected_start" not in payload
        assert len(actions.dispatches) == 1

    def test_github_failure_is_reported_without_dispatch(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        admin = RecordingRunner(error=GhError("gh api: HTTP 403", status=403))
        actions = ActionsRunner()
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(admin, actions))
        assert result.status == "error"
        assert result.exit_code == EXIT_ERROR
        assert actions.dispatches == []
        assert "403" in (today_slot(manager).error or "")

    def test_kill_switch_draws_nothing(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager(make_settings(enabled=False))
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(RecordingRunner()))
        assert result.status == "disabled"
        assert not factory_root.schedule_file.exists()

    def test_closes_yesterdays_unrecorded_run(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        yesterday = paris("2026-12-10 14:00")
        manager.scheduler.plan(paris("2026-12-10 07:00"))
        manager.scheduler.update(yesterday.date(), yesterday, status="running", run_id="r1")
        result = manager.schedule(paris("2026-12-11 07:05"), dry_run=True)
        assert result.to_dict()["closed_stale_runs"] == ["2026-12-10"]
        closed = manager.scheduler.get(yesterday.date())
        assert closed is not None
        assert closed.status == "failed"

    def test_second_dispatch_is_refused_unless_forced(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        manager.schedule(paris("2026-12-11 07:05"), github=github(RecordingRunner()))
        admin, actions = RecordingRunner(), ActionsRunner()
        again = manager.schedule(paris("2026-12-11 07:30"), github=github(admin, actions))
        assert again.status == "already_dispatched"
        assert again.exit_code == EXIT_STOP
        assert admin.calls == actions.calls == []
        forced = manager.schedule(
            paris("2026-12-11 07:30"), github=github(admin, actions), force=True
        )
        assert forced.status == "scheduled"
        assert len(actions.dispatches) == 1

    def test_a_waiting_fire_run_blocks_the_dispatch_and_the_timer(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        admin, actions = RecordingRunner(), ActionsRunner(waiting=[4242])
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(admin, actions))
        assert result.status == "fire_pending"
        assert result.exit_code == EXIT_STOP
        assert result.to_dict()["pending_runs"] == [4242]
        assert admin.calls == []
        assert actions.dispatches == []
        assert today_slot(manager).dispatched_at is None

    def test_listing_failure_never_dispatches(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        admin = RecordingRunner()
        actions = ActionsRunner(error=GhError("gh api: HTTP 403", status=403))
        result = manager.schedule(paris("2026-12-11 07:05"), github=github(admin, actions))
        assert result.status == "error"
        assert admin.calls == []

    def test_skips_past_days_whose_slot_never_fired(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        manager.scheduler.plan(paris("2026-12-09 07:00"))
        manager.scheduler.plan(paris("2026-12-10 07:00"))
        manager.scheduler.update(
            date(2026, 12, 10), paris("2026-12-10 12:00"), note="no_trigger_token"
        )
        result = manager.schedule(paris("2026-12-11 07:05"), dry_run=True)
        assert result.to_dict()["skipped_missed_slots"] == ["2026-12-09", "2026-12-10"]
        reasons = {}
        for day in ("2026-12-09", "2026-12-10"):
            slot = manager.scheduler.get(date.fromisoformat(day))
            assert slot is not None
            assert slot.status == "skipped"
            reasons[day] = slot.note
        assert reasons == {
            "2026-12-09": "slot_passed_without_fire",
            "2026-12-10": "no_trigger_token",
        }
        today = manager.scheduler.get(TODAY)
        assert today is not None
        assert today.status == "planned"


TOMORROW = date(2026, 12, 12)


def tomorrow_slot(manager: ExecutionManager) -> Slot:
    slot = manager.scheduler.get(TOMORROW)
    assert slot is not None
    return slot


class TestChain:
    NOW = "2026-12-11 14:10"

    def test_draws_tomorrow_sets_the_timer_and_dispatches_it(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        admin, actions = RecordingRunner(), ActionsRunner()
        now = paris(self.NOW)
        result = manager.chain(now, github=github(admin, actions))
        payload = result.to_dict()
        slot = tomorrow_slot(manager)
        expected = math.ceil((slot.at(PARIS) - now).total_seconds() / 60)
        assert result.status == "scheduled"
        assert result.exit_code == EXIT_OK
        assert payload["date"] == "2026-12-12"
        assert payload["delay_minutes"] == expected
        assert 17 * 60 + 50 <= expected <= 27 * 60 + 50  # 08:00-18:00 tomorrow seen from 14:10
        assert admin.calls[0][-1] == f"wait_timer={expected}"
        assert actions.dispatches == [
            ["workflow", "run", "fire.yml", "--repo", FACTORY_REPO, "-f", "date=2026-12-12"]
        ]
        assert slot.dispatched_at is not None
        assert slot.wait_timer_minutes == expected
        assert slot.status == "planned"
        assert manager.scheduler.get(TODAY) is None or today_slot(manager).dispatched_at is None

    def test_is_idempotent(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        manager.chain(paris(self.NOW), github=github(RecordingRunner()))
        admin, actions = RecordingRunner(), ActionsRunner()
        again = manager.chain(paris("2026-12-11 14:40"), github=github(admin, actions))
        assert again.status == "already_dispatched"
        assert again.exit_code == EXIT_STOP
        assert admin.calls == actions.calls == []

    def test_keeps_a_slot_drawn_earlier_by_record(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        drawn = manager.scheduler.plan(paris(self.NOW), TOMORROW).slot
        manager.chain(paris(self.NOW), github=github(RecordingRunner()))
        assert tomorrow_slot(manager).start == drawn.start

    def test_works_when_nothing_was_fired_today(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        manager.scheduler.update(TODAY, paris(self.NOW), status="skipped", note="no_task")
        result = manager.chain(paris(self.NOW), github=github(RecordingRunner()))
        assert result.status == "scheduled"

    def test_waiting_run_means_no_dispatch_and_an_untouched_timer(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        admin, actions = RecordingRunner(), ActionsRunner(waiting=[7])
        result = manager.chain(paris(self.NOW), github=github(admin, actions))
        assert result.status == "fire_pending"
        assert admin.calls == []
        assert actions.dispatches == []
        assert tomorrow_slot(manager).dispatched_at is None

    def test_without_admin_token_nothing_is_dispatched(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        actions = ActionsRunner()
        result = manager.chain(paris(self.NOW), github=github(None, actions))
        assert result.status == "no_admin_token"
        assert result.exit_code == EXIT_STOP
        assert actions.calls == []  # a dispatch without a timer would start tomorrow's job today
        assert tomorrow_slot(manager).dispatched_at is None

    def test_kill_switch_chains_nothing(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager(make_settings(enabled=False))
        admin = RecordingRunner()
        result = manager.chain(paris(self.NOW), github=github(admin))
        assert result.status == "disabled"
        assert admin.calls == []
        assert not factory_root.schedule_file.exists()

    def test_github_failure_is_recorded_and_not_dispatched(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        admin = RecordingRunner(error=GhError("gh api: HTTP 403", status=403))
        actions = ActionsRunner()
        result = manager.chain(paris(self.NOW), github=github(admin, actions))
        assert result.status == "error"
        assert result.exit_code == EXIT_ERROR
        assert actions.dispatches == []
        assert "403" in (tomorrow_slot(manager).error or "")
        assert tomorrow_slot(manager).dispatched_at is None

    def test_dry_run_calls_nothing(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        result = manager.chain(paris(self.NOW), dry_run=True)
        assert result.status == "dry_run"
        assert "expected_start" in result.to_dict()
        assert tomorrow_slot(manager).dispatched_at is None

    def test_a_chained_day_is_not_redispatched_by_the_safety_net(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        manager.chain(paris(self.NOW), github=github(RecordingRunner()))
        admin, actions = RecordingRunner(), ActionsRunner()
        result = manager.schedule(paris("2026-12-12 02:17"), github=github(admin, actions))
        assert result.status == "already_dispatched"
        assert admin.calls == actions.calls == []

    def test_the_safety_net_restarts_a_broken_chain(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        manager.scheduler.update(TODAY, paris(self.NOW), status="done")  # yesterday's run was fine
        admin, actions = RecordingRunner(), ActionsRunner()
        result = manager.schedule(paris("2026-12-12 02:17"), github=github(admin, actions))
        assert result.status == "scheduled"  # nothing was chained for 12/12
        assert actions.dispatches[0][-1] == "date=2026-12-12"


class TestFire:
    def test_fires_the_routine_and_reserves_the_run(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager()
        routine = FakeRoutine()
        now = slot_time(manager)
        result = manager.fire(now, TODAY, routine=routine)
        payload = result.to_dict()
        assert result.status == "fired"
        assert result.exit_code == EXIT_OK
        assert payload["project"] == "alpha"
        assert payload["receipt"]["session_url"] == SESSION_URL
        assert len(routine.texts) == 1
        for fragment in ("2026-12-11", "Vaahidra/alpha", "Add retry policy", "daily_run.md"):
            assert fragment in routine.texts[0]
        slot = today_slot(manager)
        assert slot.status == "running"
        assert slot.fired_at is not None
        assert slot.claimed_at is None
        assert slot.session_url == SESSION_URL
        assert slot.run_id == payload["run_id"]
        assert not factory_root.current_run_file.exists()  # the session claims, not the runner
        assert manager.lock.active(now) is None

    def test_the_started_session_takes_the_reserved_run_over(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager()
        now = slot_time(manager)
        fired = manager.fire(now, TODAY, routine=FakeRoutine()).to_dict()
        claimed = manager.next(now + timedelta(minutes=2))
        payload = claimed.to_dict()
        assert claimed.status == "ready"
        assert payload["taken_over"] is True
        assert payload["run_id"] == fired["run_id"]
        assert factory_root.brief_file.exists()
        slot = today_slot(manager)
        assert slot.claimed_at is not None
        assert slot.session_url == SESSION_URL  # kept from the fire step
        assert manager.next(now + timedelta(minutes=5)).status == "resumed"

    def test_a_second_session_cannot_claim_it_again(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.fire(now, TODAY, routine=FakeRoutine())
        manager.next(now + timedelta(minutes=2))
        # another machine: same synced schedule, no local lock and no current run
        manager.lock.release(today_slot(manager).run_id or "")
        factory_root.current_run_file.unlink()
        result = manager.next(now + timedelta(minutes=3))
        assert result.status == "already_running"
        assert result.to_dict()["session_url"] == SESSION_URL

    def test_takeover_does_not_wait_for_the_slot(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()  # fallback without wait timer: fired before the slot
        early = slot_time(manager) - timedelta(minutes=90)
        assert manager.fire(early, TODAY, routine=FakeRoutine()).status == "fired"
        assert manager.next(early + timedelta(minutes=1)).status == "ready"

    def test_never_fires_twice(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        routine = FakeRoutine()
        now = slot_time(manager)
        manager.fire(now, TODAY, routine=routine)
        again = manager.fire(now + timedelta(minutes=1), TODAY, routine=routine)
        assert again.status == "already_running"
        assert again.exit_code == EXIT_STOP
        assert len(routine.texts) == 1

    def test_failed_fire_keeps_the_slot_planned_for_a_retry(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        now = slot_time(manager)
        failing = FakeRoutine(TriggerError("routine endpoint answered HTTP 503"))
        result = manager.fire(now, TODAY, routine=failing)
        assert result.status == "fire_failed"
        assert result.exit_code == EXIT_ERROR
        slot = today_slot(manager)
        assert slot.status == "planned"
        assert "503" in (slot.error or "")
        assert slot.fired_at is None
        retry = manager.fire(now + timedelta(minutes=10), TODAY, routine=FakeRoutine())
        assert retry.status == "fired"
        assert today_slot(manager).error is None

    def test_dry_run_changes_nothing(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths
    ) -> None:
        manager = make_manager()
        now = slot_time(manager)
        result = manager.fire(now, TODAY, routine=DryRunTrigger("dry run: not configured"))
        payload = result.to_dict()
        assert result.status == "dry_run"
        assert result.exit_code == EXIT_OK
        assert payload["receipt"]["fired"] is False
        assert "Add retry policy" in payload["text"]
        slot = today_slot(manager)
        assert slot.status == "planned"
        assert slot.fired_at is None
        assert not factory_root.brief_file.exists()

    def test_missing_trigger_token_leaves_a_reason_and_the_day_ends_skipped(
        self, make_manager: ManagerFactory
    ) -> None:
        manager = make_manager()
        now = slot_time(manager)
        routine = routine_from_env({})
        result = manager.fire(now, TODAY, routine=routine)
        assert result.status == "dry_run"
        slot = today_slot(manager)
        assert (slot.status, slot.note) == ("planned", "no_trigger_token")
        manager.schedule(paris("2026-12-12 02:17"), dry_run=True)
        closed = today_slot(manager)
        assert (closed.status, closed.note) == ("skipped", "no_trigger_token")

    def test_stale_dispatch_is_ignored(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        routine = FakeRoutine()
        result = manager.fire(slot_time(manager), date(2026, 12, 10), routine=routine)
        assert result.status == "stale_dispatch"
        assert result.exit_code == EXIT_STOP
        assert routine.texts == []

    def test_guards_apply_before_any_call(
        self, make_manager: ManagerFactory, factory_root: FactoryPaths, gh: FakeGh
    ) -> None:
        routine = FakeRoutine()
        now = paris("2026-12-11 12:00")
        disabled = make_manager(make_settings(enabled=False)).fire(now, TODAY, routine=routine)
        assert disabled.status == "disabled"
        api = make_manager(make_settings(mode="anthropic_api")).fire(now, TODAY, routine=routine)
        assert api.status == "refused"
        assert api.exit_code == EXIT_REFUSED
        assert routine.texts == []
        assert gh.calls == []

    def test_daily_quota_blocks_the_fire(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.next(now)
        manager.record(now + timedelta(minutes=30), "success")
        routine = FakeRoutine()
        result = manager.fire(now + timedelta(minutes=40), TODAY, routine=routine)
        assert result.status in {"already_done", "limit_reached"}
        assert routine.texts == []

    def test_no_task_closes_the_day_without_a_session(
        self, make_manager: ManagerFactory, gh: FakeGh
    ) -> None:
        gh.files.clear()
        manager = make_manager()
        routine = FakeRoutine()
        result = manager.fire(slot_time(manager), TODAY, routine=routine)
        assert result.status == "no_task"
        assert routine.texts == []
        assert today_slot(manager).status == "skipped"

    def test_local_lock_blocks_the_fire(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.lock.acquire("someone-else", now)
        result = manager.fire(now, TODAY, routine=FakeRoutine())
        assert result.status == "locked"
        assert result.exit_code == EXIT_REFUSED


def test_lock_ttl_matches_settings(make_manager: ManagerFactory) -> None:
    manager = make_manager(make_settings(max_runtime_minutes=30))
    assert manager.lock.ttl == RunLock.for_settings(manager.paths.lock_file, manager.settings).ttl
    assert manager.lock.ttl == timedelta(minutes=45)
    assert isinstance(manager.ledger, Ledger)
