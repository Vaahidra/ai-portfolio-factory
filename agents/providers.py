"""Execution providers: who actually runs a rendered role prompt.

* :class:`ClaudeCodeSessionProvider` (default): nothing is called. The prompt is handed to the
  Claude Code session that reads the brief, which runs on the Claude Max subscription quota.
* :class:`AnthropicAPIProvider` (prepared, metered): refuses to run unless the API budgets are
  above 0 EUR, prices are configured and ``ANTHROPIC_API_KEY`` is set. The SDK is imported
  lazily, only after every guard passed, so it is not even a required dependency.
* :class:`OllamaProvider` (optional, free): a local model for cheap research summaries.

Tests inject fakes for the HTTP opener and the SDK client: no test can reach a paid API.
"""

from __future__ import annotations

import importlib
import ipaddress
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol
from urllib.parse import urlparse

from orchestrator.budget import BudgetGuard
from orchestrator.config import Settings


@dataclass(frozen=True)
class Completion:
    provider: str
    text: str
    delegated: bool = False
    tokens_in: int | None = None
    tokens_out: int | None = None
    est_cost_eur: float = 0.0


class ProviderError(RuntimeError):
    """Base class for provider failures."""


class ProviderRefusedError(ProviderError):
    """A guard (budget, missing key, configuration) refused the call. Nothing was sent."""


class ProviderUnavailableError(ProviderError):
    """The provider could not be reached or is not installed."""


class Provider(Protocol):
    name: str
    metered: bool
    supports_tools: bool

    def complete(self, prompt: str, *, max_tokens: int = 1024) -> Completion: ...


class ClaudeCodeSessionProvider:
    """The brief is executed by the running Claude Code session itself: no API call at all."""

    name = "claude_code_session"
    metered = False
    supports_tools = True

    def complete(self, prompt: str, *, max_tokens: int = 1024) -> Completion:
        return Completion(provider=self.name, text=prompt, delegated=True)


class AnthropicAPIProvider:
    """Metered Messages API provider, refused by default (budgets are 0 EUR)."""

    name = "anthropic_api"
    metered = True
    supports_tools = False

    def __init__(
        self,
        *,
        model: str,
        guard: BudgetGuard,
        day: date,
        api_key_env: str = "ANTHROPIC_API_KEY",
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.model = model
        self.guard = guard
        self.day = day
        self.api_key_env = api_key_env
        self._client_factory = client_factory or self._sdk_client

    def estimate(self, prompt: str, max_tokens: int) -> float:
        """Upper bound of the call cost (about 4 characters per input token)."""
        return self.guard.estimate_api_cost(len(prompt) // 4 + 1, max_tokens)

    def preflight(self, prompt: str, max_tokens: int) -> str:
        """Run every guard; return the API key or raise :class:`ProviderRefusedError`."""
        decision = self.guard.check_api_budget(self.day, self.estimate(prompt, max_tokens))
        if not decision.allowed:
            raise ProviderRefusedError(decision.message)
        api_key = os.environ.get(self.api_key_env, "").strip()
        if not api_key:
            raise ProviderRefusedError(f"API mode refused: {self.api_key_env} is not set")
        return api_key

    @staticmethod
    def _sdk_client(api_key: str) -> Any:
        try:
            sdk = importlib.import_module("anthropic")
        except ImportError:
            raise ProviderUnavailableError(
                "the anthropic SDK is not installed: uv sync --extra api"
            ) from None
        return sdk.Anthropic(api_key=api_key)

    def complete(self, prompt: str, *, max_tokens: int = 1024) -> Completion:
        api_key = self.preflight(prompt, max_tokens)
        client = self._client_factory(api_key)
        response = client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(
            str(getattr(block, "text", ""))
            for block in getattr(response, "content", [])
            if getattr(block, "type", "text") == "text"
        )
        usage = getattr(response, "usage", None)
        tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
        return Completion(
            provider=self.name,
            text=text,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            est_cost_eur=self.guard.estimate_api_cost(tokens_in, tokens_out),
        )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class OllamaProvider:
    """Local model served by Ollama (``POST /api/generate``). Free, text-only, optional."""

    name = "ollama"
    metered = False
    supports_tools = False

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout: float = 120.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        parsed = urlparse(base_url)
        host = parsed.hostname or ""
        if parsed.scheme not in {"http", "https"} or not host:
            raise ProviderRefusedError(f"invalid Ollama URL: {base_url!r}")
        if parsed.scheme == "http" and not _is_loopback(host):
            raise ProviderRefusedError("plain HTTP is only allowed for a local Ollama (localhost)")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen

    def complete(self, prompt: str, *, max_tokens: int = 1024) -> Completion:
        body = json.dumps(
            {
                "model": self.model,
                "prompt": prompt,
                "stream": False,
                "options": {"num_predict": max_tokens},
            }
        ).encode("utf-8")
        request = urllib.request.Request(  # noqa: S310 - scheme validated in __init__
            f"{self.base_url}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._open(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise ProviderUnavailableError(
                f"Ollama unavailable at {self.base_url}: {exc}"
            ) from None
        if not isinstance(data, dict) or not isinstance(data.get("response"), str):
            raise ProviderUnavailableError("unexpected Ollama response")
        return Completion(
            provider=self.name,
            text=data["response"].strip(),
            tokens_in=data.get("prompt_eval_count"),
            tokens_out=data.get("eval_count"),
        )


def build_provider(name: str, settings: Settings, guard: BudgetGuard, day: date) -> Provider:
    """Provider for a mode or research-provider name from ``settings.yaml``."""
    if name in {"claude_code_session", "session"}:
        return ClaudeCodeSessionProvider()
    if name == "anthropic_api":
        return AnthropicAPIProvider(model=settings.model, guard=guard, day=day)
    if name == "ollama":
        return OllamaProvider(
            base_url=settings.ollama.base_url,
            model=settings.ollama.model,
            timeout=settings.ollama.timeout_seconds,
        )
    raise ValueError(f"unknown provider: {name!r}")
