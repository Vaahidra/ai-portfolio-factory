from __future__ import annotations

import re
from datetime import date

import pytest

from agents import DEVELOPER, RESEARCHER, REVIEWER, ROLES
from agents.base import TemplateError, placeholders, render_template
from agents.developer import branch_name
from agents.researcher import watch_relevance_prompt
from agents.reviewer import (
    FORBIDDEN_ATTRIBUTION,
    PR_SECTIONS,
    lint_pr_body,
    pr_body_skeleton,
    quality_gate,
)
from tests.conftest import REPO_ROOT

PROMPTS = REPO_ROOT / "prompts"


def full_context() -> dict[str, str]:
    keys: set[str] = set()
    for role in ROLES:
        keys |= placeholders(role.load(PROMPTS))
    return {key: f"<{key}>" for key in keys}


def valid_body() -> str:
    return "\n\n".join(f"## {section}\n\nReal content for {section}." for section in PR_SECTIONS)


class TestTemplates:
    def test_placeholders_are_replaced(self) -> None:
        assert render_template("Hi {{ name }}, {{name}}!", {"name": "Ada"}) == "Hi Ada, Ada!"

    def test_shell_and_json_syntax_is_left_alone(self) -> None:
        text = 'echo "$FACTORY_DIR" ${HOME} {"a": 1}'
        assert render_template(text, {}) == text

    def test_missing_keys_fail_loudly(self) -> None:
        with pytest.raises(TemplateError, match="missing context key"):
            render_template("{{ repo }} {{ branch }}", {"repo": "x"})

    @pytest.mark.parametrize("role", ROLES, ids=lambda role: role.name)
    def test_every_role_renders_completely(self, role: object) -> None:
        rendered = role.render(full_context(), PROMPTS)  # type: ignore[attr-defined]
        assert "{{" not in rendered
        assert "}}" not in rendered
        assert rendered.startswith("### Role:")

    def test_role_metadata(self) -> None:
        assert [role.name for role in ROLES] == ["researcher", "developer", "reviewer"]
        assert not RESEARCHER.requires_tools
        assert DEVELOPER.requires_tools
        assert REVIEWER.requires_tools

    def test_master_prompt_covers_every_step(self) -> None:
        text = (PROMPTS / "daily_run.md").read_text(encoding="utf-8")
        for marker in ("## A.", "## B.", "## C.", "## D.", "## E.", "## F."):
            assert marker in text
        for command in ("orchestrator next", "orchestrator record", "orchestrator sync push"):
            assert command in text
        for section in PR_SECTIONS:
            assert section in text
        assert "Co-Authored-By" in text  # explicitly forbidden
        assert "Never merge" in text or "never merge" in text

    def test_watch_relevance_prompt(self) -> None:
        prompt = watch_relevance_prompt("Hybrid retrieval", "rag", "| qdrant/qdrant | v1.9 |")
        assert "Hybrid retrieval" in prompt
        assert "qdrant/qdrant" in prompt


class TestDeveloper:
    def test_branch_name(self) -> None:
        assert branch_name("factory/", date(2026, 12, 11), "add-retry") == (
            "factory/2026-12-11-add-retry"
        )

    def test_invalid_branch_name(self) -> None:
        with pytest.raises(ValueError, match="invalid branch"):
            branch_name("factory/", date(2026, 12, 11), "bad..slug")


class TestReviewer:
    def test_valid_body_passes(self) -> None:
        assert lint_pr_body(valid_body()) == []

    def test_skeleton_is_rejected_until_filled(self) -> None:
        problems = lint_pr_body(pr_body_skeleton())
        assert len(problems) == len(PR_SECTIONS)
        assert all(problem.startswith("empty section") for problem in problems)

    def test_missing_and_misordered_sections(self) -> None:
        sections = list(PR_SECTIONS)
        sections[0], sections[1] = sections[1], sections[0]
        body = "\n\n".join(f"## {s}\n\ntext" for s in sections[:-1])
        problems = lint_pr_body(body)
        assert "missing section: ## Tests run (real output)" in problems
        assert any("out of order" in problem for problem in problems)

    @pytest.mark.parametrize(
        "signature",
        [
            "Co-Authored-By: Claude <noreply@anthropic.com>",
            "Generated with [Claude Code](https://claude.com/claude-code)",
            "\U0001f916 Generated with Claude Code",
            "Claude-Session: abc123",
            "https://claude.ai/code/session_01abc",
        ],
    )
    def test_ai_attribution_is_rejected(self, signature: str) -> None:
        assert "AI attribution is forbidden in the pull request body" in lint_pr_body(
            valid_body() + "\n\n" + signature
        )

    def test_attribution_regex_has_no_false_positive_on_normal_prose(self) -> None:
        assert not FORBIDDEN_ATTRIBUTION.search("Generated with pytest; co-authored docs")

    def test_quality_gate_targets_the_base_branch(self) -> None:
        commands = quality_gate("develop")
        assert "origin/develop...HEAD" in commands
        assert "pip-audit" in commands
        assert "ruff" in commands
        assert "pytest" in commands
        assert "{" + "base}" not in commands


class TestPromptsRestOnly:
    """The cloud session rejects GraphQL: prompts must use REST (`gh api`) and plain git."""

    @pytest.mark.parametrize(
        "name", ["daily_run.md", "researcher.md", "developer.md", "reviewer.md"]
    )
    def test_no_graphql_gh_commands(self, name: str) -> None:
        text = (PROMPTS / name).read_text(encoding="utf-8")
        commands = [
            line for line in text.splitlines() if re.search(r"(^|[\s`$(])gh (pr|issue|repo) ", line)
        ]
        # Mentions that tell the agent *not* to use them are allowed on prose lines only.
        assert all("fail" in c or "never" in c.lower() or "no gh" in c for c in commands), commands

    def test_pr_creation_uses_rest_and_identity_is_set(self) -> None:
        reviewer = (PROMPTS / "reviewer.md").read_text(encoding="utf-8")
        assert "gh api --method POST repos/{{repo}}/pulls" in reviewer
        for name in ("daily_run.md", "developer.md"):
            text = (PROMPTS / name).read_text(encoding="utf-8")
            assert "84381284+Vaahidra@users.noreply.github.com" in text

    @pytest.mark.parametrize("name", ["daily_run.md", "developer.md", "reviewer.md"])
    def test_claude_session_trailer_is_forbidden(self, name: str) -> None:
        assert "Claude-Session" in (PROMPTS / name).read_text(encoding="utf-8")
