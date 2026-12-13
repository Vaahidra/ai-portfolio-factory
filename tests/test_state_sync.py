"""State branch persistence, exercised against real git repositories in a temp directory."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from orchestrator.state_sync import (
    FALLBACK_IDENTITY,
    SYNCED_FILES,
    SyncError,
    ensure_state_branch,
    merge_history,
    merge_ledger_lines,
    merge_schedule,
    merge_slot,
    pull_state,
    push_state,
)
from orchestrator.storage import dumps

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def hermetic_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No user or system git config: identities must come from the code under test."""
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in ("NAME", "EMAIL"):
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.delenv(f"GIT_{role}_{variable}", raising=False)
    monkeypatch.delenv("EMAIL", raising=False)


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "--quiet", str(bare), str(seed))
    (seed / "README.md").write_text("factory\n", encoding="utf-8")
    git(seed, "add", "README.md")
    git(
        seed,
        "-c",
        "user.name=Seed",
        "-c",
        "user.email=seed@example.invalid",
        "commit",
        "-qm",
        "init",
    )
    git(seed, "push", "--quiet", "origin", "HEAD:main")
    return bare


def clone(origin: Path, tmp_path: Path, name: str) -> Path:
    target = tmp_path / name
    git(tmp_path, "clone", "--quiet", str(origin), str(target))
    return target


def write_state(root: Path, schedule: dict[str, object], ledger_lines: list[str]) -> None:
    (root / "state").mkdir(exist_ok=True)
    (root / "logs").mkdir(exist_ok=True)
    (root / "state" / "schedule.json").write_text(dumps(schedule), encoding="utf-8")
    (root / "logs" / "usage.jsonl").write_text("\n".join(ledger_lines) + "\n", encoding="utf-8")


def slot(time: str, status: str = "planned", **extra: object) -> dict[str, object]:
    return {"time": time, "status": status, "drawn_at": "2026-12-11T06:00:00+00:00", **extra}


