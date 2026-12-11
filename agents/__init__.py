"""Agent roles (researcher, developer, reviewer) and the providers that execute them."""

from agents.base import Role, TemplateError, render_template
from agents.developer import DEVELOPER
from agents.researcher import RESEARCHER
from agents.reviewer import REVIEWER

#: Roles in the order the daily session executes them.
ROLES: tuple[Role, ...] = (RESEARCHER, DEVELOPER, REVIEWER)

__all__ = [
    "DEVELOPER",
    "RESEARCHER",
    "REVIEWER",
    "ROLES",
    "Role",
    "TemplateError",
    "render_template",
]
