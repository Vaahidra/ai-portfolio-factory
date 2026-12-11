from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from orchestrator.budget import (
    BudgetGuard,
    Ledger,
    LockHeldError,
    RunLock,
    UsageRecord,
)
from orchestrator.config import Settings
from tests.conftest import make_settings, paris

TODAY = date(2026, 12, 11)
NOW = paris("2026-12-11 14:00")


def usage(day: str = "2026-12-11", outcome: str = "success", **extra: object) -> UsageRecord:
    return UsageRecord(
        timestamp=f"{day}T13:00:00+00:00",
        date=day,
        outcome=outcome,
        mode=str(extra.pop("mode", "claude_code_session")),
        **extra,
    )


def api_settings(daily: float = 2.0, monthly: float = 20.0, price: float = 3.0) -> Settings:
    return make_settings(
        mode="anthropic_api",
        budget={
            "api_daily_eur": daily,
            "api_monthly_eur": monthly,
            "eur_per_mtok_in": price,
            "eur_per_mtok_out": price * 5,
        },
    )


class TestLedger:
    def test_round_trip(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "usage.jsonl")
        record = usage(project="demo", tokens_in=10, tokens_out=20, duration_s=12.5)
        ledger.append(record)
        assert ledger.records() == [record]

    def test_malformed_lines_and_unknown_fields_are_tolerated(self, tmp_path: Path) -> None:
        path = tmp_path / "usage.jsonl"
        good = usage().to_dict() | {"future_field": "ignored"}
        path.write_text("not json\n" + json.dumps(good) + "\n[1, 2]\n\n", encoding="utf-8")
        records = Ledger(path).records()
        assert len(records) == 1
        assert records[0].outcome == "success"

    def test_unknown_outcome_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="unknown outcome"):
            Ledger(tmp_path / "usage.jsonl").append(usage(outcome="maybe"))

    def test_counters(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "usage.jsonl")
        ledger.append(usage(outcome="success", est_cost_eur=0.5))
        ledger.append(usage(outcome="skipped"))
        ledger.append(usage(outcome="success", kind="api_call", est_cost_eur=0.25))
        ledger.append(usage(day="2026-12-01", outcome="failed", est_cost_eur=1.0))
        ledger.append(usage(day="2026-11-30", outcome="failed", est_cost_eur=4.0))
        assert ledger.runs_on(TODAY) == 1  # skipped days and API calls are not runs
        assert ledger.spent_on(TODAY) == pytest.approx(0.75)
        assert ledger.spent_in_month(TODAY) == pytest.approx(1.75)


