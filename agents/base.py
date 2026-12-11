"""Role definitions and the tiny template engine used to render prompts.

Templates live in ``prompts/*.md`` and use ``{{ name }}`` placeholders. Dollar signs and single
braces stay untouched, so shell snippets and JSON examples can be written verbatim. A missing
context key is an error: a prompt with a hole in it is worse than no prompt.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")


class TemplateError(ValueError):
    """A template references context keys that were not provided."""


def placeholders(template: str) -> set[str]:
    return {match.group(1) for match in _PLACEHOLDER.finditer(template)}


def render_template(template: str, context: Mapping[str, object]) -> str:
    missing = sorted(placeholders(template) - set(context))
    if missing:
        raise TemplateError(f"missing context key(s): {', '.join(missing)}")
    return _PLACEHOLDER.sub(lambda match: str(context[match.group(1)]), template)


@dataclass(frozen=True)
class Role:
    """One step of the daily run, rendered from ``prompts/<template>``.

    ``requires_tools`` marks roles that must clone, edit, test and push: only a Claude Code
    session can execute them. Roles without tools can also run on a text-only provider.
    """

    name: str
    title: str
    template: str
    purpose: str
    requires_tools: bool

    def load(self, prompts_dir: Path) -> str:
        return (prompts_dir / self.template).read_text(encoding="utf-8")

    def render(self, context: Mapping[str, object], prompts_dir: Path) -> str:
        try:
            return render_template(self.load(prompts_dir), context).strip() + "\n"
        except TemplateError as exc:
            raise TemplateError(f"{self.template}: {exc}") from None
