"""Choose today's project with a transparent weighted score (pure functions, no I/O).

``score = w_priority * priority + w_completion * (1 - completion) + w_recency * recency - penalty``

* ``priority``: ``(6 - p) / 5`` so priority 1 scores 1.0 and priority 5 scores 0.2.
* ``completion``: share of roadmap tasks already done; unfinished roadmaps score higher.
* ``recency``: days since the project was last worked, capped and normalized to ``[0, 1]``;
  a project never worked on scores 1.0.
* ``penalty``: a large constant when the project was worked in one of the last
  ``repeat_window`` runs, so it only wins when no other project is eligible.

Ties are broken by a shuffle seeded from the date: deterministic for a given day (re-running
``next`` gives the same answer), different across days.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from orchestrator.config import SelectionSettings

SCORE_PRECISION = 9


@dataclass(frozen=True)
class ProjectCandidate:
    """A project that has at least one task available today."""

    name: str
    priority: int
    completion_ratio: float
    open_tasks: int = 1


@dataclass(frozen=True)
class RunRecord:
    """The part of a history entry the selector needs."""

    project: str
    day: date


@dataclass(frozen=True)
class ScoreBreakdown:
    priority: float
    completion: float
    recency: float
    penalty: float
    total: float
    days_since_last_run: int | None
    recently_worked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "priority": round(self.priority, 4),
            "completion": round(self.completion, 4),
            "recency": round(self.recency, 4),
            "penalty": round(self.penalty, 4),
            "total": round(self.total, 4),
            "days_since_last_run": self.days_since_last_run,
            "recently_worked": self.recently_worked,
        }


@dataclass(frozen=True)
class ScoredProject:
    name: str
    score: ScoreBreakdown


def priority_score(priority: int) -> float:
    if not 1 <= priority <= 5:
        raise ValueError(f"priority must be in [1, 5], got {priority}")
    return (6 - priority) / 5


def recency_score(days_since_last_run: int | None, cap_days: int) -> float:
    if days_since_last_run is None:
        return 1.0
    return min(max(days_since_last_run, 0), cap_days) / cap_days


def tie_break_seed(day: date) -> int:
    """Stable per-day seed (``hash()`` is salted per process, so use SHA-256)."""
    digest = hashlib.sha256(f"ai-portfolio-factory:{day.isoformat()}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _days_since_last_run(name: str, history: Sequence[RunRecord], today: date) -> int | None:
    days = [record.day for record in history if record.project == name]
    if not days:
        return None
    return max((today - max(days)).days, 0)


def _recent_projects(history: Sequence[RunRecord], window: int) -> set[str]:
    if window <= 0:
        return set()
    ordered = sorted(enumerate(history), key=lambda item: (item[1].day, item[0]))
    return {record.project for _, record in ordered[-window:]}


def score_project(
    candidate: ProjectCandidate,
    history: Sequence[RunRecord],
    *,
    today: date,
    weights: SelectionSettings,
) -> ScoreBreakdown:
    if not 0.0 <= candidate.completion_ratio <= 1.0:
        raise ValueError(f"completion ratio out of range for {candidate.name}")
    days = _days_since_last_run(candidate.name, history, today)
    recent = candidate.name in _recent_projects(history, weights.repeat_window)
    priority = weights.weight_priority * priority_score(candidate.priority)
    completion = weights.weight_completion * (1.0 - candidate.completion_ratio)
    recency = weights.weight_recency * recency_score(days, weights.recency_cap_days)
    penalty = weights.repeat_penalty if recent else 0.0
    return ScoreBreakdown(
        priority=priority,
        completion=completion,
        recency=recency,
        penalty=penalty,
        total=priority + completion + recency - penalty,
        days_since_last_run=days,
        recently_worked=recent,
    )


def rank_projects(
    candidates: Sequence[ProjectCandidate],
    history: Sequence[RunRecord],
    *,
    today: date,
    weights: SelectionSettings,
    seed: int | None = None,
) -> list[ScoredProject]:
    """Return candidates from best to worst. Inputs are never mutated."""
    names = [candidate.name for candidate in candidates]
    if len(set(names)) != len(names):
        raise ValueError("duplicate candidate names")
    ordered = sorted(candidates, key=lambda candidate: candidate.name)
    # Reproducible tie-break, not a security boundary: a seeded PRNG is the point here.
    rng = random.Random(tie_break_seed(today) if seed is None else seed)  # noqa: S311
    rng.shuffle(ordered)
    scored = [
        ScoredProject(
            candidate.name,
            score_project(candidate, history, today=today, weights=weights),
        )
        for candidate in ordered
    ]
    # Stable sort: equal (rounded) totals keep the seeded shuffle order.
    return sorted(scored, key=lambda item: -round(item.score.total, SCORE_PRECISION))


def select_project(
    candidates: Sequence[ProjectCandidate],
    history: Sequence[RunRecord],
    *,
    today: date,
    weights: SelectionSettings,
    seed: int | None = None,
) -> ScoredProject | None:
    ranked = rank_projects(candidates, history, today=today, weights=weights, seed=seed)
    return ranked[0] if ranked else None