class TestGuards:
    def test_session_mode_is_allowed_at_zero_budget(self, tmp_path: Path) -> None:
        guard = BudgetGuard(make_settings(), Ledger(tmp_path / "usage.jsonl"))
        assert guard.authorize_run(TODAY).allowed

    def test_api_mode_is_refused_with_the_default_zero_budget(self, tmp_path: Path) -> None:
        settings = make_settings(mode="anthropic_api")
        decision = BudgetGuard(settings, Ledger(tmp_path / "u.jsonl")).authorize_run(TODAY)
        assert not decision.allowed
        assert decision.code == "api_budget_zero"
        assert "0 / 0 EUR" in decision.message

    @pytest.mark.parametrize(("daily", "monthly"), [(0.0, 10.0), (5.0, 0.0)])
    def test_api_refused_when_either_budget_is_zero(
        self, tmp_path: Path, daily: float, monthly: float
    ) -> None:
        guard = BudgetGuard(api_settings(daily, monthly), Ledger(tmp_path / "u.jsonl"))
        assert guard.check_api_budget(TODAY).code == "api_budget_zero"

    def test_api_refused_without_known_prices(self, tmp_path: Path) -> None:
        guard = BudgetGuard(api_settings(price=0.0), Ledger(tmp_path / "u.jsonl"))
        assert guard.check_api_budget(TODAY).code == "api_pricing_unknown"

    def test_api_allowed_within_budget(self, tmp_path: Path) -> None:
        guard = BudgetGuard(api_settings(), Ledger(tmp_path / "u.jsonl"))
        assert guard.check_api_budget(TODAY, estimated_eur=1.0).allowed

    def test_api_daily_and_monthly_ceilings(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "u.jsonl")
        guard = BudgetGuard(api_settings(daily=2.0, monthly=5.0), ledger)
        ledger.append(usage(est_cost_eur=1.5, mode="anthropic_api"))
        assert guard.check_api_budget(TODAY, estimated_eur=1.0).code == "api_daily_budget"
        ledger.append(usage(day="2026-12-02", est_cost_eur=3.4, mode="anthropic_api"))
        assert guard.check_api_budget(TODAY, estimated_eur=0.2).code == "api_monthly_budget"

    def test_cost_estimate(self, tmp_path: Path) -> None:
        guard = BudgetGuard(api_settings(price=3.0), Ledger(tmp_path / "u.jsonl"))
        assert guard.estimate_api_cost(1_000_000, 100_000) == pytest.approx(3.0 + 1.5)

    def test_kill_switch(self, tmp_path: Path) -> None:
        guard = BudgetGuard(make_settings(enabled=False), Ledger(tmp_path / "u.jsonl"))
        decision = guard.authorize_run(TODAY)
        assert not decision.allowed
        assert decision.code == "disabled"

    def test_kill_switch_from_environment(self, tmp_path: Path) -> None:
        settings = make_settings(env={"FACTORY_ENABLED": "false"})
        assert not BudgetGuard(settings, Ledger(tmp_path / "u.jsonl")).check_enabled().allowed

    def test_daily_run_quota(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "u.jsonl")
        guard = BudgetGuard(make_settings(max_runs_per_day=1), ledger)
        assert guard.check_daily_runs(TODAY).allowed
        ledger.append(usage(outcome="aborted"))
        decision = guard.check_daily_runs(TODAY)
        assert not decision.allowed
        assert decision.code == "daily_run_limit"

    def test_runtime_limit(self, tmp_path: Path) -> None:
        guard = BudgetGuard(make_settings(max_runtime_minutes=45), Ledger(tmp_path / "u.jsonl"))
        assert not guard.runtime_exceeded(45 * 60)
        assert guard.runtime_exceeded(45 * 60 + 1)


class TestRunLock:
    def lock(self, tmp_path: Path) -> RunLock:
        return RunLock(tmp_path / "state" / "lock", ttl=timedelta(minutes=60))

    def test_second_run_is_refused(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        lock.acquire("run-1", NOW)
        with pytest.raises(LockHeldError, match="run-1"):
            lock.acquire("run-2", NOW + timedelta(minutes=5))

    def test_reentrant_for_the_same_run(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        first = lock.acquire("run-1", NOW)
        assert lock.acquire("run-1", NOW + timedelta(minutes=1)) == first

    def test_expired_lease_is_reclaimed(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        lock.acquire("crashed", NOW)
        info = lock.acquire("next-day", NOW + timedelta(minutes=61))
        assert info.run_id == "next-day"
        assert not list(lock.path.parent.glob("lock.stale-*"))

    def test_corrupt_lock_is_treated_as_stale(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        lock.path.parent.mkdir(parents=True)
        lock.path.write_text("{garbage", encoding="utf-8")
        assert lock.acquire("run-1", NOW).run_id == "run-1"

    def test_release_only_by_the_owner(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        lock.acquire("run-1", NOW)
        assert lock.release("intruder") is False
        assert lock.active(NOW) is not None
        assert lock.release("run-1") is True
        assert lock.active(NOW) is None

    def test_hold_context_manager_always_releases(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        with pytest.raises(RuntimeError, match="boom"), lock.hold("run-1", NOW):
            raise RuntimeError("boom")
        assert not lock.path.exists()

    def test_lock_file_is_private(self, tmp_path: Path) -> None:
        lock = self.lock(tmp_path)
        lock.acquire("run-1", NOW)
        assert lock.path.stat().st_mode & 0o077 == 0

    def test_ttl_follows_max_runtime(self, tmp_path: Path) -> None:
        lock = RunLock.for_settings(tmp_path / "lock", make_settings(max_runtime_minutes=45))
        assert lock.ttl == timedelta(minutes=60)
