"""Start the daily Claude Code cloud session at the drawn slot.

Two models fit the interface below:

* **Poll (wired)**: ``.github/workflows/plan.yml`` ticks every 20 minutes during the day and runs
  ``python -m orchestrator trigger``. When the slot is due, :class:`CloudTaskTrigger` fires the
  Claude Code cloud scheduled task through its API endpoint. The endpoint URL and token come
  from repository secrets; without them the tick is a dry run.
* **Push (placeholder)**: :func:`schedule_next` would register a one-shot run at the slot time
  with the backend itself, so no polling is needed.

The HTTP contract of the scheduled-task endpoint is provisional until it is confirmed: only
:meth:`CloudTaskTrigger.payload` and the headers in :meth:`CloudTaskTrigger.fire` should need
to change.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol
from urllib.parse import urlparse

from orchestrator.randomizer import Slot

URL_ENV = "FACTORY_TRIGGER_URL"
TOKEN_ENV = "FACTORY_TRIGGER_TOKEN"  # noqa: S105 - environment variable name, not a secret


class TriggerError(RuntimeError):
    """The backend refused or could not be reached. Never contains the token."""


@dataclass(frozen=True)
class TriggerRequest:
    day: date
    slot_time: str
    reason: str
    attempt: int
    factory_repo: str


@dataclass(frozen=True)
class TriggerReceipt:
    backend: str
    fired: bool
    status_code: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "fired": self.fired,
            "status_code": self.status_code,
            "detail": self.detail,
        }


class TriggerBackend(Protocol):
    @property
    def name(self) -> str: ...

    def fire(self, request: TriggerRequest) -> TriggerReceipt: ...


@dataclass(frozen=True)
class DryRunTrigger:
    """Reports what would happen; used when no endpoint is configured."""

    reason: str = "dry run"
    name: str = "dry_run"

    def fire(self, request: TriggerRequest) -> TriggerReceipt:
        return TriggerReceipt(
            self.name,
            fired=False,
            detail=f"{self.reason}: would start the session for {request.day} "
            f"{request.slot_time} ({request.reason})",
        )


@dataclass(frozen=True)
class CloudTaskTrigger:
    """Fire a Claude Code cloud scheduled task through its HTTPS API endpoint."""

    url: str
    token: str = field(repr=False)
    timeout: float = 30.0
    opener: Callable[..., Any] | None = field(default=None, repr=False, compare=False)
    name: str = "cloud_task"

    def __post_init__(self) -> None:
        parsed = urlparse(self.url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise TriggerError(f"{URL_ENV} must be an https:// URL")
        if not self.token:
            raise TriggerError(f"{TOKEN_ENV} is empty")

    def payload(self, request: TriggerRequest) -> dict[str, Any]:
        """Provisional request body: identifies the run, carries no secret."""
        return {
            "source": "ai-portfolio-factory",
            "repository": request.factory_repo,
            "date": request.day.isoformat(),
            "slot": request.slot_time,
            "reason": request.reason,
            "attempt": request.attempt,
            "prompt_file": "prompts/daily_run.md",
        }

    def fire(self, request: TriggerRequest) -> TriggerReceipt:
        http_request = urllib.request.Request(  # noqa: S310 - https enforced in __post_init__
            self.url,
            data=json.dumps(self.payload(request)).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "ai-portfolio-factory",
            },
        )
        opener = self.opener or urllib.request.urlopen
        try:
            with opener(http_request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            raise TriggerError(f"trigger endpoint answered HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TriggerError(f"trigger endpoint unreachable: {reason}") from None
        if not 200 <= status < 300:
            raise TriggerError(f"trigger endpoint answered HTTP {status}")
        return TriggerReceipt(self.name, fired=True, status_code=status, detail="session requested")


def backend_from_env(env: Mapping[str, str] | None = None) -> TriggerBackend:
    """:class:`CloudTaskTrigger` when both secrets are present, else :class:`DryRunTrigger`."""
    source = os.environ if env is None else env
    url = source.get(URL_ENV, "").strip()
    token = source.get(TOKEN_ENV, "").strip()
    if not url or not token:
        return DryRunTrigger(reason=f"{URL_ENV} / {TOKEN_ENV} not configured")
    return CloudTaskTrigger(url=url, token=token)


def schedule_next(slot: Slot) -> None:
    """Register the next daily run at ``slot`` with the trigger backend (push model).

    backend TBD: cloud scheduled task or GitHub Actions.

    The poll model is already wired (``plan.yml`` + ``trigger`` command), so this hook is only
    needed if the backend can schedule one-shot runs itself. The natural call site is the end
    of ``ExecutionManager.record``, right after tomorrow's slot is drawn.
    """
    raise NotImplementedError("backend TBD: cloud scheduled task or GitHub Actions")