class TestPushAndPull:
    def test_first_push_creates_an_orphan_state_branch(self, origin: Path, tmp_path: Path) -> None:
        work = clone(origin, tmp_path, "work")
        main_before = git(work, "rev-parse", "HEAD")
        write_state(work, {"2026-12-11": slot("14:37")}, ['{"timestamp": "t1"}'])

        result = push_state(work, "state", "chore(state): test")

        assert result.pushed
        assert result.note == "pushed"
        files = git(origin, "ls-tree", "-r", "--name-only", "state").splitlines()
        assert files == ["logs/usage.jsonl", "state/schedule.json"]
        assert git(origin, "rev-list", "--count", "state") == "1"  # orphan: no main history
        assert git(work, "rev-parse", "HEAD") == main_before
        assert git(work, "diff", "--cached", "--name-only") == ""  # real index untouched
        assert git(origin, "rev-parse", "main") == main_before

    def test_commit_uses_the_neutral_identity_when_none_is_configured(
        self, origin: Path, tmp_path: Path
    ) -> None:
        work = clone(origin, tmp_path, "work")
        write_state(work, {}, ['{"timestamp": "t1"}'])
        push_state(work, "state", "chore(state): identity")
        author = git(origin, "log", "-1", "--format=%an <%ae>", "state")
        assert author == f"{FALLBACK_IDENTITY[0]} <{FALLBACK_IDENTITY[1]}>"

    def test_unchanged_state_does_not_create_a_commit(self, origin: Path, tmp_path: Path) -> None:
        work = clone(origin, tmp_path, "work")
        write_state(work, {"2026-12-11": slot("14:37")}, ['{"timestamp": "t1"}'])
        push_state(work, "state", "first")
        again = push_state(work, "state", "second")
        assert not again.pushed
        assert again.note == "unchanged"
        assert git(origin, "rev-list", "--count", "state") == "1"

    def test_pull_restores_state_in_a_fresh_checkout(self, origin: Path, tmp_path: Path) -> None:
        work = clone(origin, tmp_path, "work")
        write_state(work, {"2026-12-11": slot("14:37")}, ['{"timestamp": "t1"}'])
        push_state(work, "state", "first")

        fresh = clone(origin, tmp_path, "fresh")
        result = pull_state(fresh, "state")
        assert set(result.files) == {"state/schedule.json", "logs/usage.jsonl"}
        schedule = json.loads((fresh / "state" / "schedule.json").read_text(encoding="utf-8"))
        assert schedule["2026-12-11"]["time"] == "14:37"

    def test_pull_without_remote_branch_is_a_no_op(self, origin: Path, tmp_path: Path) -> None:
        result = pull_state(clone(origin, tmp_path, "work"), "state")
        assert result.files == ()
        assert "does not exist" in result.note

    def test_concurrent_writers_are_merged(self, origin: Path, tmp_path: Path) -> None:
        session = clone(origin, tmp_path, "session")
        runner = clone(origin, tmp_path, "runner")
        fired = slot(
            "14:37",
            "running",
            fired_at="2026-12-11T13:37:05+00:00",
            session_url="https://claude.ai/code/session_01",
            updated_at="2026-12-11T13:37:05+00:00",
        )
        write_state(runner, {"2026-12-11": fired}, ['{"timestamp": "a"}'])
        push_state(runner, "state", "fire")
        # the session claimed from an older state and never pulled the fire step
        claimed = slot(
            "14:37",
            "running",
            claimed_at="2026-12-11T13:38:00+00:00",
            updated_at="2026-12-11T13:38:00+00:00",
        )
        write_state(session, {"2026-12-11": claimed}, ['{"timestamp": "b"}'])
        result = push_state(session, "state", "claim")
        assert result.pushed

        final = clone(origin, tmp_path, "final")
        pull_state(final, "state")
        schedule = json.loads((final / "state" / "schedule.json").read_text(encoding="utf-8"))
        merged = schedule["2026-12-11"]
        assert merged["status"] == "running"
        assert merged["claimed_at"] == "2026-12-11T13:38:00+00:00"
        assert merged["session_url"] == "https://claude.ai/code/session_01"
        ledger = (final / "logs" / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        assert ledger == ['{"timestamp": "a"}', '{"timestamp": "b"}']

    def test_protected_branches_are_refused(self, origin: Path, tmp_path: Path) -> None:
        work = clone(origin, tmp_path, "work")
        write_state(work, {}, [])
        for branch in ("main", "master"):
            with pytest.raises(SyncError, match="protected"):
                push_state(work, branch, "nope")
        assert git(origin, "rev-list", "--count", "main") == "1"

    def test_missing_remote_is_reported(self, tmp_path: Path) -> None:
        lonely = tmp_path / "lonely"
        git(tmp_path, "init", "--quiet", str(lonely))
        with pytest.raises(SyncError, match="cannot reach remote"):
            pull_state(lonely, "state")


class TestMerges:
    def test_most_advanced_status_wins(self) -> None:
        planned = slot("10:00", error="fire failed", updated_at="2026-12-11T09:10:00+00:00")
        running = slot("10:00", "running", updated_at="2026-12-11T09:05:00+00:00")
        done = slot("10:00", "done", updated_at="2026-12-11T09:40:00+00:00")
        assert merge_slot(planned, running) == running  # a newer planned copy cannot win
        assert merge_slot(done, running)["status"] == "done"

    def test_two_planned_draws_keep_the_first_published(self) -> None:
        early = {**slot("10:00"), "drawn_at": "2026-12-11T05:00:00+00:00"}
        late = {**slot("15:00", dispatched_at="x"), "drawn_at": "2026-12-11T06:00:00+00:00"}
        assert merge_slot(late, early) == early
        assert merge_slot(early, late) == early

    def test_same_draw_keeps_the_newest_and_fills_missing_fields(self) -> None:
        dispatched = slot(
            "10:00",
            dispatched_at="2026-12-11T05:05:00+00:00",
            wait_timer_minutes=175,
            updated_at="2026-12-11T05:05:00+00:00",
        )
        failed_fire = slot("10:00", error="HTTP 503", updated_at="2026-12-11T09:00:00+00:00")
        merged = merge_slot(dispatched, failed_fire)
        assert merged["error"] == "HTTP 503"
        assert merged["wait_timer_minutes"] == 175
        assert merge_slot(failed_fire, dispatched) == merged

    def test_merge_is_idempotent(self) -> None:
        local = slot("10:00", "running", claimed_at="c", updated_at="2026-12-11T09:05:00+00:00")
        remote = slot("10:00", "running", fired_at="f", updated_at="2026-12-11T09:00:00+00:00")
        once = merge_slot(local, remote)
        assert merge_slot(once, remote) == once
        assert merge_slot(once, once) == once

    def test_terminal_conflict_keeps_the_latest_update(self) -> None:
        failed = slot("10:00", "failed", updated_at="2026-12-11T10:00:00+00:00")
        done = slot("10:00", "done", updated_at="2026-12-11T11:00:00+00:00")
        assert merge_slot(failed, done)["status"] == "done"

    def test_schedule_union(self) -> None:
        merged = merge_schedule({"2026-12-10": slot("09:00")}, {"2026-12-11": slot("12:00")})
        assert sorted(merged) == ["2026-12-10", "2026-12-11"]

    def test_history_union_by_run_id(self) -> None:
        local = [{"run_id": "r2", "date": "2026-12-11", "outcome": "success"}]
        remote = [
            {"run_id": "r1", "date": "2026-12-10", "outcome": "success"},
            {"run_id": "r2", "date": "2026-12-11", "outcome": "failed"},
        ]
        merged = merge_history(local, remote)
        assert [entry["run_id"] for entry in merged] == ["r1", "r2"]
        assert merged[1]["outcome"] == "success"  # local wins on conflicts

    def test_ledger_union_sorted_by_timestamp(self) -> None:
        a = '{"timestamp": "2026-12-11T10:00:00+00:00", "outcome": "success"}'
        b = '{"timestamp": "2026-12-10T10:00:00+00:00", "outcome": "skipped"}'
        assert merge_ledger_lines([a], [b, a, ""]) == [b, a]


def test_state_branch_validation() -> None:
    assert ensure_state_branch("state") == "state"
    for bad in ("main", "trunk", "-delete", "a..b"):
        with pytest.raises(SyncError):
            ensure_state_branch(bad)


def test_synced_files_never_include_runtime_only_files() -> None:
    assert "state/lock" not in SYNCED_FILES
    assert "state/current_run.json" not in SYNCED_FILES
