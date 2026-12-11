"""Coordinate a daily run: plan the slot, pick project and task, write the brief, record.

Every decision here is deterministic Python. The only "intelligence" is the Claude Code session
that later executes the brief.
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
from orchestrator.project_selector import (
    ProjectCandidate,
    RunRecord,
    ScoredProject,
    rank_projects,
)
from orchestrator.randomizer import TERMINAL_STATUSES, DailyScheduler
from orchestrator.state_sync import SyncError, push_state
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
    TriggerBackend,
    TriggerError,
    TriggerRequest,
    backend_from_env,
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
            retrigger_after=timedelta(minutes=settings.trigger.retrigger_after_minutes),
            max_trigger_attempts=settings.trigger.max_attempts,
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
        """Select today's project and task, write ``state/brief.md``, take the run lock."""
        local_now = self._local(now)
        today = local_now.date()
        enabled = self.guard.check_enabled()
        if not enabled.allowed:
            return CommandResult("disabled", {"message": enabled.message}, EXIT_STOP)

        current = self._current_run()
        if current is not None and current.get("date") == today.isoformat():
            lease = self.lock.active(now)
            if lease is not None and lease.run_id == current["run_id"]:
                return CommandResult("resumed", current)

        slot = self.scheduler.get(today)
        if slot is not None and slot.status == "running":
            return CommandResult(
                "already_running",
                {
                    "message": "today's run was started by another session; if it crashed, "
                    "close it with `record --outcome failed --notes ...`",
                    "run_id": slot.run_id,
                },
                EXIT_STOP,
            )
        if slot is not None and slot.status in TERMINAL_STATUSES:
            return CommandResult(
                f"already_{slot.status}",
                {"message": f"today's slot is already {slot.status}"},
                EXIT_STOP,
            )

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

        decision = self.scheduler.plan(now)
        if not decision.due and not force:
            return CommandResult(
                "not_due",
                {"message": "the slot has not been reached yet", "slot": decision.to_dict(self.tz)},
                EXIT_STOP,
            )

        run_id = f"{today:%Y%m%d}-{local_now:%H%M}"
        try:
            self.lock.acquire(run_id, now)
        except LockHeldError as exc:
            return CommandResult("locked", {"message": str(exc)}, EXIT_REFUSED)
        try:
            return self._start_run(now, local_now, run_id)
        except BaseException:
            self.lock.release(run_id)
            raise

    def _start_run(self, now: datetime, local_now: datetime, run_id: str) -> CommandResult:
        today = local_now.date()
        selection = self.select(today)
        if (
            selection.task is None
            or selection.project is None
            or selection.roadmap is None
            or selection.selected is None
        ):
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
            self.lock.release(run_id)
            return CommandResult(
                "no_task",
                {"message": note, "skipped": [list(item) for item in selection.skipped]},
                EXIT_STOP,
            )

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
        write_json(self.paths.current_run_file, payload)
        self.scheduler.update(
            today, now, status="running", run_id=run_id, project=project.name, task=task.title
        )
        return CommandResult(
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
        # Push-model hook: call trigger.schedule_next(tomorrow.slot) once such a backend exists.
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

    # ------------------------------------------------------------------ trigger

    def trigger(
        self,
        now: datetime,
        *,
        dry_run: bool = False,
        sync: bool = False,
        backend: TriggerBackend | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Poll-model tick: plan today's slot and fire the cloud session when it is due."""
        if not self.settings.enabled:
            return CommandResult("disabled", {"message": "kill switch engaged"})
        decision = self.scheduler.plan(now)
        slot_info = decision.to_dict(self.tz)
        if not decision.run_now:
            return CommandResult("waiting", {"slot": slot_info})
        slot = decision.slot
        request = TriggerRequest(
            day=slot.day,
            slot_time=slot.start.strftime("%H:%M"),
            reason=decision.reason,
            attempt=slot.trigger_attempts + 1,
            factory_repo=self.settings.github.factory_repo,
        )
        chosen = DryRunTrigger() if dry_run else (backend or backend_from_env(env))
        if isinstance(chosen, DryRunTrigger):
            return CommandResult(
                "dry_run", {"slot": slot_info, "receipt": chosen.fire(request).to_dict()}
            )
        self.scheduler.mark_triggered(slot.day, now)
        try:
            if sync:  # persist the claim before firing: a retried tick will not fire twice
                push_state(
                    self.paths.root,
                    self.settings.github.state_branch,
                    f"chore(state): trigger {slot.day.isoformat()} {request.slot_time}",
                )
            receipt = chosen.fire(request)
        except (TriggerError, SyncError) as exc:
            self.scheduler.mark_trigger_failed(slot.day, now, str(exc))
            return CommandResult(
                "trigger_failed", {"slot": slot_info, "error": str(exc)}, EXIT_ERROR
            )
        return CommandResult("fired", {"slot": slot_info, "receipt": receipt.to_dict()})
