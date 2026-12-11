from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.config import Project
from orchestrator.gh import GhClient, GhError
from orchestrator.task_manager import (
    DEFAULT_PRIORITY,
    RoadmapError,
    available_tasks,
    branch_matches,
    fetch_roadmap_text,
    load_roadmap,
    parse_roadmap,
    pick_task,
    slugify,
)
from tests.conftest import FIXTURES, REPO_ROOT, FakeGh

SAMPLE = (FIXTURES / "roadmap_sample.md").read_text(encoding="utf-8")


def project(**overrides: object) -> Project:
    values: dict[str, object] = {
        "name": "demo",
        "repo": "Vaahidra/demo",
        "priority": 2,
        "themes": ("rag",),
    }
    values.update(overrides)
    return Project(**values)  # type: ignore[arg-type]


class TestParseRoadmap:
    def test_counts_tasks_and_done_items(self) -> None:
        roadmap = parse_roadmap(SAMPLE)
        assert roadmap.total == 9
        assert roadmap.done_count == 2
        assert roadmap.completion_ratio == pytest.approx(2 / 9)

    def test_phases_sections_and_line_numbers(self) -> None:
        tasks = {task.line: task for task in parse_roadmap(SAMPLE).tasks}
        assert tasks[4].phase is None
        assert tasks[4].section is None
        assert tasks[11].phase == 1
        assert tasks[11].section == "Phase 1: Foundations"
        assert tasks[15].phase == 2
        assert tasks[15].section == "Phase 2 - Retrieval"
        assert tasks[25].phase is None
        assert tasks[25].section == "Ideas"

    def test_priority_tags_are_parsed_and_stripped(self) -> None:
        tasks = {task.line: task for task in parse_roadmap(SAMPLE).tasks}
        assert tasks[11].priority == 1
        assert tasks[11].tagged
        assert tasks[11].title == "Add a retry policy to the executor"
        assert tasks[10].priority == DEFAULT_PRIORITY
        assert not tasks[10].tagged
        assert tasks[25].priority == 5

    def test_uppercase_x_star_and_plus_bullets(self) -> None:
        tasks = {task.line: task for task in parse_roadmap(SAMPLE).tasks}
        assert tasks[9].done is True
        assert tasks[15].title == "Hybrid BM25 + dense retrieval"
        assert tasks[17].title == "Document the architecture"

    def test_code_fences_and_malformed_items_are_ignored(self) -> None:
        titles = [task.title for task in parse_roadmap(SAMPLE).tasks]
        assert not any("code fence" in title for title in titles)
        assert not any("checkbox" in title for title in titles)
        assert "" not in titles  # "- [ ] (P3)" has no title

    def test_duplicate_titles_get_unique_slugs(self) -> None:
        tasks = {task.line: task for task in parse_roadmap(SAMPLE).tasks}
        assert tasks[10].slug == "document-the-architecture"
        assert tasks[17].slug == "document-the-architecture-2"

    def test_raw_line_is_kept_for_ticking_the_checkbox(self) -> None:
        tasks = {task.line: task for task in parse_roadmap(SAMPLE).tasks}
        assert tasks[11].raw == "- [ ] Add a retry policy to the executor (P1)"

    def test_empty_roadmap(self) -> None:
        roadmap = parse_roadmap("# Nothing yet\n")
        assert roadmap.total == 0
        assert roadmap.completion_ratio == 0.0

    def test_factory_roadmap_dogfooding(self) -> None:
        roadmap = parse_roadmap((REPO_ROOT / "ROADMAP.md").read_text(encoding="utf-8"))
        assert roadmap.total >= 5
        assert roadmap.done_count >= 1
        assert pick_task(roadmap.open_tasks) is not None


class TestSlugify:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Hybrid BM25 + dense retrieval", "hybrid-bm25-dense-retrieval"),
            ("Évaluer un cache sémantique", "evaluer-un-cache-semantique"),
            ("  --Weird__punctuation!!  ", "weird-punctuation"),
            ("日本語", "task"),
        ],
    )
    def test_slugs(self, text: str, expected: str) -> None:
        assert slugify(text) == expected

    def test_long_titles_are_cut_on_a_word_boundary(self) -> None:
        slug = slugify("Add a configurable exponential backoff retry policy to every executor step")
        assert len(slug) <= 48
        assert not slug.endswith("-")
        assert slug == "add-a-configurable-exponential-backoff-retry"


