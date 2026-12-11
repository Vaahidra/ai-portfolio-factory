"""Usage ledger, budget guards and the run lock.

* :class:`Ledger` appends one JSON line per run to ``logs/usage.jsonl``.
* :class:`BudgetGuard` refuses a run when the kill switch is off, when the daily run quota is
  used, or when metered API usage is requested while the API budgets are 0 EUR (the default).
* :class:`RunLock` is a lease stored in ``state/lock``: ``next`` acquires it, ``record`` releases
  it, and it expires on its own after ``max_runtime_minutes`` plus a grace period, so a crashed
  session can never block the factory forever.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from orchestrator.config import Settings
from orchestrator.storage import append_jsonl, parse_iso, read_jsonl, utc_iso

Outcome = Literal["success", "failed", "aborted", "skipped"]
OUTCOMES: tuple[Outcome, ...] = ("success", "failed", "aborted", "skipped")
#: Outcomes that consumed the daily run quota.
RUN_OUTCOMES = frozenset({"success", "failed", "aborted"})

LOCK_GRACE = timedelta(minutes=15)


# --------------------------------------------------------------------------- ledger


@dataclass(frozen=True)
class UsageRecord:
    """One line of ``logs/usage.jsonl``.

    ``kind`` is ``run`` for a daily run and ``api_call`` for a metered call made while preparing
    one (only runs count against ``max_runs_per_day``; every kind counts against the budgets).
    """

    timestamp: str
    date: str
    outcome: str
    mode: str
    kind: str = "run"
    run_id: str | None = None
    project: str | None = None
    task: str | None = None
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    est_cost_eur: float = 0.0
    duration_s: float | None = None
    pr_url: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UsageRecord:
        known = {field.name for field in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


class Ledger:
    """Append-only usage log."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, record: UsageRecord) -> None:
        if record.outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome: {record.outcome!r}")
        append_jsonl(self.path, record.to_dict())

    def records(self) -> list[UsageRecord]:
        result: list[UsageRecord] = []
        for item in read_jsonl(self.path):
            try:
                result.append(UsageRecord.from_dict(item))
            except TypeError:
                continue
        return result

    def runs_on(self, day: date) -> int:
        key = day.isoformat()
        return sum(
            1
            for r in self.records()
            if r.date == key and r.kind == "run" and r.outcome in RUN_OUTCOMES
        )

    def spent_on(self, day: date) -> float:
        key = day.isoformat()
        return sum(float(r.est_cost_eur or 0.0) for r in self.records() if r.date == key)

    def spent_in_month(self, day: date) -> float:
        prefix = day.strftime("%Y-%m")
        return sum(float(r.est_cost_eur or 0.0) for r in self.records() if r.date[:7] == prefix)


# --------------------------------------------------------------------------- guards


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    code: str
    message: str

    @classmethod
    def ok(cls, message: str = "allowed") -> GuardDecision:
        return cls(True, "ok", message)

    @classmethod
    def refuse(cls, code: str, message: str) -> GuardDecision:
        return cls(False, code, message)


