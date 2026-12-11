"""Researcher role: understand the task with a minimal reading budget, then plan."""

from __future__ import annotations

from agents.base import Role

MAX_PLAN_LINES = 12

RESEARCHER = Role(
    name="researcher",
    title="Research",
    template="researcher.md",
    purpose="Read only what the task needs and write a short implementation plan.",
    requires_tools=False,
)

#: Self-contained prompt for a text-only provider (for example a local Ollama model).
#: It cannot read the repository, so it only filters the tech-watch digest for the task.
WATCH_RELEVANCE_PROMPT = """\
You help a software engineer prepare one task. Task: "{task}". Project themes: {themes}.

Below is a digest of recent releases of related open-source projects. List at most three
releases that could change how this task should be implemented, one line each, formatted as
"- <repository> <tag>: <why it matters>". If none is relevant, answer exactly "none".
Do not invent releases that are not in the digest.

{digest}
"""


def watch_relevance_prompt(task: str, themes: str, digest: str) -> str:
    """Prompt asking a cheap text-only model which releases matter for ``task``."""
    return WATCH_RELEVANCE_PROMPT.format(task=task, themes=themes, digest=digest.strip())
