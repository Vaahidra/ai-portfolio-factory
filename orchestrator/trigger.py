"""Start the daily Claude Code cloud session at the drawn slot, without an idle runner.

1. :func:`schedule_next` sets the wait timer of the ``factory-slot`` GitHub environment to the
   minutes left before the slot (admin token), then dispatches ``fire.yml`` (``GITHUB_TOKEN``).
   It is called by ``chain`` (last step of ``fire.yml``, for tomorrow) and, as a safety net, by
   ``plan.yml`` (for today, only if the chain did not).
2. ``fire.yml``'s job targets that environment, so GitHub holds it until the timer expires;
   a job waiting on an environment does not occupy a runner.
3. When it starts, the job applies the guards, claims the run and calls
   :class:`CloudTaskTrigger`, which fires the Claude Code routine (beta API) whose stored
   prompt is ``prompts/daily_run.md``. The session runs on the Claude Max subscription.

Tokens are read from the environment, sent only in HTTP headers or the child ``GH_TOKEN``, and
never logged, printed or stored.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from orchestrator.config import Settings
from orchestrator.gh import MAX_WAIT_TIMER_MINUTES, GhClient, GhError, subprocess_runner
from orchestrator.randomizer import REASON_NO_TRIGGER, Slot

ROUTINE_FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{routine_id}/fire"
ANTHROPIC_BETA = "experimental-cc-routine-2026-04-01"
ANTHROPIC_VERSION = "2023-06-01"

#: Workflow run statuses of a fire job that has not started (``waiting`` = environment gate).
PENDING_RUN_STATUSES = ("waiting", "queued", "pending")

ROUTINE_ENV = "FACTORY_ROUTINE_ID"
TOKEN_ENV = "FACTORY_TRIGGER_TOKEN"  # noqa: S105 - environment variable name, not a secret
ADMIN_TOKEN_ENV = "FACTORY_ADMIN_TOKEN"  # noqa: S105 - environment variable name, not a secret

_ROUTINE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_TEXT_LENGTH = 1000


class TriggerError(RuntimeError):
    """The routine endpoint refused or could not be reached. Never contains the token."""


@dataclass(frozen=True)
class TriggerReceipt:
    backend: str
    fired: bool
    status_code: int | None = None
    session_id: str | None = None
    session_url: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "fired": self.fired,
            "status_code": self.status_code,
            "session_id": self.session_id,
            "session_url": self.session_url,
            "detail": self.detail,
        }


class RoutineTrigger(Protocol):
    @property
    def name(self) -> str: ...

    def fire(self, text: str) -> TriggerReceipt: ...


@dataclass(frozen=True)
class DryRunTrigger:
    """Reports what would be sent; used when the routine id or token is missing."""

    reason: str = "dry run"
    name: str = "dry_run"
    #: Set when the dry run is forced by a missing secret (never for an explicit ``--dry-run``):
    #: ``fire`` leaves it on the slot so the day ends ``skipped`` with that reason.
    code: str | None = None

    def fire(self, text: str) -> TriggerReceipt:
        return TriggerReceipt(self.name, fired=False, detail=f"{self.reason}; text: {text}")


@dataclass(frozen=True)
class CloudTaskTrigger:
    """Fire a Claude Code routine: ``POST /v1/claude_code/routines/{id}/fire`` (beta)."""

    routine_id: str
    token: str = field(repr=False)
    timeout: float = 30.0
    opener: Callable[..., Any] | None = field(default=None, repr=False, compare=False)
    name: str = "claude_code_routine"

    def __post_init__(self) -> None:
        if not _ROUTINE_ID.fullmatch(self.routine_id):
            raise TriggerError(f"{ROUTINE_ENV} has an unexpected format")
        if not self.token:
            raise TriggerError(f"{TOKEN_ENV} is empty")

    @property
    def url(self) -> str:
        return ROUTINE_FIRE_URL.format(routine_id=self.routine_id)

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "anthropic-beta": ANTHROPIC_BETA,
            "anthropic-version": ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }

    def fire(self, text: str) -> TriggerReceipt:
        """Start a session of the routine; ``text`` is extra context for its stored prompt."""
        request = urllib.request.Request(  # noqa: S310 - fixed https:// endpoint
            self.url,
            data=json.dumps({"text": text[:MAX_TEXT_LENGTH]}).encode("utf-8"),
            method="POST",
            headers=self.headers(),
        )
        opener = self.opener or urllib.request.urlopen
        try:
            with opener(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", 200))
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise TriggerError(f"routine endpoint answered HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TriggerError(f"routine endpoint unreachable: {reason}") from None
        if not 200 <= status < 300:
            raise TriggerError(f"routine endpoint answered HTTP {status}")
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise TriggerError("routine endpoint returned invalid JSON") from None
        if not isinstance(payload, dict) or payload.get("type") != "routine_fire":
            raise TriggerError("unexpected routine response (type is not routine_fire)")
        session_id = payload.get("claude_code_session_id")
        session_url = payload.get("claude_code_session_url")
        return TriggerReceipt(
            self.name,
            fired=True,
            status_code=status,
            session_id=str(session_id) if session_id else None,
            session_url=str(session_url) if session_url else None,
            detail="session started",
        )


def routine_from_env(env: Mapping[str, str] | None = None) -> RoutineTrigger:
    """:class:`CloudTaskTrigger` when id and token are set, else :class:`DryRunTrigger`."""
    source = os.environ if env is None else env
    routine_id = source.get(ROUTINE_ENV, "").strip()
    token = source.get(TOKEN_ENV, "").strip()
    if not routine_id or not token:
        return DryRunTrigger(
            reason=f"dry run: {ROUTINE_ENV} or {TOKEN_ENV} is not configured",
            code=REASON_NO_TRIGGER,
        )
    return CloudTaskTrigger(routine_id=routine_id, token=token)


def routine_text(run: Mapping[str, Any], slot_time: str, timezone: str) -> str:
    """Short context sent with the fire request (the routine prompt is daily_run.md)."""
    task = run.get("task") or {}
    title = task.get("title", "?") if isinstance(task, Mapping) else "?"
    return (
        f"ai-portfolio-factory daily run {run.get('date')} (slot {slot_time} {timezone}). "
        f'Target: {run.get("repo")}, task: "{title}", branch {run.get("branch")}. '
        "The run is already claimed: run `uv run python -m orchestrator sync pull` then "
        "`next` (expected status: resumed), read state/brief.md and follow "
        "prompts/daily_run.md."
    )[:MAX_TEXT_LENGTH]


# ------------------------------------------------------------------ scheduling


@dataclass(frozen=True)
class GitHubScheduler:
    """The two GitHub calls of the plan workflow, each with its own credentials."""

    repo: str
    environment: str
    workflow: str
    actions: GhClient
    admin: GhClient | None = None

    def set_wait_timer(self, minutes: int) -> None:
        if self.admin is None:
            raise GhError(f"{ADMIN_TOKEN_ENV} is not configured")
        self.admin.set_environment_wait_timer(self.repo, self.environment, minutes)

    def dispatch(self, day: date) -> None:
        self.actions.dispatch_workflow(self.repo, self.workflow, {"date": day.isoformat()})

    def pending_fire_runs(self) -> list[dict[str, Any]]:
        """Fire runs that were dispatched and have not started yet (waiting, queued, pending).

        The run that is calling is ``in_progress`` and never counted. Used to keep a single
        pending fire job: the wait timer belongs to the environment, not to a run.
        """
        return self.actions.workflow_runs(self.repo, self.workflow, PENDING_RUN_STATUSES)


def admin_gh_from_env(env: Mapping[str, str] | None = None) -> GhClient | None:
    """``gh`` client authenticated with ``FACTORY_ADMIN_TOKEN``, or ``None`` when it is not set."""
    source = os.environ if env is None else env
    admin_token = source.get(ADMIN_TOKEN_ENV, "").strip()
    return GhClient(subprocess_runner(token=admin_token)) if admin_token else None


def github_scheduler_from_env(
    settings: Settings, env: Mapping[str, str] | None = None
) -> GitHubScheduler:
    """Admin client from ``FACTORY_ADMIN_TOKEN``; dispatch client from the ambient ``gh`` auth."""
    return GitHubScheduler(
        repo=settings.github.factory_repo,
        environment=settings.trigger.environment,
        workflow=settings.trigger.fire_workflow,
        actions=GhClient(),
        admin=admin_gh_from_env(env),
    )


@dataclass(frozen=True)
class ScheduleReceipt:
    dispatched: bool
    wait_timer_minutes: int | None
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatched": self.dispatched,
            "wait_timer_minutes": self.wait_timer_minutes,
            "warning": self.warning,
        }


def schedule_next(
    slot: Slot,
    *,
    delay_minutes: int,
    scheduler: GitHubScheduler,
    fallback: str = "dispatch",
) -> ScheduleReceipt:
    """Arrange for ``fire.yml`` to start at ``slot``: wait timer first, then dispatch.

    The backend, left open in the first version ("cloud scheduled task or GitHub Actions"), is
    GitHub Actions: an environment wait timer, so no runner idles until the slot.

    Without the admin token the timer cannot be set: ``dispatch`` fires right away (no random
    time that day, and a timer left from a previous day still applies), ``skip`` does nothing.
    """
    delay = min(max(delay_minutes, 0), MAX_WAIT_TIMER_MINUTES)
    if scheduler.admin is None:
        if fallback == "skip":
            return ScheduleReceipt(
                False, None, f"{ADMIN_TOKEN_ENV} missing: fire.yml not dispatched (policy: skip)"
            )
        scheduler.dispatch(slot.day)
        return ScheduleReceipt(
            True,
            None,
            f"{ADMIN_TOKEN_ENV} missing: fire.yml dispatched without a wait timer, the run "
            "starts now instead of at the random slot",
        )
    scheduler.set_wait_timer(delay)
    scheduler.dispatch(slot.day)
    return ScheduleReceipt(True, delay)
