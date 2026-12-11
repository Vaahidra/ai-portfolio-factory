from __future__ import annotations

import inspect
import io
import json
import urllib.error
from datetime import date, time
from typing import Any

import pytest

from orchestrator import trigger
from orchestrator.randomizer import Slot
from orchestrator.trigger import (
    CloudTaskTrigger,
    DryRunTrigger,
    TriggerError,
    TriggerRequest,
    backend_from_env,
    schedule_next,
)

REQUEST = TriggerRequest(
    day=date(2026, 12, 11),
    slot_time="14:37",
    reason="due",
    attempt=1,
    factory_repo="Vaahidra/ai-portfolio-factory",
)
URL = "https://api.example.invalid/v1/scheduled-tasks/abc/run"
TOKEN = "token-for-tests-only"


class FakeResponse(io.BytesIO):
    def __init__(self, status: int = 202) -> None:
        super().__init__(b"{}")
        self.status = status

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def test_placeholder_interface_is_kept() -> None:
    doc = inspect.getdoc(schedule_next) or ""
    assert "backend TBD: cloud scheduled task or GitHub Actions" in doc
    with pytest.raises(NotImplementedError, match="backend TBD"):
        schedule_next(Slot(day=date(2026, 12, 12), start=time(10, 0)))
    assert "schedule_next" in (trigger.__doc__ or "")


class TestBackendSelection:
    def test_dry_run_without_secrets(self) -> None:
        backend = backend_from_env({})
        assert isinstance(backend, DryRunTrigger)
        receipt = backend.fire(REQUEST)
        assert not receipt.fired
        assert "not configured" in receipt.detail

    def test_cloud_trigger_with_secrets(self) -> None:
        backend = backend_from_env({"FACTORY_TRIGGER_URL": URL, "FACTORY_TRIGGER_TOKEN": TOKEN})
        assert isinstance(backend, CloudTaskTrigger)

    def test_plain_http_is_refused(self) -> None:
        with pytest.raises(TriggerError, match="https"):
            CloudTaskTrigger(url="http://api.example.invalid/run", token=TOKEN)

    def test_token_is_never_in_the_repr(self) -> None:
        assert TOKEN not in repr(CloudTaskTrigger(url=URL, token=TOKEN))


class TestCloudTaskTrigger:
    def test_posts_json_with_bearer_token(self) -> None:
        seen: dict[str, Any] = {}

        def opener(request: Any, timeout: float) -> FakeResponse:
            seen["method"] = request.get_method()
            seen["auth"] = request.get_header("Authorization")
            seen["body"] = json.loads(request.data)
            return FakeResponse(202)

        receipt = CloudTaskTrigger(url=URL, token=TOKEN, opener=opener).fire(REQUEST)
        assert receipt.fired
        assert receipt.status_code == 202
        assert seen["method"] == "POST"
        assert seen["auth"] == f"Bearer {TOKEN}"
        assert seen["body"]["date"] == "2026-12-11"
        assert seen["body"]["slot"] == "14:37"
        assert TOKEN not in json.dumps(seen["body"])

    def test_http_errors_do_not_leak_the_token(self) -> None:
        def opener(request: Any, timeout: float) -> FakeResponse:
            raise urllib.error.HTTPError(URL, 401, "unauthorized", {}, None)  # type: ignore[arg-type]

        with pytest.raises(TriggerError) as error:
            CloudTaskTrigger(url=URL, token=TOKEN, opener=opener).fire(REQUEST)
        assert "401" in str(error.value)
        assert TOKEN not in str(error.value)

    def test_network_errors(self) -> None:
        def opener(request: Any, timeout: float) -> FakeResponse:
            raise urllib.error.URLError("name resolution failed")

        with pytest.raises(TriggerError, match="unreachable"):
            CloudTaskTrigger(url=URL, token=TOKEN, opener=opener).fire(REQUEST)

    def test_non_2xx_status(self) -> None:
        def opener(request: Any, timeout: float) -> FakeResponse:
            return FakeResponse(302)

        with pytest.raises(TriggerError, match="302"):
            CloudTaskTrigger(url=URL, token=TOKEN, opener=opener).fire(REQUEST)
