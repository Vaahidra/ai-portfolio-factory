"""Persist the factory state on a dedicated git branch (``state``), never on ``main``.

Runners are ephemeral (GitHub Actions ticks, cloud sessions), so the schedule, the history, the
usage ledger and the latest digest/brief live on the ``state`` branch of the factory repository:

* ``pull``: fetch the branch and merge its files into the local working tree.
* ``push``: merge the remote files again, build a commit containing only the state files (in a
  temporary index: the working tree, the real index and ``HEAD`` are never touched) and push it
  to ``refs/heads/<state_branch>``. A rejected push (someone pushed in between) is retried after
  a fresh fetch and merge.

Merges are semantic, so the two writers (the plan workflow and the cloud session) never erase
each other: schedule entries keep the most advanced status, history and ledger are unions,
generated artifacts (digest, brief) are simply replaced.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from orchestrator.config import BRANCH_PATTERN, PROTECTED_BRANCHES
from orchestrator.storage import dumps, write_text_atomic

SYNCED_FILES: tuple[str, ...] = (
    "state/schedule.json",
    "state/history.json",
    "state/watch.json",
    "state/watch.md",
    "state/brief.md",
    "state/reserved_run.json",
    "logs/usage.jsonl",
)

STATUS_RANK = {"planned": 0, "running": 1, "done": 2, "failed": 2, "skipped": 2}
FALLBACK_IDENTITY = ("ai-portfolio-factory", "factory@ai-portfolio-factory.invalid")

Prefer = Literal["local", "remote"]


class SyncError(RuntimeError):
    """The state branch could not be read or written."""


def ensure_state_branch(branch: str) -> str:
    """Refuse anything that is not a dedicated, valid state branch name."""
    if branch in PROTECTED_BRANCHES:
        raise SyncError(f"refusing to write factory state to protected branch {branch!r}")
    if not BRANCH_PATTERN.fullmatch(branch) or ".." in branch:
        raise SyncError(f"invalid state branch name: {branch!r}")
    return branch


@dataclass(frozen=True)
class SyncResult:
    action: str
    branch: str
    files: tuple[str, ...]
    commit: str | None = None
    pushed: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "action": self.action,
            "branch": self.branch,
            "files": list(self.files),
            "commit": self.commit,
            "pushed": self.pushed,
            "note": self.note,
        }


# ----------------------------------------------------------------------- merges


def merge_slot(local: Mapping[str, Any], remote: Mapping[str, Any]) -> dict[str, Any]:
    """Merge two versions of one day's slot.

    * The most advanced status wins outright (planned < running < done/failed/skipped).
    * Two planned entries from different draws keep the first published draw.
    * Otherwise the most recently updated entry wins (local on ties) and fields it lacks are
      filled from the other one, so the plan, fire and claim steps never erase each other.

    Idempotent: merging identical entries returns them unchanged (no spurious commits).
    """
    if local == remote:
        return dict(local)
    rank_local = STATUS_RANK.get(str(local.get("status")), 0)
    rank_remote = STATUS_RANK.get(str(remote.get("status")), 0)
    if rank_local != rank_remote:
        return dict(local if rank_local > rank_remote else remote)
    if rank_local == 0 and local.get("drawn_at") != remote.get("drawn_at"):
        local_draw = str(local.get("drawn_at") or "~")
        remote_draw = str(remote.get("drawn_at") or "~")
        return dict(local if local_draw <= remote_draw else remote)
    if str(remote.get("updated_at") or "") > str(local.get("updated_at") or ""):
        newest, other = remote, local
    else:
        newest, other = local, remote
    merged = dict(newest)
    for key, value in other.items():
        if merged.get(key) is None and value is not None:
            merged[key] = value
    return merged


def merge_schedule(local: Mapping[str, Any], remote: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for day in sorted(set(local) | set(remote)):
        if day in local and day in remote:
            merged[day] = merge_slot(local[day], remote[day])
        else:
            merged[day] = dict(local.get(day) or remote[day])
    return merged


def merge_history(local: Sequence[Any], remote: Sequence[Any]) -> list[Any]:
    """Union of runs keyed by ``run_id`` (local wins on conflicts), ordered by date."""
    by_key: dict[str, Any] = {}
    for entry in [*remote, *local]:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("run_id") or f"{entry.get('date')}:{entry.get('recorded_at')}")
        by_key[key] = entry
    return sorted(
        by_key.values(), key=lambda e: (str(e.get("date", "")), str(e.get("recorded_at", "")))
    )


def merge_ledger_lines(local: Sequence[str], remote: Sequence[str]) -> list[str]:
    """Union of JSON lines (exact duplicates removed), ordered by timestamp."""
    unique: dict[str, str] = {}
    for line in [*remote, *local]:
        text = line.strip()
        if text:
            unique.setdefault(text, text)

    def timestamp(text: str) -> str:
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return ""
        return str(value.get("timestamp", "")) if isinstance(value, dict) else ""

    return sorted(unique.values(), key=timestamp)


def _load(text: str | None, default: Any) -> Any:
    if text is None or not text.strip():
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def merge_file(rel: str, local: str | None, remote: str | None, *, prefer: Prefer) -> str | None:
    """Merged content of one synced file (``None`` when neither side has it)."""
    if local is None or remote is None:
        return local if remote is None else remote
    if rel.endswith("schedule.json"):
        local_data, remote_data = _load(local, {}), _load(remote, {})
        if isinstance(local_data, dict) and isinstance(remote_data, dict):
            return dumps(merge_schedule(local_data, remote_data))
    elif rel.endswith("history.json"):
        local_list, remote_list = _load(local, []), _load(remote, [])
        if isinstance(local_list, list) and isinstance(remote_list, list):
            return dumps(merge_history(local_list, remote_list))
    elif rel.endswith(".jsonl"):
        lines = merge_ledger_lines(local.splitlines(), remote.splitlines())
        return "\n".join(lines) + ("\n" if lines else "")
    return local if prefer == "local" else remote


# ------------------------------------------------------------------------- git


class Git:
    """Minimal git runner (argv lists only, never a shell, never interactive)."""

    def __init__(self, cwd: Path, binary: str = "git") -> None:
        self.cwd = cwd
        self.binary = binary

    def run(
        self, *args: str, env: Mapping[str, str] | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
        try:
            proc = subprocess.run(
                [self.binary, *args],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                check=False,
                env=full_env,
                timeout=120,
            )
        except FileNotFoundError:
            raise SyncError("git is not installed") from None
        except subprocess.TimeoutExpired:
            raise SyncError(f"git {args[0]} timed out") from None
        if check and proc.returncode != 0:
            raise SyncError(f"git {args[0]} failed: {proc.stderr.strip()[-300:]}")
        return proc

    def output(self, *args: str, env: Mapping[str, str] | None = None) -> str:
        return self.run(*args, env=env).stdout.strip()


def _remote_ref(remote: str, branch: str) -> str:
    return f"refs/remotes/{remote}/{branch}"


def _fetch(git: Git, remote: str, branch: str) -> bool:
    """Fetch the state branch; ``False`` when it does not exist yet on the remote."""
    probe = git.run("ls-remote", "--exit-code", "--heads", remote, branch, check=False)
    if probe.returncode == 2:
        return False
    if probe.returncode != 0:
        raise SyncError(f"cannot reach remote {remote!r}: {probe.stderr.strip()[-300:]}")
    git.run(
        "fetch",
        "--quiet",
        "--no-tags",
        remote,
        f"+refs/heads/{branch}:{_remote_ref(remote, branch)}",
    )
    return True


def _remote_file(git: Git, ref: str, rel: str) -> str | None:
    proc = git.run("cat-file", "blob", f"{ref}:{rel}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def _merge_into_worktree(git: Git, root: Path, ref: str, prefer: Prefer) -> list[str]:
    changed: list[str] = []
    for rel in SYNCED_FILES:
        path = root / rel
        local = path.read_text(encoding="utf-8") if path.exists() else None
        merged = merge_file(rel, local, _remote_file(git, ref, rel), prefer=prefer)
        if merged is not None and merged != local:
            write_text_atomic(path, merged)
            changed.append(rel)
    return changed


def _identity_env(git: Git) -> dict[str, str]:
    """Explicit identity only: never let git guess ``user@hostname`` for a public branch.

    An identity set through ``git config`` or ``GIT_*`` variables is kept; anything missing
    falls back to a neutral bot identity on a reserved ``.invalid`` domain.
    """
    configured = {
        "NAME": git.run("config", "--get", "user.name", check=False).stdout.strip(),
        "EMAIL": git.run("config", "--get", "user.email", check=False).stdout.strip(),
    }
    fallback = dict(zip(("NAME", "EMAIL"), FALLBACK_IDENTITY, strict=True))
    env: dict[str, str] = {}
    for role in ("AUTHOR", "COMMITTER"):
        for field in ("NAME", "EMAIL"):
            variable = f"GIT_{role}_{field}"
            if not os.environ.get(variable, "").strip() and not configured[field]:
                env[variable] = fallback[field]
    return env


def pull_state(
    root: Path, branch: str, *, remote: str = "origin", git: Git | None = None
) -> SyncResult:
    """Merge the remote state branch into the local state files."""
    ensure_state_branch(branch)
    git = git or Git(root)
    if not _fetch(git, remote, branch):
        return SyncResult("pull", branch, (), note="remote state branch does not exist yet")
    changed = _merge_into_worktree(git, root, _remote_ref(remote, branch), prefer="remote")
    return SyncResult("pull", branch, tuple(changed), note=f"merged {len(changed)} file(s)")


def push_state(
    root: Path,
    branch: str,
    message: str,
    *,
    remote: str = "origin",
    attempts: int = 3,
    git: Git | None = None,
) -> SyncResult:
    """Commit the state files to ``branch`` and push them (retried on concurrent pushes)."""
    ensure_state_branch(branch)
    git = git or Git(root)
    last_error = ""
    for _ in range(max(attempts, 1)):
        exists = _fetch(git, remote, branch)
        ref = _remote_ref(remote, branch)
        if exists:
            _merge_into_worktree(git, root, ref, prefer="local")
        files = tuple(rel for rel in SYNCED_FILES if (root / rel).exists())
        with tempfile.TemporaryDirectory() as tmp:
            index_env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            if exists:
                git.run("read-tree", ref, env=index_env)
            else:
                git.run("read-tree", "--empty", env=index_env)
            for rel in files:
                blob = git.output("hash-object", "-w", "--", str(root / rel))
                git.run(
                    "update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}", env=index_env
                )
            tree = git.output("write-tree", env=index_env)
        if exists and tree == git.output("rev-parse", f"{ref}^{{tree}}"):
            return SyncResult(
                "push", branch, files, git.output("rev-parse", ref), False, "unchanged"
            )
        parent_args = ["-p", ref] if exists else []
        commit = git.output(
            "commit-tree", tree, *parent_args, "-m", message, env=_identity_env(git)
        )
        pushed = git.run("push", "--quiet", remote, f"{commit}:refs/heads/{branch}", check=False)
        if pushed.returncode == 0:
            return SyncResult("push", branch, files, commit, True, "pushed")
        last_error = pushed.stderr.strip()[-300:]
    raise SyncError(f"could not push {branch!r} after {attempts} attempt(s): {last_error}")
