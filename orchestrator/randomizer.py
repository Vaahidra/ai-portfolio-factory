"""Draw, persist and evaluate the daily random slot.

One start time per day is drawn uniformly (minute precision) inside the configured window with
:class:`secrets.SystemRandom`, so the schedule cannot be predicted from previous draws. Rules:

* **Idempotent per date**: once drawn, a slot is stored in ``state/schedule.json`` and never
  redrawn, whoever asks (plan workflow, fire workflow, cloud session, human).
* **Gap rule**: today's time of day must be at least ``min_gap_minutes`` away from yesterday's,
  otherwise the minute is redrawn. If the remaining window cannot satisfy the rule, it is relaxed
  rather than skipping the day (reported as ``gap_relaxed``).
* **Late start**: when today's slot is drawn during the window, only the remaining part of the
  window is used. When it is drawn after the window closed, the slot is "now" and flagged as a
  catch-up run.
* **Delay**: every decision carries ``delay_minutes``, the whole minutes left before the slot
  (0 once it is due). The plan workflow turns it into a GitHub environment wait timer.
"""

from __future__ import annotations

import math
import random
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from orchestrator.config import Window
from orchestrator.storage import StateError, read_json_object, utc_iso, write_json

SlotStatus = Literal["planned", "running", "done", "skipped", "failed"]
SLOT_STATUSES: tuple[SlotStatus, ...] = ("planned", "running", "done", "skipped", "failed")
TERMINAL_STATUSES = frozenset({"done", "skipped", "failed"})

#: Why a past day ended ``skipped``. ``fire`` leaves ``no_trigger_token`` on the slot when the
#: routine id or token is missing; any other past slot that never started gets the generic one.
REASON_NO_TRIGGER = "no_trigger_token"
REASON_MISSED = "slot_passed_without_fire"
SKIP_REASONS = frozenset({REASON_NO_TRIGGER, REASON_MISSED})

#: Redraws before falling back to an explicit draw among the allowed minutes.
MAX_REDRAWS = 1000


class SchedulerError(RuntimeError):
    """Raised for impossible scheduling requests (for example planning a past date)."""


def minute_of_day(moment: time) -> int:
    return moment.hour * 60 + moment.minute


def time_from_minute(minute: int) -> time:
    if not 0 <= minute < 24 * 60:
        raise ValueError(f"minute out of range: {minute}")
    return time(minute // 60, minute % 60)


def draw_minute(
    start: int,
    end: int,
    *,
    previous: int | None,
    min_gap: int,
    rng: random.Random,
) -> tuple[int, bool]:
    """Draw a minute uniformly in ``[start, end)`` at least ``min_gap`` away from ``previous``.

    Redrawing until the constraint holds is exactly a uniform draw over the allowed minutes.
    The bounded loop falls back to that explicit draw, so the function always terminates.
    Returns ``(minute, gap_relaxed)``.
    """
    if start >= end:
        raise ValueError(f"empty window: [{start}, {end})")

    def acceptable(minute: int) -> bool:
        return previous is None or abs(minute - previous) >= min_gap

    for _ in range(MAX_REDRAWS):
        minute = rng.randrange(start, end)
        if acceptable(minute):
            return minute, False
    allowed = [minute for minute in range(start, end) if acceptable(minute)]
    if allowed:
        return rng.choice(allowed), False
    return rng.randrange(start, end), True


def minutes_until(target: datetime, now: datetime) -> int:
    """Whole minutes from ``now`` to ``target``, rounded up, never negative."""
    return max(0, math.ceil((target - now).total_seconds() / 60))


@dataclass(frozen=True)
class Slot:
    """The run planned for one calendar day (local time of the configured time zone)."""

    day: date
    start: time
    status: SlotStatus = "planned"
    catch_up: bool = False
    drawn_at: str | None = None
    updated_at: str | None = None
    dispatched_at: str | None = None
    wait_timer_minutes: int | None = None
    fired_at: str | None = None
    session_id: str | None = None
    session_url: str | None = None
    claimed_at: str | None = None
    error: str | None = None
    run_id: str | None = None
    project: str | None = None
    task: str | None = None
    note: str | None = None

    def at(self, tz: ZoneInfo) -> datetime:
        """Aware datetime of the slot (DST-correct through ``zoneinfo``)."""
        return datetime.combine(self.day, self.start, tzinfo=tz)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "time": self.start.strftime("%H:%M"),
            "status": self.status,
            "catch_up": self.catch_up,
        }
        optional = {
            "drawn_at": self.drawn_at,
            "updated_at": self.updated_at,
            "dispatched_at": self.dispatched_at,
            "wait_timer_minutes": self.wait_timer_minutes,
            "fired_at": self.fired_at,
            "session_id": self.session_id,
            "session_url": self.session_url,
            "claimed_at": self.claimed_at,
            "error": self.error,
            "run_id": self.run_id,
            "project": self.project,
            "task": self.task,
            "note": self.note,
        }
        data.update({key: value for key, value in optional.items() if value is not None})
        return data

    @classmethod
    def from_dict(cls, day_key: str, data: Mapping[str, Any]) -> Slot:
        try:
            day = date.fromisoformat(day_key)
            hours, minutes = (int(part) for part in str(data["time"]).split(":"))
            start = time(hours, minutes)
        except (KeyError, ValueError) as exc:
            raise StateError(f"schedule entry {day_key!r} is invalid: {exc}") from None
        status = data.get("status", "planned")
        if status not in SLOT_STATUSES:
            raise StateError(f"schedule entry {day_key!r}: unknown status {status!r}")

        def text(key: str) -> str | None:
            value = data.get(key)
            return None if value is None else str(value)

        wait = data.get("wait_timer_minutes")
        return cls(
            day=day,
            start=start,
            status=cast(SlotStatus, status),
            catch_up=bool(data.get("catch_up", False)),
            drawn_at=text("drawn_at"),
            updated_at=text("updated_at"),
            dispatched_at=text("dispatched_at"),
            wait_timer_minutes=None if wait is None else int(wait),
            fired_at=text("fired_at"),
            session_id=text("session_id"),
            session_url=text("session_url"),
            claimed_at=text("claimed_at"),
            error=text("error"),
            run_id=text("run_id"),
            project=text("project"),
            task=text("task"),
            note=text("note"),
        )


