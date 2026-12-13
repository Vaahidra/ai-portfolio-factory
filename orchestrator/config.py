"""Load and validate the factory configuration (``configs/settings.yaml`` and ``projects.yaml``).

Everything is parsed into frozen dataclasses so the rest of the code never touches raw YAML.
Unknown keys are rejected: a typo in a budget key must fail loudly instead of being ignored.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

Mode = Literal["claude_code_session", "anthropic_api"]
ResearchProvider = Literal["session", "ollama", "anthropic_api"]
FallbackPolicy = Literal["dispatch", "skip"]

MODES: tuple[Mode, ...] = ("claude_code_session", "anthropic_api")
RESEARCH_PROVIDERS: tuple[ResearchProvider, ...] = ("session", "ollama", "anthropic_api")
FALLBACK_POLICIES: tuple[FallbackPolicy, ...] = ("dispatch", "skip")

#: Branches the factory must never write state to.
PROTECTED_BRANCHES = frozenset({"main", "master", "trunk", "develop", "production"})

REPO_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
PROJECT_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
REPO_PATH_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}$")
ENVIRONMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
WORKFLOW_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.ya?ml$")

_DISABLED_VALUES = frozenset({"0", "false", "no", "off", "disabled"})
_MISSING: Any = object()


class ConfigError(ValueError):
    """Raised when a configuration file is missing or invalid."""


# --------------------------------------------------------------------------- paths


@dataclass(frozen=True)
class FactoryPaths:
    """Every file the factory reads or writes, relative to one root directory."""

    root: Path

    @classmethod
    def discover(cls, root: Path | None = None) -> FactoryPaths:
        """Use ``root``, else ``$FACTORY_HOME``, else the checkout containing this package."""
        if root is not None:
            return cls(root.resolve())
        env_root = os.environ.get("FACTORY_HOME", "").strip()
        if env_root:
            return cls(Path(env_root).resolve())
        return cls(Path(__file__).resolve().parents[1])

    @property
    def configs_dir(self) -> Path:
        return self.root / "configs"

    @property
    def settings_file(self) -> Path:
        return self.configs_dir / "settings.yaml"

    @property
    def projects_file(self) -> Path:
        return self.configs_dir / "projects.yaml"

    @property
    def prompts_dir(self) -> Path:
        return self.root / "prompts"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def schedule_file(self) -> Path:
        return self.state_dir / "schedule.json"

    @property
    def history_file(self) -> Path:
        return self.state_dir / "history.json"

    @property
    def current_run_file(self) -> Path:
        return self.state_dir / "current_run.json"

    @property
    def reserved_run_file(self) -> Path:
        """Run prepared by the fire workflow for the session it starts (synced)."""
        return self.state_dir / "reserved_run.json"

    @property
    def brief_file(self) -> Path:
        return self.state_dir / "brief.md"

    @property
    def watch_md_file(self) -> Path:
        return self.state_dir / "watch.md"

    @property
    def watch_json_file(self) -> Path:
        return self.state_dir / "watch.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "lock"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def ledger_file(self) -> Path:
        return self.logs_dir / "usage.jsonl"

    @property
    def work_dir(self) -> Path:
        return self.root / ".work"


# ------------------------------------------------------------------------ settings


@dataclass(frozen=True)
class Window:
    """Daily window ``[start, end)`` in which the random slot is drawn."""

    start: time
    end: time

    @property
    def start_minute(self) -> int:
        return self.start.hour * 60 + self.start.minute

    @property
    def end_minute(self) -> int:
        return self.end.hour * 60 + self.end.minute


@dataclass(frozen=True)
class BudgetSettings:
    """Metered API guard rails. A zero budget means API usage is refused."""

    api_daily_eur: float = 0.0
    api_monthly_eur: float = 0.0
    eur_per_mtok_in: float = 0.0
    eur_per_mtok_out: float = 0.0


@dataclass(frozen=True)
class SelectionSettings:
    """Weights of the project scoring function (see ``project_selector``)."""

    weight_priority: float = 0.40
    weight_completion: float = 0.35
    weight_recency: float = 0.25
    recency_cap_days: int = 14
    repeat_window: int = 2
    repeat_penalty: float = 100.0


@dataclass(frozen=True)
class TriggerSettings:
    """How ``plan.yml`` delays ``fire.yml`` until the slot (GitHub environment wait timer)."""

    environment: str = "factory-slot"
    fire_workflow: str = "fire.yml"
    #: What ``plan.yml`` does when it cannot set the wait timer (no ``FACTORY_ADMIN_TOKEN``).
    fallback: FallbackPolicy = "dispatch"


@dataclass(frozen=True)
class GithubSettings:
    factory_repo: str
    base_branch: str = "main"
    state_branch: str = "state"
    branch_prefix: str = "factory/"


@dataclass(frozen=True)
class OllamaSettings:
    base_url: str = "http://localhost:11434"
    model: str = "llama3.2"
    timeout_seconds: float = 120.0


@dataclass(frozen=True)
class WatchSettings:
    repos: tuple[str, ...]
    releases_per_repo: int = 3
    max_lines: int = 40


@dataclass(frozen=True)
class Settings:
    """Validated content of ``configs/settings.yaml``."""

    enabled: bool
    timezone: str
    window: Window
    min_gap_minutes: int
    mode: Mode
    model: str
    max_runtime_minutes: int
    max_runs_per_day: int
    research_provider: ResearchProvider
    budget: BudgetSettings
    selection: SelectionSettings
    trigger: TriggerSettings
    github: GithubSettings
    ollama: OllamaSettings
    watch: WatchSettings

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class Project:
    """One portfolio repository the factory can work on."""

    name: str
    repo: str
    priority: int
    themes: tuple[str, ...]
    roadmap: str = "ROADMAP.md"
    enabled: bool = True
    base_branch: str | None = None
    local_roadmap: Path | None = None


# -------------------------------------------------------------------------- reader


class _Reader:
    """Typed accessor over a YAML mapping that reports precise error locations."""

    def __init__(self, data: object, where: str) -> None:
        if not isinstance(data, Mapping):
            raise ConfigError(f"{where}: expected a mapping, got {type(data).__name__}")
        self._data = cast(Mapping[str, Any], data)
        self._where = where
        self._seen: set[str] = set()

    def raw(self, key: str, default: Any) -> Any:
        self._seen.add(key)
        if key in self._data and self._data[key] is not None:
            return self._data[key]
        if default is _MISSING:
            raise ConfigError(f"{self._where}.{key}: required value is missing")
        return default

    def string(self, key: str, default: Any = _MISSING) -> str:
        value = self.raw(key, default)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{self._where}.{key}: expected a non-empty string")
        return value.strip()

    def boolean(self, key: str, default: Any = _MISSING) -> bool:
        value = self.raw(key, default)
        if not isinstance(value, bool):
            raise ConfigError(f"{self._where}.{key}: expected true or false")
        return value

    def integer(
        self, key: str, default: Any = _MISSING, *, minimum: int = 0, maximum: int | None = None
    ) -> int:
        value = self.raw(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{self._where}.{key}: expected an integer")
        if value < minimum or (maximum is not None and value > maximum):
            bounds = f">= {minimum}" if maximum is None else f"in [{minimum}, {maximum}]"
            raise ConfigError(f"{self._where}.{key}: must be {bounds}, got {value}")
        return value

    def number(self, key: str, default: Any = _MISSING, *, minimum: float = 0.0) -> float:
        value = self.raw(key, default)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ConfigError(f"{self._where}.{key}: expected a number")
        if value < minimum:
            raise ConfigError(f"{self._where}.{key}: must be >= {minimum}, got {value}")
        return float(value)

    def clock(self, key: str) -> time:
        """Parse ``"HH:MM"``. Unquoted YAML 1.1 values such as ``18:00`` arrive as the
        sexagesimal integer 1080, which is also the number of minutes since midnight."""
        value = self.raw(key, _MISSING)
        if isinstance(value, bool):
            raise ConfigError(f'{self._where}.{key}: expected a time such as "08:00"')
        if isinstance(value, int):
            minutes = value
        elif isinstance(value, str) and re.fullmatch(r"\d{1,2}:\d{2}", value.strip()):
            hours, mins = (int(part) for part in value.strip().split(":"))
            if mins >= 60:
                raise ConfigError(f"{self._where}.{key}: invalid time {value!r}")
            minutes = hours * 60 + mins
        else:
            raise ConfigError(f'{self._where}.{key}: expected a time such as "08:00"')
        if not 0 <= minutes < 24 * 60:
            raise ConfigError(f"{self._where}.{key}: time must be within one day")
        return time(minutes // 60, minutes % 60)

    def strings(self, key: str, default: Any = _MISSING) -> tuple[str, ...]:
        value = self.raw(key, default)
        if not isinstance(value, list | tuple) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise ConfigError(f"{self._where}.{key}: expected a list of strings")
        return tuple(item.strip() for item in value)

    def section(self, key: str) -> _Reader:
        return _Reader(self.raw(key, {}), f"{self._where}.{key}")

    def finish(self) -> None:
        unknown = sorted(set(self._data) - self._seen)
        if unknown:
            raise ConfigError(f"{self._where}: unknown key(s): {', '.join(unknown)}")


def _load_yaml(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"configuration file not found: {path}") from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name}: invalid YAML: {exc}") from None


def _validate_repo(value: str, where: str) -> str:
    if not REPO_PATTERN.fullmatch(value):
        raise ConfigError(f"{where}: {value!r} is not an 'owner/name' repository")
    return value


def _validate_branch(value: str, where: str) -> str:
    if not BRANCH_PATTERN.fullmatch(value) or ".." in value or value.endswith((".", "/", ".lock")):
        raise ConfigError(f"{where}: {value!r} is not a valid branch name")
    return value


def kill_switch_engaged(env: Mapping[str, str] | None = None) -> bool:
    """True when ``FACTORY_ENABLED`` explicitly disables the factory (never enables it)."""
    source = os.environ if env is None else env
    return source.get("FACTORY_ENABLED", "").strip().lower() in _DISABLED_VALUES


# ------------------------------------------------------------------------- loaders


def parse_settings(data: object, env: Mapping[str, str] | None = None) -> Settings:
    """Validate the raw ``settings.yaml`` mapping."""
    root = _Reader(data, "settings")

    timezone = root.string("timezone", "Europe/Paris")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"settings.timezone: unknown time zone {timezone!r}") from None

    window_reader = root.section("window")
    window = Window(start=window_reader.clock("start"), end=window_reader.clock("end"))
    window_reader.finish()
    if window.start_minute >= window.end_minute:
        raise ConfigError("settings.window: start must be earlier than end")

    mode = root.string("mode", "claude_code_session")
    if mode not in MODES:
        raise ConfigError(f"settings.mode: expected one of {', '.join(MODES)}, got {mode!r}")
    research = root.string("research_provider", "session")
    if research not in RESEARCH_PROVIDERS:
        raise ConfigError(
            f"settings.research_provider: expected one of {', '.join(RESEARCH_PROVIDERS)}"
        )

    budget_reader = root.section("budget")
    budget = BudgetSettings(
        api_daily_eur=budget_reader.number("api_daily_eur", 0.0),
        api_monthly_eur=budget_reader.number("api_monthly_eur", 0.0),
        eur_per_mtok_in=budget_reader.number("eur_per_mtok_in", 0.0),
        eur_per_mtok_out=budget_reader.number("eur_per_mtok_out", 0.0),
    )
    budget_reader.finish()

    selection_reader = root.section("selection")
    selection = SelectionSettings(
        weight_priority=selection_reader.number("weight_priority", 0.40),
        weight_completion=selection_reader.number("weight_completion", 0.35),
        weight_recency=selection_reader.number("weight_recency", 0.25),
        recency_cap_days=selection_reader.integer("recency_cap_days", 14, minimum=1),
        repeat_window=selection_reader.integer("repeat_window", 2),
        repeat_penalty=selection_reader.number("repeat_penalty", 100.0),
    )
    selection_reader.finish()

    trigger_reader = root.section("trigger")
    environment = trigger_reader.string("environment", "factory-slot")
    if not ENVIRONMENT_PATTERN.fullmatch(environment):
        raise ConfigError(f"settings.trigger.environment: invalid name {environment!r}")
    fire_workflow = trigger_reader.string("fire_workflow", "fire.yml")
    if not WORKFLOW_PATTERN.fullmatch(fire_workflow):
        raise ConfigError("settings.trigger.fire_workflow: expected a file name such as fire.yml")
    fallback = trigger_reader.string("fallback", "dispatch")
    if fallback not in FALLBACK_POLICIES:
        raise ConfigError(
            "settings.trigger.fallback: expected one of " + ", ".join(FALLBACK_POLICIES)
        )
    trigger = TriggerSettings(
        environment=environment,
        fire_workflow=fire_workflow,
        fallback=fallback,
    )
    trigger_reader.finish()

    github_reader = root.section("github")
    github = GithubSettings(
        factory_repo=_validate_repo(
            github_reader.string("factory_repo"), "settings.github.factory_repo"
        ),
        base_branch=_validate_branch(
            github_reader.string("base_branch", "main"), "settings.github.base_branch"
        ),
        state_branch=_validate_branch(
            github_reader.string("state_branch", "state"), "settings.github.state_branch"
        ),
        branch_prefix=github_reader.string("branch_prefix", "factory/"),
    )
    github_reader.finish()
    if github.state_branch in PROTECTED_BRANCHES:
        raise ConfigError(
            f"settings.github.state_branch: refusing to write state to {github.state_branch!r}"
        )
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/", github.branch_prefix):
        raise ConfigError("settings.github.branch_prefix: expected something like 'factory/'")

    ollama_reader = root.section("ollama")
    ollama = OllamaSettings(
        base_url=ollama_reader.string("base_url", "http://localhost:11434"),
        model=ollama_reader.string("model", "llama3.2"),
        timeout_seconds=ollama_reader.number("timeout_seconds", 120.0, minimum=1.0),
    )
    ollama_reader.finish()

    watch_reader = root.section("watch")
    watch = WatchSettings(
        repos=tuple(
            _validate_repo(repo, "settings.watch.repos") for repo in watch_reader.strings("repos")
        ),
        releases_per_repo=watch_reader.integer("releases_per_repo", 3, minimum=1, maximum=10),
        max_lines=watch_reader.integer("max_lines", 40, minimum=10, maximum=200),
    )
    watch_reader.finish()

    settings = Settings(
        enabled=root.boolean("enabled", True) and not kill_switch_engaged(env),
        timezone=timezone,
        window=window,
        min_gap_minutes=root.integer("min_gap_minutes", 90, maximum=12 * 60),
        mode=mode,
        model=root.string("model"),
        max_runtime_minutes=root.integer("max_runtime_minutes", 45, minimum=1, maximum=24 * 60),
        max_runs_per_day=root.integer("max_runs_per_day", 1, minimum=0, maximum=24),
        research_provider=research,
        budget=budget,
        selection=selection,
        trigger=trigger,
        github=github,
        ollama=ollama,
        watch=watch,
    )
    root.finish()
    return settings


def parse_projects(data: object, root_dir: Path | None = None) -> tuple[Project, ...]:
    """Validate the raw ``projects.yaml`` mapping."""
    top = _Reader(data, "projects")
    raw_projects = top.raw("projects", _MISSING)
    top.finish()
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ConfigError("projects.projects: expected a non-empty list")

    projects: list[Project] = []
    for index, raw in enumerate(raw_projects):
        where = f"projects[{index}]"
        item = _Reader(raw, where)
        name = item.string("name")
        if not PROJECT_NAME_PATTERN.fullmatch(name):
            raise ConfigError(f"{where}.name: {name!r} must be lowercase kebab-case")
        roadmap = item.string("roadmap", "ROADMAP.md")
        if not REPO_PATH_PATTERN.fullmatch(roadmap) or ".." in roadmap:
            raise ConfigError(f"{where}.roadmap: {roadmap!r} is not a safe repository path")
        base_branch = item.raw("base_branch", None)
        if base_branch is not None:
            base_branch = _validate_branch(str(base_branch), f"{where}.base_branch")
        local = item.raw("local_roadmap", None)
        local_path: Path | None = None
        if local is not None:
            local_path = Path(str(local))
            if not local_path.is_absolute() and root_dir is not None:
                local_path = root_dir / local_path
        projects.append(
            Project(
                name=name,
                repo=_validate_repo(item.string("repo"), f"{where}.repo"),
                priority=item.integer("priority", 3, minimum=1, maximum=5),
                themes=item.strings("themes", ()),
                roadmap=roadmap,
                enabled=item.boolean("enabled", True),
                base_branch=base_branch,
                local_roadmap=local_path,
            )
        )
        item.finish()

    names = [project.name for project in projects]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ConfigError(f"projects: duplicate name(s): {', '.join(duplicates)}")
    return tuple(projects)


def load_settings(paths: FactoryPaths, env: Mapping[str, str] | None = None) -> Settings:
    return parse_settings(_load_yaml(paths.settings_file), env)


def load_projects(paths: FactoryPaths) -> tuple[Project, ...]:
    return parse_projects(_load_yaml(paths.projects_file), paths.root)
