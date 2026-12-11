"""Tech watch without any LLM: latest GitHub releases of tracked projects, as a short digest.

The digest (``state/watch.md``, at most ``max_lines`` lines) is written for the daily session
to skim and decide whether a release matters for the task at hand. A snapshot of the latest
tag per repository (``state/watch.json``) lets the next digest flag what is new.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from orchestrator.gh import GhClient, GhError

#: Without a previous snapshot, releases younger than this are flagged as new.
FRESH_DAYS = 7
SUMMARY_LENGTH = 110


@dataclass(frozen=True)
class Release:
    tag: str
    name: str
    published: date | None
    url: str
    prerelease: bool
    summary: str


@dataclass(frozen=True)
class RepoReleases:
    repo: str
    releases: tuple[Release, ...]
    error: str | None = None


def summarize_body(body: str | None, limit: int = SUMMARY_LENGTH) -> str:
    """First meaningful line of release notes, stripped of markdown noise."""
    for line in (body or "").splitlines():
        text = line.strip()
        if not text or text.startswith(("#", "<!--", "---", "|", "```")):
            continue
        text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links and images
        text = re.sub(r"^[-*+]\s+|^\d+\.\s+", "", text)  # list markers
        text = re.sub(r"[*_`]+", "", text).strip()
        if not text:
            continue
        return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."
    return ""


def parse_release(data: Mapping[str, Any]) -> Release:
    published: date | None = None
    raw_date = data.get("published_at")
    if isinstance(raw_date, str) and raw_date:
        try:
            published = datetime.fromisoformat(raw_date.replace("Z", "+00:00")).date()
        except ValueError:
            published = None
    tag = str(data.get("tag_name") or data.get("name") or "untagged")
    return Release(
        tag=tag,
        name=str(data.get("name") or tag),
        published=published,
        url=str(data.get("html_url") or ""),
        prerelease=bool(data.get("prerelease", False)),
        summary=summarize_body(data.get("body") if isinstance(data.get("body"), str) else None),
    )


def fetch_all(gh: GhClient, repos: Sequence[str], per_page: int) -> list[RepoReleases]:
    """Fetch every repository; a failure is recorded per repository, never raised."""
    results: list[RepoReleases] = []
    for repo in repos:
        try:
            payload = gh.releases(repo, per_page=per_page)
        except (GhError, ValueError) as exc:
            results.append(RepoReleases(repo, (), error=str(exc)[:80]))
            continue
        releases = tuple(
            parse_release(item) for item in payload[:per_page] if not item.get("draft", False)
        )
        results.append(RepoReleases(repo, releases))
    return results


def new_releases(result: RepoReleases, previous_tag: str | None, today: date) -> list[Release]:
    """Releases published since the previous digest (or within ``FRESH_DAYS`` without one)."""
    if previous_tag is None:
        horizon = today - timedelta(days=FRESH_DAYS)
        return [r for r in result.releases if r.published is not None and r.published >= horizon]
    fresh: list[Release] = []
    for release in result.releases:
        if release.tag == previous_tag:
            break
        fresh.append(release)
    return fresh


def snapshot(results: Sequence[RepoReleases], previous: Mapping[str, str]) -> dict[str, str]:
    """Latest tag per repository; keeps the previous tag when a fetch failed."""
    latest = dict(previous)
    for result in results:
        if result.releases:
            latest[result.repo] = result.releases[0].tag
    return latest


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def build_digest(
    results: Sequence[RepoReleases],
    *,
    today: date,
    previous: Mapping[str, str],
    max_lines: int,
) -> str:
    """Markdown digest, guaranteed to fit in ``max_lines`` lines."""
    header = [
        f"# Tech watch - {today.isoformat()}",
        "",
        "Latest releases of tracked projects, collected without any LLM. "
        "Use only what matters for today's task.",
        "",
        "| Repository | Latest | Published | Previous |",
        "|---|---|---|---|",
    ]
    rows: list[str] = []
    fresh_items: list[tuple[str, Release]] = []
    for result in results:
        if result.error:
            rows.append(f"| {result.repo} | unavailable: {_cell(result.error)} | - | - |")
            continue
        if not result.releases:
            rows.append(f"| {result.repo} | no releases | - | - |")
            continue
        fresh = new_releases(result, previous.get(result.repo), today)
        fresh_items.extend((result.repo, release) for release in fresh)
        latest = result.releases[0]
        flags = (" (new)" if latest in fresh else "") + (" (pre)" if latest.prerelease else "")
        published = latest.published.isoformat() if latest.published else "-"
        older = ", ".join(_cell(release.tag) for release in result.releases[1:]) or "-"
        rows.append(f"| {result.repo} | {_cell(latest.tag)}{flags} | {published} | {older} |")

    room_for_rows = max_lines - len(header)
    if len(rows) > room_for_rows:
        hidden = len(rows) - (room_for_rows - 1)
        rows = [*rows[: room_for_rows - 1], f"| ... {hidden} more repositories | | | |"]
    lines = header + rows

    room = max_lines - len(lines) - 2  # blank line + section title
    if fresh_items and room > 0:
        lines += ["", "## New since last digest"]
        shown = fresh_items if len(fresh_items) <= room else fresh_items[: room - 1]
        for repo, release in shown:
            summary = f": {release.summary}" if release.summary else ""
            link = f" <{release.url}>" if release.url else ""
            lines.append(f"- {repo} {release.tag}{summary}{link}")
        if len(shown) < len(fresh_items):
            lines.append(f"- ... and {len(fresh_items) - len(shown)} more")
    return "\n".join(lines[:max_lines]) + "\n"