class BudgetGuard:
    """Every rule that can refuse a run, evaluated without side effects."""

    def __init__(self, settings: Settings, ledger: Ledger) -> None:
        self.settings = settings
        self.ledger = ledger

    def check_enabled(self) -> GuardDecision:
        if not self.settings.enabled:
            return GuardDecision.refuse(
                "disabled", "kill switch engaged (settings.enabled is false or FACTORY_ENABLED)"
            )
        return GuardDecision.ok()

    def check_daily_runs(self, day: date) -> GuardDecision:
        limit = self.settings.max_runs_per_day
        used = self.ledger.runs_on(day)
        if used >= limit:
            return GuardDecision.refuse(
                "daily_run_limit", f"{used} run(s) already recorded on {day} (limit {limit})"
            )
        return GuardDecision.ok()

    def estimate_api_cost(self, tokens_in: int, tokens_out: int) -> float:
        budget = self.settings.budget
        return (
            tokens_in * budget.eur_per_mtok_in + tokens_out * budget.eur_per_mtok_out
        ) / 1_000_000

    def check_api_budget(self, day: date, estimated_eur: float = 0.0) -> GuardDecision:
        """Metered API usage needs a positive budget, known prices and remaining headroom."""
        budget = self.settings.budget
        if budget.api_daily_eur <= 0 or budget.api_monthly_eur <= 0:
            return GuardDecision.refuse(
                "api_budget_zero",
                "API mode refused: budget.api_daily_eur and budget.api_monthly_eur must both "
                f"be > 0 (currently {budget.api_daily_eur:g} / {budget.api_monthly_eur:g} EUR)",
            )
        if budget.eur_per_mtok_in <= 0 or budget.eur_per_mtok_out <= 0:
            return GuardDecision.refuse(
                "api_pricing_unknown",
                "API mode refused: set budget.eur_per_mtok_in/out so costs can be enforced",
            )
        spent_day = self.ledger.spent_on(day)
        if spent_day + estimated_eur > budget.api_daily_eur:
            return GuardDecision.refuse(
                "api_daily_budget",
                f"API daily budget exhausted: {spent_day:.2f} + {estimated_eur:.2f} > "
                f"{budget.api_daily_eur:.2f} EUR",
            )
        spent_month = self.ledger.spent_in_month(day)
        if spent_month + estimated_eur > budget.api_monthly_eur:
            return GuardDecision.refuse(
                "api_monthly_budget",
                f"API monthly budget exhausted: {spent_month:.2f} + {estimated_eur:.2f} > "
                f"{budget.api_monthly_eur:.2f} EUR",
            )
        return GuardDecision.ok("API budget available")

    def check_mode(self, day: date, estimated_eur: float = 0.0) -> GuardDecision:
        if self.settings.mode == "claude_code_session":
            return GuardDecision.ok("Claude Code session: subscription quota, no API billing")
        return self.check_api_budget(day, estimated_eur)

    def authorize_run(self, day: date) -> GuardDecision:
        """Kill switch, then daily quota, then execution mode."""
        for decision in (self.check_enabled(), self.check_daily_runs(day), self.check_mode(day)):
            if not decision.allowed:
                return decision
        return GuardDecision.ok()

    def runtime_exceeded(self, duration_s: float) -> bool:
        return duration_s > self.settings.max_runtime_minutes * 60


# ----------------------------------------------------------------------------- lock


@dataclass(frozen=True)
class LockInfo:
    run_id: str
    pid: int
    acquired_at: str
    expires_at: str

    def expired(self, now: datetime) -> bool:
        return now >= parse_iso(self.expires_at)


class LockHeldError(RuntimeError):
    def __init__(self, info: LockInfo) -> None:
        super().__init__(f"run {info.run_id} holds the lock until {info.expires_at}")
        self.info = info


class RunLock:
    """Lease-style lock file created atomically with ``O_CREAT | O_EXCL``."""

    def __init__(self, path: Path, ttl: timedelta) -> None:
        self.path = path
        self.ttl = ttl

    @classmethod
    def for_settings(cls, path: Path, settings: Settings) -> RunLock:
        return cls(path, timedelta(minutes=settings.max_runtime_minutes) + LOCK_GRACE)

    def read(self) -> LockInfo | None:
        """Current lock content, or ``None`` when absent or unreadable (treated as stale)."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return LockInfo(
                run_id=str(data["run_id"]),
                pid=int(data["pid"]),
                acquired_at=str(data["acquired_at"]),
                expires_at=str(data["expires_at"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def active(self, now: datetime) -> LockInfo | None:
        info = self.read()
        if info is None:
            return None
        try:
            return None if info.expired(now) else info
        except ValueError:
            return None

    def acquire(self, run_id: str, now: datetime) -> LockInfo:
        """Take the lease; re-entrant for the same ``run_id``; breaks expired leases."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            info = LockInfo(
                run_id=run_id,
                pid=os.getpid(),
                acquired_at=utc_iso(now),
                expires_at=utc_iso(now + self.ttl),
            )
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                current = self.active(now)
                if current is not None:
                    if current.run_id == run_id:
                        return current
                    raise LockHeldError(current) from None
                self._break_stale()
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(asdict(info), handle, sort_keys=True)
            return info
        current = self.read()
        if current is not None:
            raise LockHeldError(current)
        raise RuntimeError(f"could not acquire {self.path}")

    def _break_stale(self) -> None:
        # Renaming is atomic: if two processes race on a stale lock, only one rename succeeds.
        stale = self.path.with_name(f"{self.path.name}.stale-{secrets.token_hex(4)}")
        try:
            self.path.rename(stale)
        except FileNotFoundError:
            return
        stale.unlink(missing_ok=True)

    def release(self, run_id: str, *, force: bool = False) -> bool:
        """Remove the lock if it belongs to ``run_id`` (or unconditionally with ``force``)."""
        current = self.read()
        if current is None:
            existed = self.path.exists()
            self.path.unlink(missing_ok=True)
            return existed
        if current.run_id != run_id and not force:
            return False
        self.path.unlink(missing_ok=True)
        return True

    @contextmanager
    def hold(self, run_id: str, now: datetime) -> Iterator[LockInfo]:
        info = self.acquire(run_id, now)
        try:
            yield info
        finally:
            self.release(run_id)
