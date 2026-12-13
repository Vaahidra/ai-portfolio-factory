"""Render ``state/brief.md``: the run facts plus the three role prompts, ready to execute."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from agents import ROLES
from agents.researcher import MAX_PLAN_LINES
from agents.reviewer import pr_sections_markdown, quality_gate
from orchestrator.config import Project, Settings
from orchestrator.project_selector import ScoredProject
from orchestrator.task_manager import Roadmap, RoadmapTask

OPEN_TASKS_PREVIEW = 3
MODE_LABELS = {
    "claude_code_session": "Claude Max subscription quota, no API billing",
    "anthropic_api": "metered Anthropic API",
}


@dataclass(frozen=True)
class RunContext:
    """Everything known about the run once the project and the task are chosen."""

    run_id: str
    day: date
    started_at: datetime
    deadline: datetime
    project: Project
    task: RoadmapTask
    roadmap: Roadmap
    branch: str
    base_branch: str
    selected: ScoredProject
    ranking: Sequence[ScoredProject] = ()
    skipped: Sequence[tuple[str, str]] = ()
    research_notes: str | None = None
    research_provider: str = "session"
    extra: dict[str, str] = field(default_factory=dict)


def _priority_label(task: RoadmapTask) -> str:
    return f"P{task.priority}" + ("" if task.tagged else " (default)")


def template_context(run: RunContext, settings: Settings) -> dict[str, str]:
    """Values available to ``prompts/*.md`` placeholders."""
    task = run.task
    themes = ", ".join(run.project.themes) or "none listed"
    return {
        "date": run.day.isoformat(),
        "run_id": run.run_id,
        "project": run.project.name,
        "repo": run.project.repo,
        "repo_owner": run.project.repo.split("/")[0],
        "repo_name": run.project.repo.split("/")[-1],
        "base_branch": run.base_branch,
        "branch": run.branch,
        "task_title": task.title,
        "task_raw": task.raw.strip(),
        "task_slug": task.slug,
        "task_line": str(task.line),
        "task_phase": "none" if task.phase is None else str(task.phase),
        "task_section": task.section or "top of file",
        "task_priority": _priority_label(task),
        "themes": themes,
        "deadline": run.deadline.strftime("%Y-%m-%d %H:%M %Z"),
        "max_runtime_minutes": str(settings.max_runtime_minutes),
        "max_plan_lines": str(MAX_PLAN_LINES),
        "model": settings.model,
        "roadmap_path": run.project.roadmap,
        "work_dir": f"$FACTORY_DIR/.work/{run.project.name}",
        "pr_body_path": "$FACTORY_DIR/.work/pr-body.md",
        "pr_sections": pr_sections_markdown(),
        "quality_gate": quality_gate(run.base_branch),
        **run.extra,
    }


def _why_section(run: RunContext) -> list[str]:
    score = run.selected.score
    roadmap = run.roadmap
    lines = [
        "## Why this project and this task",
        "",
        f"- Score {score.total:.3f} = priority {score.priority:.3f} + roadmap "
        f"{score.completion:.3f} + recency {score.recency:.3f} - penalty {score.penalty:.3f}.",
        f"- Roadmap progress: {roadmap.done_count}/{roadmap.total} tasks done "
        f"({roadmap.completion_ratio:.0%}).",
    ]
    upcoming = [task for task in roadmap.open_tasks if task.slug != run.task.slug]
    upcoming = sorted(upcoming, key=lambda task: (task.priority, task.line))[:OPEN_TASKS_PREVIEW]
    if upcoming:
        lines.append(
            "- Next open tasks (not today): " + "; ".join(task.title for task in upcoming) + "."
        )
    others = [item for item in run.ranking if item.name != run.selected.name]
    if others:
        lines.append(
            "- Other candidates: "
            + ", ".join(f"{item.name} ({item.score.total:.3f})" for item in others)
            + "."
        )
    if run.skipped:
        lines.append(
            "- Not eligible today: "
            + "; ".join(f"{name} ({reason})" for name, reason in run.skipped)
            + "."
        )
    return lines


def render_brief(run: RunContext, settings: Settings, prompts_dir: Path) -> str:
    """Compact markdown brief read by the daily Claude Code session."""
    context = template_context(run, settings)
    task = run.task
    phase = "no phase" if task.phase is None else f"phase {task.phase}"
    lines = [
        f"# Daily brief - {run.day.isoformat()}",
        "",
        f"Run `{run.run_id}`. Mode `{settings.mode}` ({MODE_LABELS[settings.mode]}). "
        f"Model `{settings.model}`.",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Project | `{run.project.name}` ({context['themes']}) |",
        f"| Repository | `{run.project.repo}` (base `{run.base_branch}`) |",
        f"| Task | {task.title} |",
        f"| Roadmap | `{run.project.roadmap}` line {task.line}, {phase}, "
        f"{context['task_priority']} |",
        f"| Branch | `{run.branch}` |",
        f"| Deadline | {context['deadline']} ({settings.max_runtime_minutes} min budget) |",
        "",
        *_why_section(run),
        "",
    ]
    if run.research_notes:
        lines += [
            f"## Research notes ({run.research_provider}, verify before use)",
            "",
            run.research_notes.strip(),
            "",
        ]
    for role in ROLES:
        lines.append(role.render(context, prompts_dir).rstrip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
