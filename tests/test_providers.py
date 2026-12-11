"""Providers must never reach a paid API in tests: every network edge is faked."""

from __future__ import annotations

import importlib
import io
import json
import urllib.error
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agents.providers import (
    AnthropicAPIProvider,
    ClaudeCodeSessionProvider,
    OllamaProvider,
    ProviderRefusedError,
    ProviderUnavailableError,
    build_provider,
)
from orchestrator.budget import BudgetGuard, Ledger
from tests.conftest import make_settings

TODAY = date(2026, 12, 11)


@pytest.fixture
def forbid_sdk_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if anything tries to import the real anthropic SDK."""
    original = importlib.import_module

    def guarded(name: str, package: str | None = None) -> Any:
        if name.split(".")[0] == "anthropic":
            raise AssertionError("the anthropic SDK must not be imported here")
        return original(name, package)

    monkeypatch.setattr(importlib, "import_module", guarded)


def api_provider(tmp_path: Path, **budget: float) -> AnthropicAPIProvider:
    settings = make_settings(mode="anthropic_api", budget=budget)
    guard = BudgetGuard(settings, Ledger(tmp_path / "usage.jsonl"))
    return AnthropicAPIProvider(model="claude-sonnet-5-5", guard=guard, day=TODAY)


FUNDED = {
    "api_daily_eur": 1.0,
    "api_monthly_eur": 10.0,
    "eur_per_mtok_in": 3.0,
    "eur_per_mtok_out": 15.0,
}


class TestSessionProvider:
    def test_delegates_without_any_call(self) -> None:
        completion = ClaudeCodeSessionProvider().complete("do the task")
        assert completion.delegated
        assert completion.text == "do the task"
        assert completion.est_cost_eur == 0.0


class TestAnthropicProvider:
    @pytest.mark.usefixtures("forbid_sdk_import")
    def test_refused_at_zero_budget_even_with_a_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
        with pytest.raises(ProviderRefusedError, match="API mode refused"):
            api_provider(tmp_path).complete("hello")

    @pytest.mark.usefixtures("forbid_sdk_import")
    def test_refused_without_api_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ProviderRefusedError, match="ANTHROPIC_API_KEY"):
            api_provider(tmp_path, **FUNDED).complete("hello")

    @pytest.mark.usefixtures("forbid_sdk_import")
    def test_refused_when_the_estimate_exceeds_the_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
        provider = api_provider(tmp_path, **{**FUNDED, "api_daily_eur": 0.0001})
        with pytest.raises(ProviderRefusedError, match="daily budget"):
            provider.complete("hello", max_tokens=4000)

    def test_uses_an_injected_client_and_reports_usage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
        calls: list[dict[str, Any]] = []

        class FakeMessages:
            def create(self, **kwargs: Any) -> Any:
                calls.append(kwargs)
                return SimpleNamespace(
                    content=[SimpleNamespace(type="text", text="summary")],
                    usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
                )

        settings = make_settings(mode="anthropic_api", budget=FUNDED)
        guard = BudgetGuard(settings, Ledger(tmp_path / "usage.jsonl"))
        provider = AnthropicAPIProvider(
            model="claude-sonnet-5-5",
            guard=guard,
            day=TODAY,
            client_factory=lambda key: SimpleNamespace(messages=FakeMessages()),
        )
        completion = provider.complete("hello", max_tokens=300)
        assert completion.text == "summary"
        assert (completion.tokens_in, completion.tokens_out) == (1000, 200)
        assert completion.est_cost_eur == pytest.approx((1000 * 3 + 200 * 15) / 1_000_000)
        assert calls[0]["model"] == "claude-sonnet-5-5"
        assert calls[0]["max_tokens"] == 300


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class TestOllamaProvider:
    def test_generate_call(self) -> None:
        seen: dict[str, Any] = {}

        def opener(request: Any, timeout: float) -> FakeResponse:
            seen["url"] = request.full_url
            seen["body"] = json.loads(request.data)
            seen["timeout"] = timeout
            payload = {"response": " relevant: none ", "prompt_eval_count": 12, "eval_count": 3}
            return FakeResponse(json.dumps(payload).encode())

        provider = OllamaProvider(
            base_url="http://localhost:11434/", model="llama3.2", timeout=5, opener=opener
        )
        completion = provider.complete("which releases matter?", max_tokens=50)
        assert completion.text == "relevant: none"
        assert (completion.tokens_in, completion.tokens_out) == (12, 3)
        assert seen["url"] == "http://localhost:11434/api/generate"
        assert seen["body"]["stream"] is False
        assert seen["body"]["options"]["num_predict"] == 50

    def test_unreachable_server(self) -> None:
        def opener(request: Any, timeout: float) -> FakeResponse:
            raise urllib.error.URLError("connection refused")

        provider = OllamaProvider(base_url="http://127.0.0.1:11434", model="m", opener=opener)
        with pytest.raises(ProviderUnavailableError, match="connection refused"):
            provider.complete("hi")

    def test_remote_plain_http_is_refused(self) -> None:
        with pytest.raises(ProviderRefusedError, match="localhost"):
            OllamaProvider(base_url="http://example.com:11434", model="m")
        with pytest.raises(ProviderRefusedError, match="invalid"):
            OllamaProvider(base_url="file:///etc/passwd", model="m")
        OllamaProvider(base_url="https://ollama.example.com", model="m")  # TLS is fine


class TestFactory:
    def test_build_provider(self, tmp_path: Path) -> None:
        settings = make_settings()
        guard = BudgetGuard(settings, Ledger(tmp_path / "u.jsonl"))
        assert isinstance(
            build_provider("session", settings, guard, TODAY), ClaudeCodeSessionProvider
        )
        assert isinstance(build_provider("ollama", settings, guard, TODAY), OllamaProvider)
        api = build_provider("anthropic_api", settings, guard, TODAY)
        assert api.metered
        assert not api.supports_tools
        with pytest.raises(ValueError, match="unknown provider"):
            build_provider("gpt", settings, guard, TODAY)