@dataclass(frozen=True)
class PlanDecision:
    """Answer of :meth:`DailyScheduler.plan`.

    ``due``: the slot time has passed (catch-up included) and the run has not started.
    ``delay_minutes``: whole minutes until the slot, 0 once it has passed.
    """

    slot: Slot
    created: bool
    due: bool
    reason: str
    delay_minutes: int
    gap_relaxed: bool = False

    def to_dict(self, tz: ZoneInfo) -> dict[str, Any]:
        return {
            "date": self.slot.day.isoformat(),
            "time": self.slot.start.strftime("%H:%M"),
            "starts_at": self.slot.at(tz).isoformat(),
            "slot_status": self.slot.status,
            "created": self.created,
            "due": self.due,
            "reason": self.reason,
            "delay_minutes": self.delay_minutes,
            "catch_up": self.slot.catch_up,
            "gap_relaxed": self.gap_relaxed,
            "dispatched_at": self.slot.dispatched_at,
        }


class DailyScheduler:
    """Persisted daily slots (``state/schedule.json``: ``date -> {time, status, ...}``)."""

    def __init__(
        self,
        path: Path,
        *,
        tz: ZoneInfo,
        window: Window,
        min_gap_minutes: int,
        rng: random.Random | None = None,
    ) -> None:
        self.path = path
        self.tz = tz
        self.window = window
        self.min_gap_minutes = min_gap_minutes
        # SystemRandom draws from the OS CSPRNG: the slot cannot be guessed from past slots.
        self.rng: random.Random = rng if rng is not None else secrets.SystemRandom()

    # ----------------------------------------------------------------- persistence

    def load(self) -> dict[str, Slot]:
        raw = read_json_object(self.path)
        slots: dict[str, Slot] = {}
        for key, value in raw.items():
            if not isinstance(value, dict):
                raise StateError(f"{self.path}: entry {key!r} must be an object")
            slots[key] = Slot.from_dict(key, value)
        return slots

    def save(self, slots: Mapping[str, Slot]) -> None:
        write_json(self.path, {key: slots[key].to_dict() for key in sorted(slots)})

    def get(self, day: date) -> Slot | None:
        return self.load().get(day.isoformat())

    # -------------------------------------------------------------------- planning

    def _local(self, now: datetime) -> datetime:
        if now.tzinfo is None:
            raise ValueError("`now` must be timezone-aware")
        return now.astimezone(self.tz)

    def plan(self, now: datetime, day: date | None = None) -> PlanDecision:
        """Return the slot of ``day`` (default: today), drawing and saving it if needed."""
        local_now = self._local(now)
        today = local_now.date()
        target = day or today
        if target < today:
            raise SchedulerError(f"cannot plan {target.isoformat()}: the date is in the past")
        slots = self.load()
        key = target.isoformat()
        existing = slots.get(key)
        if existing is not None:
            return self._decide(existing, local_now, created=False, gap_relaxed=False)
        slot, relaxed = self._draw(target, local_now, slots)
        slots[key] = slot
        self.save(slots)
        return self._decide(slot, local_now, created=True, gap_relaxed=relaxed)

    def _draw(
        self, target: date, local_now: datetime, slots: Mapping[str, Slot]
    ) -> tuple[Slot, bool]:
        previous = slots.get((target - timedelta(days=1)).isoformat())
        previous_minute = minute_of_day(previous.start) if previous else None
        start, end = self.window.start_minute, self.window.end_minute
        stamp = utc_iso(local_now)
        if target == local_now.date():
            now_minute = local_now.hour * 60 + local_now.minute
            if now_minute >= end:
                slot = Slot(
                    day=target,
                    start=time_from_minute(now_minute),
                    catch_up=True,
                    drawn_at=stamp,
                    updated_at=stamp,
                    note="window closed before a slot was drawn: catch-up run",
                )
                return slot, False
            start = max(start, now_minute)
        minute, relaxed = draw_minute(
            start, end, previous=previous_minute, min_gap=self.min_gap_minutes, rng=self.rng
        )
        note = "gap rule relaxed: no allowed minute left in the window" if relaxed else None
        slot = Slot(
            day=target,
            start=time_from_minute(minute),
            drawn_at=stamp,
            updated_at=stamp,
            note=note,
        )
        return slot, relaxed

    def _decide(
        self, slot: Slot, local_now: datetime, *, created: bool, gap_relaxed: bool
    ) -> PlanDecision:
        delay = minutes_until(slot.at(self.tz), local_now)

        def decision(due: bool, reason: str) -> PlanDecision:
            return PlanDecision(slot, created, due, reason, delay, gap_relaxed)

        if slot.day > local_now.date():
            return decision(False, "future")
        if slot.status == "running":
            return decision(False, "already_running")
        if slot.status != "planned":
            return decision(False, f"already_{slot.status}")
        if local_now < slot.at(self.tz):
            return decision(False, "scheduled")
        window_end = datetime.combine(slot.day, self.window.end, tzinfo=self.tz)
        return decision(True, "catch_up" if slot.catch_up or local_now >= window_end else "due")

    # -------------------------------------------------------------------- updates

    def update(self, day: date, now: datetime, **changes: Any) -> Slot:
        """Apply ``changes`` to the slot of ``day`` (created on the fly for manual runs)."""
        status = changes.get("status")
        if status is not None and status not in SLOT_STATUSES:
            raise ValueError(f"unknown slot status: {status!r}")
        local_now = self._local(now)
        slots = self.load()
        key = day.isoformat()
        current = slots.get(key)
        if current is None:
            current = Slot(
                day=day,
                start=time(local_now.hour, local_now.minute),
                drawn_at=utc_iso(local_now),
                note="recorded without a planned slot",
            )
        updated = replace(current, updated_at=utc_iso(local_now), **changes)
        slots[key] = updated
        self.save(slots)
        return updated

    def close_stale_runs(self, now: datetime) -> list[str]:
        """Mark past slots still ``running`` (fired or claimed, never recorded) as failed.

        Moving forward to a terminal status is merge-safe; returns the closed dates.
        """
        local_now = self._local(now)
        slots = self.load()
        closed: list[str] = []
        for key, slot in slots.items():
            if slot.day < local_now.date() and slot.status == "running":
                slots[key] = replace(
                    slot,
                    status="failed",
                    updated_at=utc_iso(local_now),
                    note="closed automatically: the run was never recorded",
                )
                closed.append(key)
        if closed:
            self.save(slots)
        return sorted(closed)

    def close_missed_slots(self, now: datetime) -> list[str]:
        """Mark past slots still ``planned`` (nothing was ever fired) as ``skipped`` with a reason.

        The reason is the one ``fire`` left on the slot (``no_trigger_token``), otherwise
        ``slot_passed_without_fire``; an ``error`` already on the slot is kept. Returns the dates.
        """
        local_now = self._local(now)
        slots = self.load()
        closed: list[str] = []
        for key, slot in slots.items():
            if slot.day < local_now.date() and slot.status == "planned":
                reason = slot.note if slot.note in SKIP_REASONS else REASON_MISSED
                slots[key] = replace(
                    slot, status="skipped", updated_at=utc_iso(local_now), note=reason
                )
                closed.append(key)
        if closed:
            self.save(slots)
        return sorted(closed)