class TestTaskSelection:
    def test_highest_priority_first(self) -> None:
        task = pick_task(parse_roadmap(SAMPLE).open_tasks)
        assert task is not None
        assert task.title == "Add a retry policy to the executor"

    def test_document_order_breaks_priority_ties(self) -> None:
        roadmap = parse_roadmap("- [ ] First\n- [ ] Second\n- [ ] Third (P3)\n")
        task = pick_task(roadmap.open_tasks)
        assert task is not None
        assert task.title == "First"

    def test_low_priority_tag_moves_a_task_back(self) -> None:
        roadmap = parse_roadmap("- [ ] Later (P5)\n- [ ] Normal\n")
        task = pick_task(roadmap.open_tasks)
        assert task is not None
        assert task.title == "Normal"

    def test_done_tasks_are_never_picked(self) -> None:
        assert pick_task(parse_roadmap("- [x] Done (P1)\n").tasks) is None

    def test_tasks_with_an_open_pr_are_skipped(self) -> None:
        roadmap = parse_roadmap(SAMPLE)
        branches = ["factory/2026-12-10-add-a-retry-policy-to-the-executor", "dependabot/pip/x"]
        task = pick_task(available_tasks(roadmap, branches))
        assert task is not None
        assert task.title == "Hybrid BM25 + dense retrieval"

    def test_every_task_covered_by_prs(self) -> None:
        roadmap = parse_roadmap("- [ ] Only task\n")
        assert available_tasks(roadmap, ["factory/2026-12-01-only-task"]) == []


class TestBranchMatches:
    def test_whole_words_only(self) -> None:
        assert branch_matches("factory/2026-12-11-add-tests", "add-tests")
        assert branch_matches("factory/2026-12-11-add-tests-for-parser", "add-tests")
        assert branch_matches("Factory/2026-12-11-Add-Tests", "add-tests")
        assert not branch_matches("factory/2026-12-11-add-testsuite", "add-tests")
        assert not branch_matches("feature/readd-tests", "add-tests")


class TestFetch:
    def test_fetches_through_gh_contents_api(self, fake_gh: FakeGh, gh_client: GhClient) -> None:
        fake_gh.add_roadmap("Vaahidra/demo", "- [ ] Task from GitHub\n")
        roadmap = load_roadmap(project(), gh_client)
        assert roadmap.tasks[0].title == "Task from GitHub"
        assert fake_gh.calls == [["api", "repos/Vaahidra/demo/contents/ROADMAP.md"]]

    def test_missing_roadmap_is_a_roadmap_error(self, gh_client: GhClient) -> None:
        with pytest.raises(RoadmapError, match="not found"):
            load_roadmap(project(), gh_client)

    def test_other_gh_failures_are_reported(self, fake_gh: FakeGh, gh_client: GhClient) -> None:
        fake_gh.failures["repos/Vaahidra/demo/contents/ROADMAP.md"] = GhError("rate limited")
        with pytest.raises(RoadmapError, match="rate limited"):
            load_roadmap(project(), gh_client)

    def test_local_roadmap_for_offline_development(
        self, tmp_path: Path, fake_gh: FakeGh, gh_client: GhClient
    ) -> None:
        path = tmp_path / "ROADMAP.md"
        path.write_text("- [ ] Offline task\n", encoding="utf-8")
        assert "Offline task" in fetch_roadmap_text(project(local_roadmap=path), gh_client)
        assert fake_gh.calls == []

    def test_unsafe_paths_are_rejected(self, gh_client: GhClient) -> None:
        with pytest.raises(ValueError, match="unsafe"):
            gh_client.file_text("Vaahidra/demo", "../secrets")
        with pytest.raises(ValueError, match="invalid repository"):
            gh_client.file_text("--repo=evil", "ROADMAP.md")
