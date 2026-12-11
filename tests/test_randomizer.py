from __future__ import annotations

import random
import secrets
from collections import Counter
from datetime import date, time, timedelta
from pathlib import Path

import pytest

from orchestrator.config import Window
from orchestrator.randomizer import (
    DailyScheduler,
    SchedulerError,
    Slot,
    draw_minute,
    minute_of_day,
)
from orchestrator.storage import read_json_object
from tests.conftest import PARIS, paris

WINDOW = Window(start=time(8, 0), end=time(18, 0))
START, END = 8 * 60, 18 * 60


def scheduler(tmp_path: Path, seed: int | None = 7, **kwargs: object) -> DailyScheduler:
    return DailyScheduler(
        tmp_path / "schedule.json",
        tz=PARIS,
        window=WINDOW,
        min_gap_minutes=90,
        rng=None if seed is None else random.Random(seed),
        **kwargs,  # type: ignore[arg-type]
    )


class TestDrawMinute:
    def test_draws_stay_in_the_window(self) -> None:
        rng = random.Random(1)
        minutes = [
            draw_minute(START, END, previous=None, min_gap=90, rng=rng)[0] for _ in range(5000)
        ]
        assert min(minutes) >= START
        assert max(minutes) < END
        # the edges of the window are reachable
        assert min(minutes) < START + 5
        assert max(minutes) > END - 5

    def test_distribution_is_roughly_uniform(self) -> None:
        rng = random.Random(2)
        draws = 20_000
        hours = Counter(
            draw_minute(START, END, previous=None, min_gap=0, rng=rng)[0] // 60
            for _ in range(draws)
        )
        assert sorted(hours) == list(range(8, 18))
        expected = draws / 10
        chi_square = sum((count - expected) ** 2 / expected for count in hours.values())
        assert chi_square < 27.9  # p = 0.001 for 9 degrees of freedom

    def test_gap_rule_is_enforced(self) -> None:
        rng = random.Random(3)
        previous = 12 * 60
        for _ in range(2000):
            minute, relaxed = draw_minute(START, END, previous=previous, min_gap=90, rng=rng)
            assert abs(minute - previous) >= 90
            assert not relaxed

    def test_gap_rule_near_the_window_edge(self) -> None:
        rng = random.Random(4)
        minutes = {
            draw_minute(START, END, previous=START, min_gap=90, rng=rng)[0] for _ in range(500)
        }
        assert min(minutes) >= START + 90

    def test_impossible_gap_is_relaxed_instead_of_looping(self) -> None:
        minute, relaxed = draw_minute(600, 660, previous=630, min_gap=90, rng=random.Random(5))
        assert 600 <= minute < 660
        assert relaxed

    def test_narrow_allowed_band_falls_back_to_an_explicit_draw(self) -> None:
        # Only 3 minutes out of 600 satisfy the rule: still uniform among them, still terminates.
        minutes = {
            draw_minute(START, END, previous=START + 299, min_gap=299, rng=random.Random(s))[0]
            for s in range(40)
        }
        assert minutes <= {START, END - 2, END - 1}
        assert len(minutes) >= 2

    def test_empty_window_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="empty window"):
            draw_minute(600, 600, previous=None, min_gap=0, rng=random.Random(0))


