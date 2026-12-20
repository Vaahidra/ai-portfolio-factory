"""Command-line interface: ``python -m orchestrator <command>``.

Every command prints one JSON document on stdout (easy for a session or a workflow to parse)
and exits with: 0 = proceed / ok, 1 = error, 2 = usage error, 3 = nothing to do now,
4 = refused by a guard (budget, mode, lock).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from agents.base import TemplateError
from agents.reviewer import lint_pr_body
from orchestrator.budget import OUTCOMES
from orchestrator.config import ConfigError, FactoryPaths, load_settings
from orchestrator.execution_manager import EXIT_ERROR, EXIT_OK, ExecutionManager, UsageError
from orchestrator.gh import GhError
from orchestrator.randomizer import SchedulerError
from orchestrator.state_sync import SyncError, pull_state, push_state
from orchestrator.storage import StateError
from orchestrator.trigger import (
    DryRunTrigger,
    TriggerError,
    admin_gh_from_env,
    github_scheduler_from_env,
    routine_from_env,
)

EXPECTED_ERRORS = (
    ConfigError,
    StateError,
    SchedulerError,
    UsageError,
    SyncError,
    GhError,
    TriggerError,
    TemplateError,
    OSError,
    ValueError,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m orchestrator",
        description="AI Portfolio Factory: LLM-free daily orchestration.",
    )
    parser.add_argument(
        "--root", type=Path, help="factory root (default: $FACTORY_HOME or this checkout)"
    )
    parser.add_argument(
        "--now", help="override the current time (ISO 8601), for simulations and tests"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log to stderr")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    plan = sub.add_parser("plan", help="draw or show the daily slot")
    plan.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD (default: today)")

    nxt = sub.add_parser("next", help="select project and task, write state/brief.md")
    nxt.add_argument(
        "--force", action="store_true", help="ignore the slot time (guards still apply)"
    )

    record = sub.add_parser("record", help="record the outcome of the current run")
    record.add_argument("--outcome", required=True, choices=OUTCOMES)
    record.add_argument("--pr-url", help="https://github.com/... pull request URL")
    record.add_argument("--notes", help="one line: what happened")
    record.add_argument("--tokens-in", type=int)
    record.add_argument("--tokens-out", type=int)
    record.add_argument("--cost-eur", type=float, help="metered cost, if any")
    record.add_argument("--duration-s", type=float, help="default: since `next`")
    record.add_argument("--project", help="only for a run started without `next`")
    record.add_argument("--task", help="only for a run started without `next`")

    watch = sub.add_parser("watch", help="refresh the tech-watch digest (no LLM)")
    watch.add_argument(
        "--max-age-hours", type=float, help="skip when the current digest is younger"
    )

    sub.add_parser("status", help="schedule, lock, budget and recent runs")

    schedule = sub.add_parser(
        "schedule",
        help="plan workflow (safety net): dispatch today's fire.yml unless it already is",
    )
    schedule.add_argument(
        "--dry-run", action="store_true", help="compute the delay, call nothing on GitHub"
    )
    schedule.add_argument(
        "--force",
        action="store_true",
        help="dispatch even if today is already dispatched or a fire run is pending",
    )

    chain = sub.add_parser(
        "chain", help="end of fire.yml: draw tomorrow's slot, set the timer, dispatch tomorrow"
    )
    chain.add_argument(
        "--dry-run", action="store_true", help="compute the delay, call nothing on GitHub"
    )

    clean = sub.add_parser(
        "clean-prs", help="remove the platform footer from open factory/ pull requests"
    )
    clean.add_argument(
        "--dry-run", action="store_true", help="list what would be edited, edit nothing"
    )

    fire = sub.add_parser("fire", help="fire workflow: guards, then start the cloud session")
    fire.add_argument(
        "--date", type=date.fromisoformat, required=True, help="the date plan.yml dispatched"
    )
    fire.add_argument("--dry-run", action="store_true", help="never call the routine endpoint")
    fire.add_argument(
        "--sync",
        action="store_true",
        help="push the reservation to the state branch before calling the routine",
    )

    sync = sub.add_parser("sync", help="pull or push the factory state branch")
    sync.add_argument("direction", choices=("pull", "push"))
    sync.add_argument("--message", default="chore(state): update factory state")
    sync.add_argument("--remote", default="origin")

    lint = sub.add_parser("lint-pr", help="validate a pull request body file")
    lint.add_argument("path", type=Path)
    return parser


def parse_now(value: str | None, tz: ZoneInfo) -> datetime:
    """Current time, or ``value`` (naive values are read in the factory time zone)."""
    if value is None:
        return datetime.now(tz)
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=tz)


def _emit(data: dict[str, Any]) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _lint_pr(path: Path) -> int:
    problems = lint_pr_body(path.read_text(encoding="utf-8"))
    _emit({"status": "ok" if not problems else "invalid", "problems": problems})
    return EXIT_OK if not problems else EXIT_ERROR


def _run(args: argparse.Namespace) -> int:
    if args.command == "lint-pr":
        return _lint_pr(args.path)
    paths = FactoryPaths.discover(args.root)
    if args.command == "sync":
        branch = load_settings(paths).github.state_branch
        if args.direction == "pull":
            result = pull_state(paths.root, branch, remote=args.remote)
        else:
            result = push_state(paths.root, branch, args.message, remote=args.remote)
        _emit(result.to_dict())
        return EXIT_OK

    manager = ExecutionManager.from_paths(paths)
    now = parse_now(args.now, manager.tz)
    if args.command == "plan":
        outcome = manager.plan(now, args.date)
    elif args.command == "next":
        outcome = manager.next(now, force=args.force)
    elif args.command == "record":
        outcome = manager.record(
            now,
            args.outcome,
            pr_url=args.pr_url,
            notes=args.notes,
            tokens_in=args.tokens_in,
            tokens_out=args.tokens_out,
            cost_eur=args.cost_eur,
            duration_s=args.duration_s,
            project=args.project,
            task=args.task,
        )
    elif args.command == "watch":
        outcome = manager.watch(now, args.max_age_hours)
    elif args.command == "status":
        outcome = manager.status(now)
    elif args.command == "schedule":
        github = None if args.dry_run else github_scheduler_from_env(manager.settings)
        outcome = manager.schedule(now, github=github, dry_run=args.dry_run, force=args.force)
    elif args.command == "chain":
        github = None if args.dry_run else github_scheduler_from_env(manager.settings)
        outcome = manager.chain(now, github=github, dry_run=args.dry_run)
    elif args.command == "clean-prs":
        outcome = manager.clean_prs(admin=admin_gh_from_env(), dry_run=args.dry_run)
    elif args.command == "fire":
        routine = DryRunTrigger("dry run requested") if args.dry_run else routine_from_env()
        branch = manager.settings.github.state_branch

        def publish(message: str) -> object:
            return push_state(paths.root, branch, message)

        outcome = manager.fire(
            now, args.date, routine=routine, publish=publish if args.sync else None
        )
    else:  # pragma: no cover - argparse rejects unknown commands
        raise UsageError(f"unknown command {args.command!r}")
    _emit(outcome.to_dict())
    return outcome.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return _run(args)
    except EXPECTED_ERRORS as exc:
        _emit({"status": "error", "error": str(exc)})
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
