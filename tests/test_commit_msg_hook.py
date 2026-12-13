from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

HOOK = REPO_ROOT / "scripts" / "hooks" / "commit-msg"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="POSIX sh is required")


def run_hook(tmp_path: Path, message: str) -> int:
    path = tmp_path / "COMMIT_EDITMSG"
    path.write_text(message, encoding="utf-8")
    return subprocess.run(["sh", str(HOOK), str(path)], capture_output=True, check=False).returncode


@pytest.mark.parametrize(
    "message",
    [
        "feat: add retry\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n",
        "fix: typo\n\n  co-authored-by: someone <a@b.c>\n",
        "chore: x\n\nClaude-Session: https://claude.ai/code/session_01abc\n",
        "chore: x\n\n  claude-session: abc\n",
        "docs: readme\n\nGenerated with [Claude Code](https://claude.com/claude-code)\n",
    ],
)
def test_ai_attribution_is_rejected(tmp_path: Path, message: str) -> None:
    assert run_hook(tmp_path, message) == 1


@pytest.mark.parametrize(
    "message",
    [
        "feat(retrieval): add hybrid BM25 + dense search\n\nScores are fused with RRF.\n",
        "docs: explain how co-authored commits are handled upstream\n",
    ],
)
def test_normal_messages_pass(tmp_path: Path, message: str) -> None:
    assert run_hook(tmp_path, message) == 0


def test_hook_is_executable() -> None:
    assert HOOK.stat().st_mode & 0o111
