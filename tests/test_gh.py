from __future__ import annotations

import json

import pytest

from orchestrator.gh import GhClient, GhError
from tests.conftest import RecordingRunner


class TestOpenPrBranches:
    def test_uses_rest_pulls_endpoint_and_reads_head_ref(self) -> None:
        payload = [{"head": {"ref": "factory/a"}}, {"head": {"ref": "feat/b"}}, {"head": None}]
        runner = RecordingRunner()
        client = GhClient(lambda args: (runner(args), json.dumps(payload))[1])
        assert client.open_pr_branches("Vaahidra/demo") == ["factory/a", "feat/b"]
        assert runner.calls == [["api", "repos/Vaahidra/demo/pulls?state=open&per_page=100"]]

    def test_rejects_non_array_payload(self) -> None:
        client = GhClient(lambda args: "{}")
        with pytest.raises(GhError, match="expected a JSON array"):
            client.open_pr_branches("Vaahidra/demo")

    def test_never_calls_graphql_commands(self) -> None:
        calls: list[list[str]] = []

        def runner(args: object) -> str:
            calls.append(list(args))  # type: ignore[call-overload]
            return "[]"

        GhClient(runner).open_pr_branches("Vaahidra/demo")
        assert calls[0][0] == "api"


class TestWorkflowRuns:
    def test_one_request_per_status(self) -> None:
        calls: list[list[str]] = []

        def runner(args: object) -> str:
            calls.append(list(args))  # type: ignore[call-overload]
            return json.dumps({"workflow_runs": [{"id": len(calls)}]})

        runs = GhClient(runner).workflow_runs("Vaahidra/demo", "fire.yml", ("waiting", "queued"))
        assert [run["id"] for run in runs] == [1, 2]
        assert calls == [
            [
                "api",
                "repos/Vaahidra/demo/actions/workflows/fire.yml/runs?status=waiting&per_page=30",
            ],
            [
                "api",
                "repos/Vaahidra/demo/actions/workflows/fire.yml/runs?status=queued&per_page=30",
            ],
        ]

    def test_rejects_unexpected_payloads_and_inputs(self) -> None:
        with pytest.raises(GhError, match="bad payload"):
            GhClient(lambda args: "[]").workflow_runs("Vaahidra/demo", "fire.yml", ("waiting",))
        runner = RecordingRunner()
        for workflow, status in (("../fire.yml", "waiting"), ("fire.yml", "x&y=1")):
            with pytest.raises(ValueError, match="invalid"):
                GhClient(runner).workflow_runs("Vaahidra/demo", workflow, (status,))
        assert runner.calls == []


class TestPullRequestEdit:
    def test_patch_sends_the_body_as_a_literal_field(self) -> None:
        runner = RecordingRunner()
        GhClient(runner).update_pull_request_body("Vaahidra/demo", 12, "line 1\n@file\n$(rm -rf /)")
        assert runner.calls == [
            [
                "api",
                "--method",
                "PATCH",
                "repos/Vaahidra/demo/pulls/12",
                "-f",
                "body=line 1\n@file\n$(rm -rf /)",
            ]
        ]

    @pytest.mark.parametrize("number", [0, -1, True])
    def test_rejects_bad_numbers(self, number: int) -> None:
        runner = RecordingRunner()
        with pytest.raises(ValueError, match="invalid pull request number"):
            GhClient(runner).update_pull_request_body("Vaahidra/demo", number, "x")
        assert runner.calls == []

    def test_open_pull_requests_requires_an_array(self) -> None:
        with pytest.raises(GhError, match="expected a JSON array"):
            GhClient(lambda args: "{}").open_pull_requests("Vaahidra/demo")
