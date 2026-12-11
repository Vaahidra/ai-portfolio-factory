from __future__ import annotations

import copy
from datetime import date, timedelta

import pytest

from orchestrator.config import SelectionSettings
from orchestrator.project_selector import (
    ProjectCandidate,
    RunRecord,
    priority_score,
    rank_projects,
    recency_score,
    score_project,
    select_project,
    tie_break_seed,
)

TODAY = date(2026, 12, 11)
WEIGHTS = SelectionSettings()


def candidate(name: str, priority: int = 3, completion: float = 0.5) -> ProjectCandidate:
    return ProjectCandidate(name=name, priority=priority, completion_ratio=completion)


def runs(*items: tuple[str, int]) -> list[RunRecord]:
    """``("a", 1)`` = project ``a`` worked 1 day ago."""
    return [RunRecord(project=name, day=TODAY - timedelta(days=ago)) for name, ago in items]


def winner(candidates: list[ProjectCandidate], history: list[RunRecord] | None = None) -> str:
    chosen = select_project(candidates, history or [], today=TODAY, weights=WEIGHTS)
    assert chosen is not None
    return chosen.name


class TestComponents:
    def test_priority_score(self) -> None:
        assert priority_score(1) == 1.0
        assert priority_score(5) == pytest.approx(0.2)
        with pytest.raises(ValueError, match="priority"):
            priority_score(0)

    def test_recency_score(self) -> None:
        assert recency_score(None, 14) == 1.0
        assert recency_score(7, 14) == 0.5
        assert recency_score(40, 14) == 1.0
        assert recency_score(0, 14) == 0.0

    def test_breakdown_sums_to_total(self) -> None:
        breakdown = score_project(
            candidate("a", 2, 0.25), runs(("a", 3)), today=TODAY, weights=WEIGHTS
        )
        expected = breakdown.priority + breakdown.completion + breakdown.recency
        assert breakdown.total == pytest.approx(expected - breakdown.penalty)
        assert breakdown.days_since_last_run == 3


class TestWeights:
    def test_higher_priority_wins(self) -> None:
        assert winner([candidate("low", 4), candidate("high", 1)]) == "high"

    def test_less_complete_roadmap_wins(self) -> None:
        assert winner([candidate("done", completion=0.9), candidate("fresh", completion=0.1)]) == (
            "fresh"
        )

    def test_longer_since_last_run_wins(self) -> None:
        history = runs(("recent", 3), ("old", 10), ("x", 1), ("y", 0))
        assert winner([candidate("recent"), candidate("old")], history) == "old"

    def test_never_worked_project_has_full_recency(self) -> None:
        history = runs(("seen", 12), ("x", 1), ("y", 0))
        assert winner([candidate("seen"), candidate("never")], history) == "never"


class TestAntiRepeat:
    def test_last_two_runs_are_penalized(self) -> None:
        candidates = [candidate("a", 1), candidate("b", 1), candidate("c", 5, completion=0.9)]
        history = runs(("a", 2), ("b", 1))
        assert winner(candidates, history) == "c"

    def test_third_most_recent_run_is_not_penalized(self) -> None:
        candidates = [candidate("a", 1), candidate("b", 5), candidate("c", 5)]
        history = runs(("a", 3), ("b", 2), ("c", 1))
        assert winner(candidates, history) == "a"

    def test_penalized_project_still_wins_when_alone(self) -> None:
        assert winner([candidate("only")], runs(("only", 1), ("only", 0))) == "only"

    def test_rotation_never_repeats_within_two_days(self) -> None:
        candidates = [
            candidate("a", 1),
            candidate("b", 1),
            candidate("c", 2),
            candidate("d", 2),
            candidate("e", 3),
            candidate("f", 3),
        ]
        history: list[RunRecord] = []
        picked: list[str] = []
        for offset in range(30):
            day = TODAY + timedelta(days=offset)
            chosen = select_project(candidates, history, today=day, weights=WEIGHTS)
            assert chosen is not None
            picked.append(chosen.name)
            history.append(RunRecord(chosen.name, day))
        for previous, current, following in zip(picked, picked[1:], picked[2:], strict=False):
            assert len({previous, current, following}) == 3
        assert set(picked) == {"a", "b", "c", "d", "e", "f"}
        assert picked.count("a") >= picked.count("f")


class TestTieBreak:
    def test_same_day_same_answer(self) -> None:
        tied = [candidate("a"), candidate("b"), candidate("c")]
        first = [p.name for p in rank_projects(tied, [], today=TODAY, weights=WEIGHTS)]
        again = [p.name for p in rank_projects(tied[::-1], [], today=TODAY, weights=WEIGHTS)]
        assert first == again

    def test_ties_rotate_across_days(self) -> None:
        tied = [candidate("a"), candidate("b")]
        winners: set[str] = set()
        for offset in range(20):
            day = TODAY + timedelta(days=offset)
            chosen = select_project(tied, [], today=day, weights=WEIGHTS)
            assert chosen is not None
            winners.add(chosen.name)
        assert winners == {"a", "b"}

    def test_seed_is_stable_across_processes(self) -> None:
        assert tie_break_seed(TODAY) == tie_break_seed(date(2026, 12, 11))
        assert tie_break_seed(TODAY) != tie_break_seed(TODAY + timedelta(days=1))


class TestPurity:
    def test_inputs_are_not_mutated(self) -> None:
        candidates = [candidate("a"), candidate("b", 1)]
        history = runs(("a", 1))
        before = (copy.deepcopy(candidates), copy.deepcopy(history))
        rank_projects(candidates, history, today=TODAY, weights=WEIGHTS)
        assert (candidates, history) == before

    def test_empty_and_invalid_inputs(self) -> None:
        assert select_project([], [], today=TODAY, weights=WEIGHTS) is None
        with pytest.raises(ValueError, match="duplicate"):
            rank_projects([candidate("a"), candidate("a")], [], today=TODAY, weights=WEIGHTS)
        with pytest.raises(ValueError, match="completion"):
            rank_projects([candidate("a", completion=1.5)], [], today=TODAY, weights=WEIGHTS)
