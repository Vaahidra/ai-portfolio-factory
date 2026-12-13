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
