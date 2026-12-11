from __future__ import annotations

from datetime import date
from typing import Any

from orchestrator.gh import GhClient, GhError
from orchestrator.watch import (
    RepoReleases,
    build_digest,
    fetch_all,
    new_releases,
    parse_release,
    snapshot,
    summarize_body,
)
from tests.conftest import FakeGh

TODAY = date(2026, 12, 11)


def release(tag: str, published: str = "2026-12-01T10:00:00Z", **extra: Any) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "name": extra.pop("name", tag),
        "published_at": published,
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "body": extra.pop("body", f"## Highlights\n\n- Feature shipped in **{tag}**"),
        "prerelease": extra.pop("prerelease", False),
        "draft": extra.pop("draft", False),
    }


class TestParsing:
    def test_summary_strips_markdown_noise(self) -> None:
        body = (
            "<!-- comment -->\n## What's new\n\n* Added [hybrid search](https://x.y) to `Engine`\n"
        )
        assert summarize_body(body) == "Added hybrid search to Engine"

    def test_summary_is_truncated(self) -> None:
        summary = summarize_body("word " * 100, limit=40)
        assert len(summary) <= 40
        assert summary.endswith("...")

    def test_release_fields(self) -> None:
        parsed = parse_release(release("v1.2.0", prerelease=True))
        assert parsed.tag == "v1.2.0"
        assert parsed.published == date(2026, 12, 1)
        assert parsed.prerelease
        assert parsed.summary == "Feature shipped in v1.2.0"

    def test_missing_fields_do_not_crash(self) -> None:
        parsed = parse_release({"published_at": "not a date"})
        assert parsed.tag == "untagged"
        assert parsed.published is None
        assert parsed.summary == ""


class TestFetch:
    def test_errors_are_isolated_per_repository(self, fake_gh: FakeGh) -> None:
        fake_gh.releases["good/repo"] = [
            release("v2"),
            release("v1"),
            release("v0-draft", draft=True),
        ]
        fake_gh.failures["repos/bad/repo/releases?per_page=3"] = GhError("HTTP 403 rate limit")
        results = fetch_all(GhClient(fake_gh), ["good/repo", "bad/repo"], per_page=3)
        assert [r.tag for r in results[0].releases] == ["v2", "v1"]
        assert results[1].error is not None
        assert "rate limit" in results[1].error


class TestDigest:
    def results(self) -> list[RepoReleases]:
        return [
            RepoReleases(
                "anthropics/claude-code",
                (
                    parse_release(release("v2.1.3", "2026-12-10T08:00:00Z")),
                    parse_release(release("v2.1.2", "2026-12-03T08:00:00Z")),
                    parse_release(release("v2.1.1", "2026-11-20T08:00:00Z")),
                ),
            ),
            RepoReleases("modelcontextprotocol/modelcontextprotocol", ()),
            RepoReleases("qdrant/qdrant", (), error="HTTP 403 | rate limited"),
        ]

    def test_digest_table(self) -> None:
        digest = build_digest(self.results(), today=TODAY, previous={}, max_lines=40)
        assert digest.startswith("# Tech watch - 2026-12-11")
        assert "| anthropics/claude-code | v2.1.3 (new) | 2026-12-10 | v2.1.2, v2.1.1 |" in digest
        assert "| modelcontextprotocol/modelcontextprotocol | no releases | - | - |" in digest
        assert "unavailable: HTTP 403 \\| rate limited" in digest  # pipes are escaped

    def test_new_since_previous_snapshot(self) -> None:
        result = self.results()[0]
        fresh = new_releases(result, "v2.1.2", TODAY)
        assert [r.tag for r in fresh] == ["v2.1.3"]
        assert new_releases(result, "v2.1.3", TODAY) == []
        # unknown previous tag: more than `per_page` releases happened, all are new
        assert len(new_releases(result, "v1.0.0", TODAY)) == 3

    def test_without_snapshot_only_recent_releases_are_new(self) -> None:
        fresh = new_releases(self.results()[0], None, TODAY)
        assert [r.tag for r in fresh] == ["v2.1.3"]  # v2.1.2 is 8 days old: outside 7 days

    def test_digest_never_exceeds_the_line_budget(self) -> None:
        many = [
            RepoReleases(
                f"org/repo{i}",
                tuple(
                    parse_release(release(f"v{i}.{j}", "2026-12-10T00:00:00Z")) for j in range(3)
                ),
            )
            for i in range(60)
        ]
        for max_lines in (10, 25, 40):
            digest = build_digest(many, today=TODAY, previous={}, max_lines=max_lines)
            assert len(digest.splitlines()) <= max_lines
            assert "more" in digest

    def test_new_section_is_truncated_with_a_counter(self) -> None:
        repos = [
            RepoReleases(
                f"org/r{i}",
                tuple(parse_release(release(f"v{j}", "2026-12-10T00:00:00Z")) for j in range(3)),
            )
            for i in range(12)
        ]
        digest = build_digest(repos, today=TODAY, previous={}, max_lines=40)
        lines = digest.splitlines()
        assert len(lines) == 40
        assert lines[-1].startswith("- ... and ")

    def test_snapshot_keeps_previous_tags_on_failure(self) -> None:
        latest = snapshot(self.results(), {"qdrant/qdrant": "v1.9.0"})
        assert latest == {"anthropics/claude-code": "v2.1.3", "qdrant/qdrant": "v1.9.0"}
