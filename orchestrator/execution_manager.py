"""Coordinate a daily run: plan the slot, pick project and task, write the brief, record.

Every decision here is deterministic Python. The only "intelligence" is the Claude Code session
that later executes the brief.

Daily flow: ``fire`` reserves today's run and starts the cloud session; ``chain`` (last step of
the fire workflow) draws tomorrow's slot, sets the wait timer and dispatches tomorrow's fire
workflow; ``schedule`` (plan workflow, once a day) is only the safety net that restarts a broken
chain; the session's ``next`` claims the reserved run, writes the brief and works; ``record``
closes the run.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from agents.developer import branch_name
from agents.providers import Provider, ProviderError, build_provider
from agents.researcher import watch_relevance_prompt
from orchestrator.brief import RunContext, render_brief
from orchestrator.budget import (
    OUTCOMES,
    BudgetGuard,
    Ledger,
    LockHeldError,
    RunLock,
    UsageRecord,
)
from orchestrator.config import (
    FactoryPaths,
    Project,
    Settings,
    load_projects,
    load_settings,
)
from orchestrator.gh import GhClient, GhError
from orchestrator.pr_cleanup import clean_factory_prs
from orchestrator.project_selector import (
    ProjectCandidate,
    RunRecord,
    ScoredProject,
    rank_projects,
)
from orchestrator.randomizer import TERMINAL_STATUSES, DailyScheduler, PlanDecision, Slot
from orchestrator.state_sync import SyncError
from orchestrator.storage import (
    parse_iso,
    read_json,
    read_json_list,
    read_json_object,
    utc_iso,
    write_json,
    write_text_atomic,
)
from orchestrator.task_manager import (
    Roadmap,
    RoadmapError,
    RoadmapTask,
    available_tasks,
    load_roadmap,
    pick_task,
)
from orchestrator.trigger import (
    DryRunTrigger,
    GitHubScheduler,
    RoutineTrigger,
    TriggerError,
    routine_text,
    schedule_next,
)
from orchestrator.watch import build_digest, fetch_all, snapshot

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_STOP = 3  # nothing to do now (not due, disabled, limit reached, no task...)
EXIT_REFUSED = 4  # a guard refused (budget, mode, lock)

STATUS_FOR_OUTCOME = {
    "success": "done",
    "failed": "failed",
    "aborted": "failed",
    "skipped": "skipped",
}

ProviderFactory = Callable[[str, Settings, BudgetGuard, date], Provider]


class UsageError(ValueError):
    """The command was called with inconsistent arguments."""


@dataclass(frozen=True)
class CommandResult:
    status: str
    payload: Mapping[str, Any]
    exit_code: int = EXIT_OK

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, **self.payload}


@dataclass(frozen=True)
class Selection:
    project: Project | None
    task: RoadmapTask | None
    roadmap: Roadmap | None
    selected: ScoredProject | None
    ranking: tuple[ScoredProject, ...]
    skipped: tuple[tuple[str, str], ...]


class ExecutionManager:
    """Facade used by the CLI. All collaborators are injectable for tests."""

    def __init__(
        self,
        paths: FactoryPaths,
        settings: Settings,
        projects: Sequence[Project],
        *,
        gh: GhClient | None = None,
        rng: random.Random | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self.paths = paths
        self.settings = settings
        self.projects = tuple(projects)
        self.gh = gh or GhClient()
        self.tz = settings.tz
        self.ledger = Ledger(paths.ledger_file)
        self.guard = BudgetGuard(settings, self.ledger)
        self.lock = RunLock.for_settings(paths.lock_file, settings)
        self.scheduler = DailyScheduler(
            paths.schedule_file,
            tz=self.tz,
            window=settings.window,
            min_gap_minutes=settings.min_gap_minutes,
            rng=rng,
        )
        self._provider_factory: ProviderFactory = provider_factory or build_provider

    @classmethod
    def from_paths(cls, paths: FactoryPaths, **kwargs: Any) -> ExecutionManager:
        return cls(paths, load_settings(paths), load_projects(paths), **kwargs)

    # ------------------------------------------------------------------ helpers

    def _local(self, now: datetime) -> datetime:
        if now.tzinfo is None:
            raise ValueError("`now` must be timezone-aware")
        return now.astimezone(self.tz)

    def _current_run(self) -> dict[str, Any] | None:
        data = read_json(self.paths.current_run_file, None)
        return data if isinstance(data, dict) and data.get("run_id") else None

    def _history(self) -> list[dict[str, Any]]:
        return [item for item in read_json_list(self.paths.history_file) if isinstance(item, dict)]

    def _run_records(self) -> list[RunRecord]:
        records: list[RunRecord] = []
        for entry in self._history():
            try:
                records.append(RunRecord(str(entry["project"]), date.fromisoformat(entry["date"])))
            except (KeyError, TypeError, ValueError):
                continue
        return records

    # --------------------------------------------------------------------- plan

    def plan(self, now: datetime, day: date | None = None) -> CommandResult:
        """Draw (or show) the slot of ``day``; never draws while the kill switch is engaged."""
        if not self.settings.enabled:
            existing = self.scheduler.get(day or self._local(now).date())
            return CommandResult(
                "disabled",
                {
                    "message": "kill switch engaged: no slot drawn",
                    "slot": existing.to_dict() if existing else None,
                },
            )
        decision = self.scheduler.plan(now, day)
        return CommandResult("ok", decision.to_dict(self.tz))

    # --------------------------------------------------------------------- next

    def next(self, now: datetime, *, force: bool = False) -> CommandResult:
        """Claim today's run: select project and task, write ``state/brief.md``, take the lock.

        A run reserved by ``fire`` is taken over by the session it started: same run id, same
        brief, no new selection (so no GitHub call), and no wait for the slot once fired.
        """
        local_now = self._local(now)
        today = local_now.date()
        stop = self._check_enabled()
        if stop is not None:
            return stop

        current = self._current_run()
        if current is not None and current.get("date") == today.isoformat():
            lease = self.lock.active(now)
            if lease is not None and lease.run_id == current["run_id"]:
                return CommandResult("resumed", current)

        slot = self.scheduler.get(today)
        reservation = self._reservation(today, slot)
        if reservation is None:
            stop = self._check_slot_open(today)
            if stop is not None:
                return stop
        stop = self._check_run_guards(today)
        if stop is not None:
            return stop

        decision = self.scheduler.plan(now)
        fired = slot is not None and slot.fired_at is not None
        if not (decision.due or force or (reservation is not None and fired)):
            return CommandResult(
                "not_due",
                {"message": "the slot has not been reached yet", "slot": decision.to_dict(self.tz)},
                EXIT_STOP,
            )

        run_id = str(reservation["run_id"]) if reservation else f"{today:%Y%m%d}-{local_now:%H%M}"
        try:
            self.lock.acquire(run_id, now)
        except LockHeldError as exc:
            return CommandResult("locked", {"message": str(exc)}, EXIT_REFUSED)
        try:
            if reservation is not None:
                return self._take_over(now, today, reservation)
            return self._start_run(now, local_now, run_id)
        except BaseException:
            self.lock.release(run_id)
            raise

    def _reservation(self, today: date, slot: Slot | None) -> dict[str, Any] | None:
        """The run ``fire`` prepared for today, if no session has claimed it yet."""
        if (
            slot is None
            or slot.run_id is None
            or slot.claimed_at is not None
            or slot.status not in {"planned", "running"}
            or not self.paths.brief_file.exists()
        ):
            return None
        data = read_json(self.paths.reserved_run_file, None)
        if not isinstance(data, dict):
            return None
        task = data.get("task")
        valid = (
            data.get("run_id") == slot.run_id
            and data.get("date") == today.isoformat()
            and all(isinstance(data.get(key), str) for key in ("project", "repo", "branch"))
            and isinstance(task, dict)
            and isinstance(task.get("title"), str)
        )
        return data if valid else None

    def _take_over(self, now: datetime, today: date, reservation: dict[str, Any]) -> CommandResult:
        write_json(self.paths.current_run_file, reservation)
        self.scheduler.update(
            today,
            now,
            status="running",
            run_id=str(reservation["run_id"]),
            project=str(reservation["project"]),
            task=str(reservation["task"]["title"]),
            claimed_at=utc_iso(now),
            error=None,
        )
        return CommandResult("ready", {**reservation, "taken_over": True})

    def _check_enabled(self) -> CommandResult | None:
        enabled = self.guard.check_enabled()
        if not enabled.allowed:
            return CommandResult("disabled", {"message": enabled.message}, EXIT_STOP)
        return None

    def _check_slot_open(self, today: date) -> CommandResult | None:
        """Stop when today's run already started or ended."""
        slot = self.scheduler.get(today)
        if slot is not None and slot.status == "running":
            return CommandResult(
                "already_running",
                {
                    "message": "today's run was started by another session; if it crashed, "
                    "close it with `record --outcome failed --notes ...`",
                    "run_id": slot.run_id,
                    "session_url": slot.session_url,
                },
                EXIT_STOP,
            )
        if slot is not None and slot.status in TERMINAL_STATUSES:
            return CommandResult(
                f"already_{slot.status}",
                {"message": f"today's slot is already {slot.status}"},
                EXIT_STOP,
            )
        return None

    def _check_run_guards(self, today: date) -> CommandResult | None:
        """Daily run limit, budget/mode guard, and an executor able to use tools."""
        runs = self.guard.check_daily_runs(today)
        if not runs.allowed:
            return CommandResult("limit_reached", {"message": runs.message}, EXIT_STOP)
        mode = self.guard.check_mode(today)
        if not mode.allowed:
            return CommandResult(
                "refused", {"code": mode.code, "message": mode.message}, EXIT_REFUSED
            )
        executor = self._provider_factory(self.settings.mode, self.settings, self.guard, today)
        if not executor.supports_tools:
            return CommandResult(
                "refused",
                {
                    "code": "mode_unsupported",
                    "message": f"{self.settings.mode} is a text-only provider: it cannot clone, "
                    "edit, test and open pull requests. Use mode: claude_code_session.",
                },
                EXIT_REFUSED,
            )
        return None

    def _skip_without_task(
        self, now: datetime, today: date, run_id: str, selection: Selection
    ) -> CommandResult:
        note = "; ".join(f"{name}: {reason}" for name, reason in selection.skipped)
        note = ("no eligible task. " + note)[:500]
        self.ledger.append(
            UsageRecord(
                timestamp=utc_iso(now),
                date=today.isoformat(),
                outcome="skipped",
                mode=self.settings.mode,
                run_id=run_id,
                model=self.settings.model,
                note=note,
            )
        )
        self.scheduler.update(today, now, status="skipped", run_id=run_id, note=note)
        return CommandResult(
            "no_task",
            {"message": note, "skipped": [list(item) for item in selection.skipped]},
            EXIT_STOP,
        )

    def _prepare(
        self, now: datetime, local_now: datetime, run_id: str
    ) -> tuple[CommandResult, dict[str, Any]]:
        """Select project and task and write ``state/brief.md``.

        Returns the command result (``ready`` or ``no_task``) and the run record to persist.
        """
        today = local_now.date()
        selection = self.select(today)
        if (
            selection.task is None
            or selection.project is None
            or selection.roadmap is None
            or selection.selected is None
        ):
            return self._skip_without_task(now, today, run_id, selection), {}

        project, task = selection.project, selection.task
        run = RunContext(
            run_id=run_id,
            day=today,
            started_at=local_now,
            deadline=local_now + timedelta(minutes=self.settings.max_runtime_minutes),
            project=project,
            task=task,
            roadmap=selection.roadmap,
            branch=branch_name(self.settings.github.branch_prefix, today, task.slug),
            base_branch=project.base_branch or self.settings.github.base_branch,
            selected=selection.selected,
            ranking=selection.ranking,
            skipped=selection.skipped,
        )
        notes, provider_name = self._research_notes(run, now)
        if notes:
            run = replace(run, research_notes=notes, research_provider=provider_name)
        self.paths.work_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            self.paths.brief_file, render_brief(run, self.settings, self.paths.prompts_dir)
        )
        payload: dict[str, Any] = {
            "run_id": run_id,
            "date": today.isoformat(),
            "project": project.name,
            "repo": project.repo,
            "base_branch": run.base_branch,
            "branch": run.branch,
            "task": task.to_dict(),
            "started_at": utc_iso(now),
            "deadline": run.deadline.isoformat(),
            "mode": self.settings.mode,
            "model": self.settings.model,
            "score": run.selected.score.to_dict(),
            "brief_path": "state/brief.md",
            "watch_path": "state/watch.md",
        }
        result = CommandResult(
            "ready",
            {
                **payload,
                "ranking": [
                    {"project": item.name, "score": round(item.score.total, 4)}
                    for item in selection.ranking
                ],
                "skipped": [list(item) for item in selection.skipped],
            },
        )
        return result, payload

    def _start_run(self, now: datetime, local_now: datetime, run_id: str) -> CommandResult:
        """Prepare a run and claim it for this session (the lock is already held)."""
        result, payload = self._prepare(now, local_now, run_id)
        if result.status != "ready":
            self.lock.release(run_id)
            return result
        write_json(self.paths.current_run_file, payload)
        self.scheduler.update(
            local_now.date(),
            now,
            status="running",
            run_id=run_id,
            project=payload["project"],
            task=payload["task"]["title"],
            claimed_at=utc_iso(now),
            error=None,
        )
        return result

    def select(self, today: date) -> Selection:
        """Load every roadmap, drop projects without an available task, rank the rest."""
        history = self._run_records()
        candidates: list[ProjectCandidate] = []
        details: dict[str, tuple[Project, Roadmap, list[RoadmapTask]]] = {}
        skipped: list[tuple[str, str]] = []
        for project in self.projects:
            if not project.enabled:
                skipped.append((project.name, "disabled in projects.yaml"))
                continue
            try:
                roadmap = load_roadmap(project, self.gh)
            except RoadmapError as exc:
                skipped.append((project.name, str(exc)))
                continue
            branches: list[str] = []
            if project.local_roadmap is None:  # offline mode does not check pull requests
                try:
                    branches = self.gh.open_pr_branches(project.repo)
                except (GhError, ValueError) as exc:
                    skipped.append((project.name, f"cannot list open pull requests: {exc}"))
                    continue
            available = available_tasks(roadmap, branches)
            if not available:
                reason = (
                    "roadmap has no open task"
                    if not roadmap.open_tasks
                    else "every open task already has an open pull request"
                )
                skipped.append((project.name, reason))
                continue
            candidates.append(
                ProjectCandidate(
                    project.name, project.priority, roadmap.completion_ratio, len(available)
                )
            )
            details[project.name] = (project, roadmap, available)

        ranking = rank_projects(candidates, history, today=today, weights=self.settings.selection)
        if not ranking:
            return Selection(None, None, None, None, (), tuple(skipped))
        best = ranking[0]
        project, roadmap, available = details[best.name]
        return Selection(
            project, pick_task(available), roadmap, best, tuple(ranking), tuple(skipped)
        )

    def _research_notes(self, run: RunContext, now: datetime) -> tuple[str | None, str]:
        """Optional pre-research by a text-only provider; never blocks the run."""
        name = self.settings.research_provider
        if name == "session" or not self.paths.watch_md_file.exists():
            return None, name
        digest = self.paths.watch_md_file.read_text(encoding="utf-8")
        prompt = watch_relevance_prompt(run.task.title, ", ".join(run.project.themes), digest)
        try:
            provider = self._provider_factory(name, self.settings, self.guard, run.day)
            completion = provider.complete(prompt, max_tokens=300)
        except ProviderError as exc:
            logger.warning("research provider %s skipped: %s", name, exc)
            return f"_Research provider `{name}` skipped: {exc}._", name
        if provider.metered:
            self.ledger.append(
                UsageRecord(
                    timestamp=utc_iso(now),
                    date=run.day.isoformat(),
                    outcome="success",
                    mode=name,
                    kind="api_call",
                    run_id=run.run_id,
                    project=run.project.name,
                    model=self.settings.model,
                    tokens_in=completion.tokens_in,
                    tokens_out=completion.tokens_out,
                    est_cost_eur=completion.est_cost_eur,
                    note="research notes",
                )
            )
        return completion.text or None, name

    # ------------------------------------------------------------------- record

    def record(
        self,
        now: datetime,
        outcome: str,
        *,
        pr_url: str | None = None,
        notes: str | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_eur: float | None = None,
        duration_s: float | None = None,
        project: str | None = None,
        task: str | None = None,
    ) -> CommandResult:
        """Close the run: ledger, history, schedule, lock, then draw tomorrow's slot."""
        if outcome not in OUTCOMES:
            raise UsageError(f"outcome must be one of {', '.join(OUTCOMES)}")
        if pr_url is not None and not pr_url.startswith("https://github.com/"):
            raise UsageError("--pr-url must be a https://github.com/... pull request URL")
        for label, value in (("tokens-in", tokens_in), ("tokens-out", tokens_out)):
            if value is not None and value < 0:
                raise UsageError(f"--{label} must be >= 0")
        if cost_eur is not None and cost_eur < 0:
            raise UsageError("--cost-eur must be >= 0")
        if project is not None and project not in {p.name for p in self.projects}:
            raise UsageError(f"unknown project: {project!r}")

        local_now = self._local(now)
        current = self._current_run()
        if current is None and outcome != "skipped" and project is None:
            raise UsageError("no active run (state/current_run.json is missing): pass --project")
        run_id = str(current["run_id"]) if current else f"{local_now:%Y%m%d-%H%M}-manual"
        day = date.fromisoformat(current["date"]) if current else local_now.date()
        project_name = project or (str(current["project"]) if current else None)
        task_info = current.get("task", {}) if current else {}
        task_title = task or (str(task_info.get("title")) if task_info else None)
        if duration_s is None and current and current.get("started_at"):
            duration_s = max((now - parse_iso(str(current["started_at"]))).total_seconds(), 0.0)
        note = notes.strip()[:300] if notes else None

        self.ledger.append(
            UsageRecord(
                timestamp=utc_iso(now),
                date=day.isoformat(),
                outcome=outcome,
                mode=self.settings.mode,
                run_id=run_id,
                project=project_name,
                task=task_title,
                model=self.settings.model,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                est_cost_eur=cost_eur or 0.0,
                duration_s=None if duration_s is None else round(duration_s, 1),
                pr_url=pr_url,
                note=note,
            )
        )
        if outcome != "skipped" and project_name:
            history = self._history()
            history.append(
                {
                    "run_id": run_id,
                    "date": day.isoformat(),
                    "project": project_name,
                    "task": task_title,
                    "task_slug": task_info.get("slug") if task_info else None,
                    "branch": current.get("branch") if current else None,
                    "outcome": outcome,
                    "pr_url": pr_url,
                    "duration_s": None if duration_s is None else round(duration_s, 1),
                    "recorded_at": utc_iso(now),
                }
            )
            write_json(self.paths.history_file, history)
        slot = self.scheduler.update(
            day,
            now,
            status=STATUS_FOR_OUTCOME[outcome],
            run_id=run_id,
            project=project_name,
            task=task_title,
            note=note,
        )
        released = self.lock.release(run_id)
        self.paths.current_run_file.unlink(missing_ok=True)
        tomorrow = self.scheduler.plan(now, local_now.date() + timedelta(days=1))
        overran = duration_s is not None and self.guard.runtime_exceeded(duration_s)
        return CommandResult(
            "recorded",
            {
                "run_id": run_id,
                "date": day.isoformat(),
                "outcome": outcome,
                "slot_status": slot.status,
                "project": project_name,
                "duration_s": None if duration_s is None else round(duration_s, 1),
                "overran": overran,
                "lock_released": released,
                "next_slot": tomorrow.to_dict(self.tz),
            },
        )

    # ------------------------------------------------------------------- status

    def status(self, now: datetime) -> CommandResult:
        local_now = self._local(now)
        today = local_now.date()
        today_slot = self.scheduler.get(today)
        tomorrow_slot = self.scheduler.get(today + timedelta(days=1))
        lease = self.lock.active(now)
        records = self.ledger.records()
        month = today.strftime("%Y-%m")
        return CommandResult(
            "ok",
            {
                "now": local_now.isoformat(),
                "enabled": self.settings.enabled,
                "mode": self.settings.mode,
                "model": self.settings.model,
                "guard": self.guard.authorize_run(today).message,
                "today": today_slot.to_dict() if today_slot else None,
                "tomorrow": tomorrow_slot.to_dict() if tomorrow_slot else None,
                "lock": lease.__dict__ if lease else None,
                "current_run": self._current_run(),
                "runs_today": self.ledger.runs_on(today),
                "api_spent_today_eur": round(self.ledger.spent_on(today), 4),
                "api_spent_month_eur": round(self.ledger.spent_in_month(today), 4),
                "runs_this_month": sum(
                    1 for r in records if r.date.startswith(month) and r.kind == "run"
                ),
                "recent_history": self._history()[-5:],
            },
        )

    # -------------------------------------------------------------------- watch

    def watch(self, now: datetime, max_age_hours: float | None = None) -> CommandResult:
        """Refresh ``state/watch.md`` unless the previous digest is recent enough."""
        snapshot_data = read_json_object(self.paths.watch_json_file)
        generated = snapshot_data.get("generated_at")
        if max_age_hours is not None and isinstance(generated, str):
            try:
                age = now - parse_iso(generated)
            except ValueError:
                age = timedelta.max
            if age < timedelta(hours=max_age_hours) and self.paths.watch_md_file.exists():
                return CommandResult("fresh", {"path": "state/watch.md", "generated_at": generated})
        previous = snapshot_data.get("latest", {})
        previous = previous if isinstance(previous, dict) else {}
        config = self.settings.watch
        results = fetch_all(self.gh, config.repos, config.releases_per_repo)
        errors = [{"repo": r.repo, "error": r.error} for r in results if r.error]
        if len(errors) == len(results):
            return CommandResult(
                "unavailable", {"message": "no repository could be queried", "errors": errors}
            )
        digest = build_digest(
            results,
            today=self._local(now).date(),
            previous={str(k): str(v) for k, v in previous.items()},
            max_lines=config.max_lines,
        )
        write_text_atomic(self.paths.watch_md_file, digest)
        write_json(
            self.paths.watch_json_file,
            {"generated_at": utc_iso(now), "latest": snapshot(results, previous)},
        )
        return CommandResult(
            "ok",
            {
                "path": "state/watch.md",
                "lines": digest.count("\n"),
                "repos": len(results),
                "errors": errors,
            },
        )

    # ----------------------------------------------------------------- schedule

    def schedule(
        self,
        now: datetime,
        *,
        github: GitHubScheduler | None = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> CommandResult:
        """Safety net (plan workflow, once a day): dispatch today's fire if the chain did not.

        Normally ``chain`` (end of the previous ``fire.yml``) already dispatched today, so this
        does nothing. It dispatches only when today has no ``dispatched_at`` and no fire run is
        pending on GitHub; ``force`` skips both checks (manual restart). The delay is the whole
        minutes left before the slot, or 0 when it has passed. ``github`` is required unless
        ``dry_run``.
        """
        stop = self._check_enabled()
        if stop is not None:
            return stop
        closed = self.scheduler.close_stale_runs(now)
        missed = self.scheduler.close_missed_slots(now)
        decision = self.scheduler.plan(now)
        slot = decision.slot
        info: dict[str, Any] = {
            **decision.to_dict(self.tz),
            "closed_stale_runs": closed,
            "skipped_missed_slots": missed,
        }
        if slot.status != "planned":
            return CommandResult(decision.reason, info, EXIT_STOP)
        if slot.dispatched_at is not None and not force:
            return CommandResult(
                "already_dispatched",
                {
                    **info,
                    "message": "today's fire.yml is already dispatched (chain or earlier plan)",
                },
                EXIT_STOP,
            )
        expected = self._local(now) + timedelta(minutes=decision.delay_minutes)
        if dry_run:
            return CommandResult(
                "dry_run",
                {
                    **info,
                    "expected_start": expected.isoformat(timespec="minutes"),
                    "message": "dry run: no wait timer set, nothing dispatched",
                },
            )
        if github is None:
            raise UsageError("schedule needs a GitHub scheduler unless dry_run is set")
        return self._arrange(now, decision, info, expected, github, check_pending=not force)

    def chain(
        self,
        now: datetime,
        *,
        github: GitHubScheduler | None = None,
        dry_run: bool = False,
    ) -> CommandResult:
        """End of ``fire.yml``: draw tomorrow's slot, set the wait timer, dispatch tomorrow's fire.

        This is what keeps the daily cycle independent of the punctuality of a cron. Idempotent:
        a day that already has ``dispatched_at`` is left alone. Without the admin token nothing
        is dispatched (a dispatch without a timer would start tomorrow's job today and loop):
        the daily safety net of ``plan.yml`` takes over.
        """
        stop = self._check_enabled()
        if stop is not None:
            return stop
        closed = self.scheduler.close_stale_runs(now)
        missed = self.scheduler.close_missed_slots(now)
        tomorrow = self._local(now).date() + timedelta(days=1)
        decision = self.scheduler.plan(now, tomorrow)
        slot = decision.slot
        info: dict[str, Any] = {
            **decision.to_dict(self.tz),
            "closed_stale_runs": closed,
            "skipped_missed_slots": missed,
        }
        if slot.status != "planned":
            return CommandResult(f"already_{slot.status}", info, EXIT_STOP)
        if slot.dispatched_at is not None:
            return CommandResult(
                "already_dispatched",
                {**info, "message": f"{tomorrow.isoformat()} is already dispatched"},
                EXIT_STOP,
            )
        if decision.delay_minutes <= 0:  # cannot happen for a future date; never dispatch now
            message = f"slot of {tomorrow.isoformat()} is not in the future: chain refused"
            return CommandResult("error", {**info, "message": message}, EXIT_ERROR)
        expected = self._local(now) + timedelta(minutes=decision.delay_minutes)
        if dry_run:
            return CommandResult(
                "dry_run",
                {
                    **info,
                    "expected_start": expected.isoformat(timespec="minutes"),
                    "message": "dry run: no wait timer set, nothing dispatched",
                },
            )
        if github is None:
            raise UsageError("chain needs a GitHub scheduler unless dry_run is set")
        if github.admin is None:
            return CommandResult(
                "no_admin_token",
                {
                    **info,
                    "message": "FACTORY_ADMIN_TOKEN is not set: tomorrow is not chained, the "
                    "daily plan.yml safety net will dispatch it",
                },
                EXIT_STOP,
            )
        return self._arrange(now, decision, info, expected, github, check_pending=True)

    def _arrange(
        self,
        now: datetime,
        decision: PlanDecision,
        info: dict[str, Any],
        expected: datetime,
        github: GitHubScheduler,
        *,
        check_pending: bool,
    ) -> CommandResult:
        """Set the wait timer and dispatch ``fire.yml`` for ``decision.slot``, then record it.

        A fire job still waiting on the environment (``waiting``, ``queued``, ``pending``) stops
        everything before the timer is touched: the timer belongs to the environment, so
        changing it under a waiting job could move that job's start.
        """
        slot = decision.slot
        try:
            pending = github.pending_fire_runs() if check_pending else []
            if pending:
                return CommandResult(
                    "fire_pending",
                    {
                        **info,
                        "pending_runs": [run.get("id") for run in pending],
                        "message": "a fire run is already waiting: nothing dispatched, the "
                        "wait timer is left untouched",
                    },
                    EXIT_STOP,
                )
            receipt = schedule_next(
                slot,
                delay_minutes=decision.delay_minutes,
                scheduler=github,
                fallback=self.settings.trigger.fallback,
            )
        except (GhError, ValueError) as exc:
            message = f"schedule failed: {exc}"[:300]
            self.scheduler.update(slot.day, now, error=message)
            return CommandResult("error", {**info, "message": message}, EXIT_ERROR)
        payload = {**info, **receipt.to_dict()}
        if not receipt.dispatched:
            self.scheduler.update(slot.day, now, note=receipt.warning)
            return CommandResult("not_dispatched", payload, EXIT_STOP)
        self.scheduler.update(
            slot.day,
            now,
            dispatched_at=utc_iso(now),
            wait_timer_minutes=receipt.wait_timer_minutes,
            error=None,
        )
        if receipt.wait_timer_minutes is not None:
            payload["expected_start"] = expected.isoformat(timespec="minutes")
        return CommandResult("scheduled", payload)

    # ---------------------------------------------------------------- clean-prs

    def clean_prs(self, *, admin: GhClient | None, dry_run: bool = False) -> CommandResult:
        """Strip the platform footer from open ``factory/`` pull requests of every project."""
        if admin is None and not dry_run:
            return CommandResult(
                "no_admin_token",
                {"message": "FACTORY_ADMIN_TOKEN is not set: pull requests left as they are"},
                EXIT_STOP,
            )
        reports = clean_factory_prs(
            admin or self.gh,
            [project.repo for project in self.projects],
            self.settings.github.branch_prefix,
            dry_run=dry_run,
        )
        failed = [report for report in reports if report.error]
        payload = {
            "dry_run": dry_run,
            "cleaned": sum(len(report.cleaned) for report in reports),
            "repos": [report.to_dict() for report in reports],
        }
        if failed:
            return CommandResult("partial", payload, EXIT_ERROR)
        return CommandResult("dry_run" if dry_run else "ok", payload)

    # --------------------------------------------------------------------- fire

    def fire(
        self,
        now: datetime,
        day: date,
        *,
        routine: RoutineTrigger,
        publish: Callable[[str], object] | None = None,
    ) -> CommandResult:
        """Fire workflow (at the slot): guards, reserve the run, start the cloud session.

        No slot-time check: the environment wait timer already decided when to start, and a
        manual dispatch is a deliberate decision. The reservation (brief, run record, run id on
        the slot) is published with ``publish`` *before* the routine is called, so the session
        always finds it; the slot only becomes ``running`` once the routine accepted the call,
        so a failed call leaves it ``planned`` for a retry.
        """
        local_now = self._local(now)
        today = local_now.date()
        if day != today:
            return CommandResult(
                "stale_dispatch",
                {"message": f"dispatched for {day.isoformat()}, today is {today.isoformat()}"},
                EXIT_STOP,
            )
        stop = (
            self._check_enabled() or self._check_slot_open(today) or self._check_run_guards(today)
        )
        if stop is not None:
            return stop
        lease = self.lock.active(now)
        if lease is not None:
            return CommandResult(
                "locked", {"message": f"run {lease.run_id} holds the local lock"}, EXIT_REFUSED
            )
        slot = self.scheduler.plan(now).slot  # drawn on the fly for a manual dispatch
        slot_time = slot.start.strftime("%H:%M")
        run_id = f"{today:%Y%m%d}-{local_now:%H%M}"

        if isinstance(routine, DryRunTrigger):
            if routine.code is not None and slot.status == "planned":
                # Leave the reason on the slot: the day ends `skipped` with it (never `planned`).
                self.scheduler.update(today, now, note=routine.code)
            return self._fire_preview(today, slot_time, run_id, routine)

        result, payload = self._prepare(now, local_now, run_id)
        if result.status != "ready":
            return result
        text = routine_text(payload, slot_time, self.settings.timezone)
        summary: dict[str, Any] = {
            "date": today.isoformat(),
            "time": slot_time,
            "run_id": run_id,
            "project": payload["project"],
            "repo": payload["repo"],
            "branch": payload["branch"],
            "task": payload["task"]["title"],
            "text": text,
        }
        write_json(self.paths.reserved_run_file, payload)
        self.scheduler.update(
            today,
            now,
            run_id=run_id,
            project=payload["project"],
            task=payload["task"]["title"],
            claimed_at=None,
            error=None,
        )
        if publish is not None:
            try:
                publish(f"chore(state): reserve {today.isoformat()} {slot_time}")
            except SyncError as exc:
                message = f"reservation not published, nothing fired: {exc}"[:300]
                self.scheduler.update(today, now, error=message)
                return CommandResult("error", {**summary, "message": message}, EXIT_ERROR)
        try:
            receipt = routine.fire(text)
        except TriggerError as exc:
            self.scheduler.update(today, now, error=f"fire failed: {exc}"[:300])
            return CommandResult("fire_failed", {**summary, "error": str(exc)}, EXIT_ERROR)
        updated = self.scheduler.update(
            today,
            now,
            status="running",
            fired_at=utc_iso(now),
            session_id=receipt.session_id,
            session_url=receipt.session_url,
        )
        return CommandResult(
            "fired", {**summary, "receipt": receipt.to_dict(), "slot": updated.to_dict()}
        )

    def _fire_preview(
        self, today: date, slot_time: str, run_id: str, routine: DryRunTrigger
    ) -> CommandResult:
        """Dry run: the selection and the text that would be sent; nothing is written."""
        selection = self.select(today)
        if selection.project is None or selection.task is None:
            return CommandResult(
                "dry_run",
                {
                    "message": "no eligible task: the real run would skip the day",
                    "skipped": [list(item) for item in selection.skipped],
                },
            )
        branch = branch_name(self.settings.github.branch_prefix, today, selection.task.slug)
        preview = {
            "date": today.isoformat(),
            "repo": selection.project.repo,
            "branch": branch,
            "task": selection.task.to_dict(),
        }
        text = routine_text(preview, slot_time, self.settings.timezone)
        return CommandResult(
            "dry_run",
            {
                "date": today.isoformat(),
                "time": slot_time,
                "run_id": run_id,
                "project": selection.project.name,
                "repo": selection.project.repo,
                "branch": branch,
                "task": selection.task.title,
                "text": text,
                "receipt": routine.fire(text).to_dict(),
            },
        )
