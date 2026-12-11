"""Small, dependency-free persistence helpers: atomic JSON files and JSON Lines logs."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class StateError(RuntimeError):
    """Raised when a state file exists but cannot be trusted (corrupt or wrong shape)."""


def utc_iso(moment: datetime) -> str:
    """Serialize an aware datetime as ISO 8601 in UTC, second precision."""
    if moment.tzinfo is None:
        raise ValueError("expected a timezone-aware datetime")
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


def parse_iso(value: str) -> datetime:
    """Parse an ISO 8601 timestamp produced by :func:`utc_iso` (always timezone-aware)."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value!r}")
    return moment


def dumps(data: Any) -> str:
    """Deterministic JSON used for every state file (stable diffs on the state branch)."""
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_text_atomic(path: Path, text: str) -> None:
    """Write ``text`` so that readers never observe a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def read_json(path: Path, default: Any) -> Any:
    """Return the parsed JSON content of ``path``, or ``default`` when it does not exist.

    A corrupt file raises :class:`StateError` instead of silently resetting the state:
    losing the schedule or the history could lead to a duplicate run.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateError(f"{path}: invalid JSON ({exc}); fix or remove the file") from None


def write_json(path: Path, data: Any) -> None:
    write_text_atomic(path, dumps(data))


def read_json_object(path: Path) -> dict[str, Any]:
    data = read_json(path, {})
    if not isinstance(data, dict):
        raise StateError(f"{path}: expected a JSON object")
    return data


def read_json_list(path: Path) -> list[Any]:
    data = read_json(path, [])
    if not isinstance(data, list):
        raise StateError(f"{path}: expected a JSON array")
    return data


def append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    """Append one JSON document per line (the ledger is append-only)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSON Lines file, skipping (and logging) malformed lines."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    records: list[dict[str, Any]] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("%s:%d: skipping malformed line", path, number)
            continue
        if isinstance(item, dict):
            records.append(item)
        else:
            logger.warning("%s:%d: skipping non-object line", path, number)
    return records
