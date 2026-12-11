"""End-to-end behaviour of the orchestrator with a fake GitHub and a throwaway factory root."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from agents.providers import Completion, ProviderUnavailableError
from orchestrator.budget import BudgetGuard, Ledger, RunLock
from orchestrator.config import FactoryPaths, Project, Settings
from orchestrator.execution_manager import (
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_STOP,
    ExecutionManager,
    UsageError,
)
from orchestrator.gh import GhClient
from orchestrator.storage import read_json, read_json_list, read_jsonl
from orchestrator.trigger import TriggerError, TriggerReceipt, TriggerRequest
from tests.conftest import PARIS, FakeGh, make_settings, paris, roadmap_text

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
        assert "gh repo clone Vaahidra/alpha" in brief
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


class RecordingBackend:
    name = "fake_cloud"

    def __init__(self, error: Exception | None = None) -> None:
        self.requests: list[TriggerRequest] = []
        self.error = error

    def fire(self, request: TriggerRequest) -> TriggerReceipt:
        self.requests.append(request)
        if self.error:
            raise self.error
        return TriggerReceipt(self.name, fired=True, status_code=202)


class TestTrigger:
    def test_waiting_before_the_slot(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        backend = RecordingBackend()
        result = manager.trigger(paris("2026-12-11 06:30"), backend=backend)
        assert result.status == "waiting"
        assert backend.requests == []

    def test_fires_once_then_waits_for_the_session(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        backend = RecordingBackend()
        now = slot_time(manager)
        assert manager.trigger(now, backend=backend).status == "fired"
        assert manager.trigger(now + timedelta(minutes=20), backend=backend).status == "waiting"
        assert len(backend.requests) == 1
        assert backend.requests[0].reason == "due"
        assert backend.requests[0].attempt == 1

    def test_without_secrets_it_is_a_dry_run(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        result = manager.trigger(slot_time(manager), env={})
        assert result.status == "dry_run"
        slot = manager.scheduler.get(date(2026, 12, 11))
        assert slot is not None
        assert slot.triggered_at is None

    def test_failed_fire_is_retried_on_the_next_tick(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        failing = RecordingBackend(TriggerError("trigger endpoint answered HTTP 503"))
        result = manager.trigger(now, backend=failing)
        assert result.status == "trigger_failed"
        assert result.exit_code == 1
        assert manager.trigger(now + timedelta(minutes=20), backend=RecordingBackend()).status == (
            "fired"
        )

    def test_session_claim_stops_the_trigger(self, make_manager: ManagerFactory) -> None:
        manager = make_manager()
        now = slot_time(manager)
        manager.trigger(now, backend=RecordingBackend())
        manager.next(now + timedelta(minutes=2))
        later = manager.trigger(now + timedelta(minutes=90), backend=RecordingBackend())
        assert later.status == "waiting"
        assert later.to_dict()["slot"]["reason"] == "already_running"

    def test_kill_switch(self, make_manager: ManagerFactory) -> None:
        result = make_manager(make_settings(enabled=False)).trigger(paris("2026-12-11 12:00"))
        assert result.status == "disabled"


def test_lock_ttl_matches_settings(make_manager: ManagerFactory) -> None:
    manager = make_manager(make_settings(max_runtime_minutes=30))
    assert manager.lock.ttl == RunLock.for_settings(manager.paths.lock_file, manager.settings).ttl
    assert manager.lock.ttl == timedelta(minutes=45)
    assert isinstance(manager.ledger, Ledger)