class TestPlan:
    def test_default_rng_is_the_os_csprng(self, tmp_path: Path) -> None:
        assert isinstance(scheduler(tmp_path, seed=None).rng, secrets.SystemRandom)

    def test_plan_is_idempotent_per_date(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path)
        first = sched.plan(paris("2026-12-11 07:00"))
        assert first.created
        for seed in range(5):  # a different RNG must not change an existing slot
            again = scheduler(tmp_path, seed=seed).plan(paris("2026-12-11 07:30"))
            assert not again.created
            assert again.slot.start == first.slot.start

    def test_schedule_is_persisted(self, tmp_path: Path) -> None:
        decision = scheduler(tmp_path).plan(paris("2026-12-11 07:00"))
        stored = read_json_object(tmp_path / "schedule.json")
        assert stored["2026-12-11"]["time"] == decision.slot.start.strftime("%H:%M")
        assert stored["2026-12-11"]["status"] == "planned"

    def test_slot_is_inside_the_window_before_it_opens(self, tmp_path: Path) -> None:
        decision = scheduler(tmp_path).plan(paris("2026-12-11 06:00"))
        assert START <= minute_of_day(decision.slot.start) < END
        assert decision.reason == "scheduled"
        assert not decision.due
        assert not decision.run_now

    def test_late_first_call_uses_the_remaining_window(self, tmp_path: Path) -> None:
        for seed in range(30):
            path = tmp_path / f"s{seed}"
            path.mkdir()
            decision = scheduler(path, seed=seed).plan(paris("2026-12-11 15:00"))
            assert 15 * 60 <= minute_of_day(decision.slot.start) < END

    def test_due_once_the_slot_time_is_reached(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path)
        slot = sched.plan(paris("2026-12-11 07:00")).slot
        at_slot = slot.at(PARIS)
        assert not sched.plan(at_slot - timedelta(minutes=1)).due
        decision = sched.plan(at_slot)
        assert decision.due
        assert decision.run_now
        assert decision.reason == "due"

    def test_catch_up_when_called_after_the_window(self, tmp_path: Path) -> None:
        decision = scheduler(tmp_path).plan(paris("2026-12-11 19:42"))
        assert decision.created
        assert decision.slot.catch_up
        assert decision.slot.start == time(19, 42)
        assert decision.run_now
        assert decision.reason == "catch_up"

    def test_missed_slot_is_caught_up_after_the_window(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path)
        sched.plan(paris("2026-12-11 07:00"))
        decision = sched.plan(paris("2026-12-11 20:00"))
        assert decision.run_now
        assert decision.reason == "catch_up"

    def test_gap_with_previous_day(self, tmp_path: Path) -> None:
        for seed in range(40):
            path = tmp_path / f"g{seed}"
            path.mkdir()
            sched = scheduler(path, seed=seed)
            today = sched.plan(paris("2026-12-11 07:00")).slot
            tomorrow = sched.plan(paris("2026-12-11 07:00"), date(2026, 12, 12)).slot
            gap = abs(minute_of_day(tomorrow.start) - minute_of_day(today.start))
            assert gap >= 90

    def test_future_date_is_never_due(self, tmp_path: Path) -> None:
        decision = scheduler(tmp_path).plan(paris("2026-12-11 23:00"), date(2026, 12, 12))
        assert decision.reason == "future"
        assert not decision.due
        assert not decision.run_now

    def test_past_dates_cannot_be_planned(self, tmp_path: Path) -> None:
        with pytest.raises(SchedulerError, match="past"):
            scheduler(tmp_path).plan(paris("2026-12-11 07:00"), date(2026, 12, 10))

    def test_naive_now_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            scheduler(tmp_path).plan(paris("2026-12-11 07:00").replace(tzinfo=None))

    def test_status_transitions(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path)
        slot = sched.plan(paris("2026-12-11 07:00")).slot
        after = slot.at(PARIS) + timedelta(minutes=5)
        sched.update(slot.day, after, status="running", run_id="r1")
        assert sched.plan(after).reason == "already_running"
        sched.update(slot.day, after, status="done")
        decision = sched.plan(paris("2026-12-11 21:00"))
        assert decision.reason == "already_done"
        assert not decision.run_now

    def test_unknown_status_is_rejected(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path)
        sched.plan(paris("2026-12-11 07:00"))
        with pytest.raises(ValueError, match="unknown slot status"):
            sched.update(date(2026, 12, 11), paris("2026-12-11 07:00"), status="paused")

    def test_dst_day_uses_the_summer_offset(self, tmp_path: Path) -> None:
        decision = scheduler(tmp_path).plan(paris("2026-03-29 06:00"))  # clocks went forward
        assert decision.slot.at(PARIS).utcoffset() == timedelta(hours=2)


class TestTriggerBookkeeping:
    def test_fired_slot_is_not_fired_again_before_the_retrigger_delay(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path, retrigger_after=timedelta(minutes=60))
        slot = sched.plan(paris("2026-12-11 07:00")).slot
        at_slot = slot.at(PARIS)
        sched.mark_triggered(slot.day, at_slot)
        waiting = sched.plan(at_slot + timedelta(minutes=20))
        assert waiting.due
        assert not waiting.run_now
        assert waiting.reason == "triggered"
        retry = sched.plan(at_slot + timedelta(minutes=61))
        assert retry.run_now
        assert retry.reason == "retrigger"

    def test_attempts_are_capped(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path, retrigger_after=timedelta(minutes=60), max_trigger_attempts=2)
        slot = sched.plan(paris("2026-12-11 07:00")).slot
        at_slot = slot.at(PARIS)
        sched.mark_triggered(slot.day, at_slot)
        sched.mark_triggered(slot.day, at_slot + timedelta(minutes=61))
        decision = sched.plan(at_slot + timedelta(minutes=200))
        assert decision.reason == "trigger_exhausted"
        assert not decision.run_now

    def test_failed_fire_can_be_retried_at_the_next_tick(self, tmp_path: Path) -> None:
        sched = scheduler(tmp_path)
        slot = sched.plan(paris("2026-12-11 07:00")).slot
        at_slot = slot.at(PARIS)
        sched.mark_triggered(slot.day, at_slot)
        failed = sched.mark_trigger_failed(slot.day, at_slot, "HTTP 503")
        assert failed.triggered_at is None
        assert failed.trigger_attempts == 1
        assert sched.plan(at_slot + timedelta(minutes=20)).run_now


class TestSlotSerialization:
    def test_round_trip(self) -> None:
        slot = Slot(day=date(2026, 12, 11), start=time(9, 5), status="running", run_id="r")
        assert Slot.from_dict("2026-12-11", slot.to_dict()) == slot
