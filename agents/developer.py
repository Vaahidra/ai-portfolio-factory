"""Developer role: implement the single task on a dedicated branch."""

from __future__ import annotations

from datetime import date

from agents.base import Role
from orchestrator.config import BRANCH_PATTERN

DEVELOPER = Role(
    name="developer",
    title="Implementation",
    template="developer.md",
    purpose="Clone the target repository, branch, implement the task with tests and docs.",
    requires_tools=True,
)

#: Conventional Commit types accepted in the target repositories.
COMMIT_TYPES = ("feat", "fix", "test", "docs", "refactor", "perf", "build", "ci", "chore")


def branch_name(prefix: str, day: date, slug: str) -> str:
    """``factory/<yyyy-mm-dd>-<task-slug>``, validated as a safe git branch name."""
    name = f"{prefix}{day.isoformat()}-{slug}"
    if not BRANCH_PATTERN.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid branch name: {name!r}")
    return name
