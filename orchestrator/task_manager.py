"""Parse roadmap checklists and pick the next task to work on.

Expected ``ROADMAP.md`` format (GitHub task lists)::

    ## Phase 1: Foundations
    - [x] Set up CI
    - [ ] Add a retry policy to the executor (P1)

    ## Phase 2: Retrieval
    - [ ] Hybrid BM25 + dense retrieval (P2)

* ``- [ ]`` is open, ``- [x]`` (or ``[X]``) is done. ``*`` and ``+`` bullets are accepted.
* ``## Phase N`` headings set the phase; other ``##`` headings only set the section name.
* An optional ``(P1)`` .. ``(P5)`` tag sets the priority (1 = highest). Untagged tasks get
  :data:`DEFAULT_PRIORITY`, so explicit tags can move a task ahead of or behind the rest.
* Checkboxes inside fenced code blocks are ignored.

The next task is the open task with the best priority, then the earliest in the document,
skipping tasks that already have an open pull request whose branch contains the task slug.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestrator.config import Project
from orchestrator.gh import GhClient, GhError

DEFAULT_PRIORITY = 3
SLUG_MAX_LENGTH = 48

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING_2 = re.compile(r"^##(?!#)\s*(?P<title>.+?)\s*#*\s*$")
_PHASE = re.compile(r"^phase\s+(?P<number>\d+)\b", re.IGNORECASE)
_CHECKBOX = re.compile(r"^(?P<indent>\s*)[-*+]\s+\[(?P<mark>[ xX])\]\s+(?P<text>\S.*?)\s*$")
_PRIORITY_TAG = re.compile(r"\(\s*[Pp](?P<level>[1-5])\s*\)")


class RoadmapError(RuntimeError):
    """The roadmap of a project could not be loaded."""


@dataclass(frozen=True)
class RoadmapTask:
    title: str
    done: bool
    priority: int
    tagged: bool
    phase: int | None
    section: str | None
    line: int
    raw: str
    slug: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "slug": self.slug,
            "done": self.done,
            "priority": self.priority,
            "tagged": self.tagged,
            "phase": self.phase,
            "section": self.section,
            "line": self.line,
            "raw": self.raw,
        }


@dataclass(frozen=True)
class Roadmap:
    tasks: tuple[RoadmapTask, ...]

    @property
    def total(self) -> int:
        return len(self.tasks)

    @property
    def done_count(self) -> int:
        return sum(1 for task in self.tasks if task.done)

    @property
    def open_tasks(self) -> tuple[RoadmapTask, ...]:
        return tuple(task for task in self.tasks if not task.done)

    @property
    def completion_ratio(self) -> float:
        return self.done_count / self.total if self.tasks else 0.0


def slugify(text: str, max_length: int = SLUG_MAX_LENGTH) -> str:
    """ASCII, lowercase, hyphen-separated slug, cut on a word boundary."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if len(slug) > max_length:
        cut = slug[:max_length]
        boundary = cut.rfind("-")
        slug = cut[:boundary] if boundary >= max_length // 2 else cut
        slug = slug.strip("-")
    return slug or "task"


def parse_roadmap(text: str) -> Roadmap:
    """Parse a markdown roadmap into tasks (see the module docstring for the format)."""
    tasks: list[RoadmapTask] = []
    seen_slugs: dict[str, int] = {}
    phase: int | None = None
    section: str | None = None
    in_fence = False

    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _HEADING_2.match(line)
        if heading:
            section = heading.group("title")
            phase_match = _PHASE.match(section)
            phase = int(phase_match.group("number")) if phase_match else None
            continue
        checkbox = _CHECKBOX.match(line)
        if not checkbox:
            continue
        body = checkbox.group("text")
        tag = _PRIORITY_TAG.search(body)
        title = re.sub(r"\s{2,}", " ", _PRIORITY_TAG.sub("", body)).strip()
        if not title:
            continue
        slug = slugify(title)
        count = seen_slugs.get(slug, 0) + 1
        seen_slugs[slug] = count
        if count > 1:
            slug = f"{slug}-{count}"
        tasks.append(
            RoadmapTask(
                title=title,
                done=checkbox.group("mark") in "xX",
                priority=int(tag.group("level")) if tag else DEFAULT_PRIORITY,
                tagged=tag is not None,
                phase=phase,
                section=section,
                line=number,
                raw=line.rstrip(),
                slug=slug,
            )
        )
    return Roadmap(tuple(tasks))


def branch_matches(branch: str, slug: str) -> bool:
    """True when ``branch`` contains ``slug`` as whole hyphen/slash-delimited words."""
    pattern = rf"(?:^|[/-]){re.escape(slug)}(?:$|[/-])"
    return re.search(pattern, branch.lower()) is not None


def available_tasks(roadmap: Roadmap, open_branches: Iterable[str]) -> list[RoadmapTask]:
    """Open tasks that do not already have an open pull request."""
    branches = list(open_branches)
    return [
        task
        for task in roadmap.open_tasks
        if not any(branch_matches(branch, task.slug) for branch in branches)
    ]


def pick_task(tasks: Sequence[RoadmapTask]) -> RoadmapTask | None:
    """Highest priority first (1 is highest), then document order."""
    candidates = [task for task in tasks if not task.done]
    if not candidates:
        return None
    return min(candidates, key=lambda task: (task.priority, task.line))


def fetch_roadmap_text(project: Project, gh: GhClient) -> str:
    """Roadmap text from ``project.local_roadmap`` (offline/tests) or the GitHub API."""
    if project.local_roadmap is not None:
        try:
            return Path(project.local_roadmap).read_text(encoding="utf-8")
        except OSError as exc:
            raise RoadmapError(f"cannot read {project.local_roadmap}: {exc}") from None
    try:
        return gh.file_text(project.repo, project.roadmap)
    except GhError as exc:
        if exc.status == 404:
            raise RoadmapError(f"{project.roadmap} not found in {project.repo}") from None
        raise RoadmapError(f"cannot fetch {project.roadmap}: {exc}") from None


def load_roadmap(project: Project, gh: GhClient) -> Roadmap:
    return parse_roadmap(fetch_roadmap_text(project, gh))
