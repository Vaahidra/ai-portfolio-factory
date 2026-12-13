"""Reviewer role: quality gate and pull request contract.

:func:`lint_pr_body` is deterministic (no LLM): the daily session runs it through
``python -m orchestrator lint-pr`` before ``gh pr create``.
"""

from __future__ import annotations

import re

from agents.base import Role

REVIEWER = Role(
    name="reviewer",
    title="Review and pull request",
    template="reviewer.md",
    purpose="Run the quality gate on the diff, then open the pull request (never merge).",
    requires_tools=True,
)

#: Exact ``##`` headings of every pull request body, in this order.
PR_SECTIONS: tuple[str, ...] = (
    "What was implemented?",
    "Why does it matter?",
    "Architecture",
    "Key technical decisions",
    "What should I understand?",
    "How to test?",
    "Files changed",
    "Tests run (real output)",
)

#: Any AI attribution is forbidden in commits and pull requests.
FORBIDDEN_ATTRIBUTION = re.compile(
    r"co-authored-by"
    r"|claude-session:"
    r"|claude\.ai/code/session"
    r"|generated (?:with|by) (?:\[?claude|an? ai|ai\b)"
    r"|noreply@anthropic\.com"
    r"|claude\.(?:ai|com)/code"
    r"|\U0001F916",
    re.IGNORECASE,
)

#: Token prefixes that must never appear in a diff (high signal, low false positives).
LEAK_PATTERN = (
    r"(sk-ant-|sk-proj-|ghp_|gho_|ghs_|github_pat_|xox[abprs]-|AKIA[0-9A-Z]{16}"
    r"|BEGIN [A-Z ]*PRIVATE KEY)"
)

_QUALITY_GATE_LINES = (
    "uv run ruff check . && uv run ruff format --check .",
    "uv run pytest -q",
    "uv export --frozen --format requirements-txt --no-hashes --no-emit-project \\",
    '  -o "$FACTORY_DIR/.work/requirements-audit.txt" \\',
    '  && uvx pip-audit --no-deps --disable-pip -r "$FACTORY_DIR/.work/requirements-audit.txt"',
    "git diff origin/{base}...HEAD | grep -nE '{secrets}' \\",
    '  && echo "POSSIBLE SECRET: fix before pushing" || echo "secret scan: clean"',
    "git log --format=%B origin/{base}..HEAD | grep -niE 'co-authored-by|generated with' \\",
    '  && echo "AI ATTRIBUTION FOUND: rewrite the commits" || echo "attribution check: clean"',
)


def quality_gate(base_branch: str) -> str:
    """Shell commands of the quality gate (adapt to the repository's tooling if not uv)."""
    text = "\n".join(_QUALITY_GATE_LINES)
    return text.replace("{base}", base_branch).replace("{secrets}", LEAK_PATTERN)


def pr_sections_markdown() -> str:
    return "\n".join(f"- `## {section}`" for section in PR_SECTIONS)


def pr_body_skeleton() -> str:
    return "\n\n".join(f"## {section}\n\nTODO" for section in PR_SECTIONS) + "\n"


def lint_pr_body(body: str) -> list[str]:
    """Problems that make a pull request body unacceptable (empty list when valid)."""
    problems: list[str] = []
    headings = [
        (match.group(1).strip(), match.start(), match.end())
        for match in re.finditer(r"^##[ \t]+(.+?)[ \t]*#*[ \t]*$", body, re.MULTILINE)
    ]
    titles = [title for title, _, _ in headings]
    for section in PR_SECTIONS:
        count = titles.count(section)
        if count == 0:
            problems.append(f"missing section: ## {section}")
        elif count > 1:
            problems.append(f"duplicated section: ## {section}")
    present = [title for title in titles if title in PR_SECTIONS]
    expected = [section for section in PR_SECTIONS if section in present]
    if present != expected and len(set(present)) == len(present):
        problems.append("sections are out of order: " + " > ".join(PR_SECTIONS))
    for index, (title, _, end) in enumerate(headings):
        if title not in PR_SECTIONS:
            continue
        next_start = headings[index + 1][1] if index + 1 < len(headings) else len(body)
        content = body[end:next_start].strip()
        if not content or content.upper() == "TODO":
            problems.append(f"empty section: ## {title}")
    if FORBIDDEN_ATTRIBUTION.search(body):
        problems.append("AI attribution is forbidden in the pull request body")
    return problems
