"""Test doubles for the agent loop and runner. No network, no model."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable, Sequence

from tool_agent_eval.prefetch import PrefetchResult
from tool_agent_eval.tools import PrefetchRecord, sha256_ref

URL = "https://example.org/facts"
URL2 = "https://example.org/other"
PAGE = b"<html><body><table><tr><td>Planet</td><td>Radius 6378.137 km</td></tr></table></body></html>"

ITEM: dict[str, Any] = {
    "id": "dev-sample-item",
    "question": "What radius does the page give, and what is twice it? Use calculate for the double.",
    "source_urls": [URL],
    "allowed_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "answer_fields": [
        {"name": "radius_km", "type": "number", "description": "Radius in km as printed."},
        {"name": "diameter_km", "type": "number", "computed": True, "description": "Twice the radius, km."},
    ],
    "gold": {
        "extracted": {"radius_km": "6378.137"},
        "answer": {"radius_km": "6378.137", "diameter_km": "12756.274"},
    },
    "scoring": {"method": "exact_match", "pass_threshold": 1},
    "require_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "min_citations": 1,
    "notes": "fixture",
}

GOOD_SCRIPT: list[dict[str, Any]] = [
    {"type": "tool", "name": "fetch_url", "arguments": {"url": URL}},
    {
        "type": "tool",
        "name": "extract_fields",
        "arguments": {
            "source_id": "s1",
            "fields": [
                {"name": "radius_km", "type": "number", "value": "6378.137", "evidence": "Radius 6378.137 km"}
            ],
        },
    },
    {"type": "tool", "name": "calculate", "arguments": {"expression": "6378.137 * 2"}},
    {"type": "tool", "name": "cite", "arguments": {"url": URL, "evidence": "Radius 6378.137 km", "field": "radius_km"}},
    {"type": "final", "fields": {"radius_km": "6378.137", "diameter_km": "12756.274"}},
]


def item(**overrides: Any) -> dict[str, Any]:
    it = copy.deepcopy(ITEM)
    it.update(overrides)
    return it


class ScriptedAdapter:
    """Returns the scripted replies in order; records every message list it saw.

    A reply may be a dict (sent as JSON), a raw string, or a callable taking
    the messages and returning either.
    """

    temperature = 0

    def __init__(self, replies: Sequence[Any], model: str = "scripted-test-model"):
        self.model = model
        self.replies = list(replies)
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: Sequence[dict[str, str]]) -> str:
        self.calls.append([dict(m) for m in messages])
        if len(self.calls) > len(self.replies):
            raise AssertionError("adapter called more often than scripted")
        reply = self.replies[len(self.calls) - 1]
        if callable(reply):
            reply = reply(messages)
        return reply if isinstance(reply, str) else json.dumps(reply)


def ok_prefetch(item_id: str, url: str, body: bytes = PAGE, content_type: str | None = "text/html; charset=utf-8") -> PrefetchResult:
    rec = PrefetchRecord(
        item_id=item_id,
        requested_url=url,
        ok=True,
        error=None,
        final_url=url,
        content_type=content_type,
        content_hash=sha256_ref(body),
        byte_length=len(body),
        truncated=False,
    )
    return PrefetchResult(rec, body)


def failed_prefetch(item_id: str, url: str, error: str = "timeout") -> PrefetchResult:
    rec = PrefetchRecord(item_id, url, False, error, None, None, None, None, None)
    return PrefetchResult(rec, None)


class FakePrefetch:
    """Injected prefetch function; records the order of calls."""

    def __init__(self, fn: Callable[[str, str], PrefetchResult] = ok_prefetch):
        self.fn = fn
        self.calls: list[tuple[str, str]] = []

    def __call__(self, item_id: str, url: str) -> PrefetchResult:
        self.calls.append((item_id, url))
        return self.fn(item_id, url)


class FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def write_suite(root: Path, items: list[dict[str, Any]], name: str = "smoke.yaml", **suite: Any) -> Path:
    """Write a dev suite as JSON (valid YAML 1.2) under ``root/eval/dev``."""
    d = root / "eval" / "dev"
    d.mkdir(parents=True, exist_ok=True)
    data = {"id": "dev-test", "version": "0.1.0", "frozen": False, "items": items}
    data.update(suite)
    path = d / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_frozen_suite(
    root: Path, items: list[dict[str, Any]], version: str = "1.0.0", **suite: Any
) -> Path:
    """Write a frozen suite as JSON under ``root/eval/frozen/v<version>.yaml``.

    A temporary fixture only; the loader still requires 12–20 items,
    ``frozen: true`` and ``pass_threshold`` 1.
    """
    d = root / "eval" / "frozen"
    d.mkdir(parents=True, exist_ok=True)
    data = {"id": "frozen-v1", "version": version, "frozen": True, "items": items}
    data.update(suite)
    path = d / f"v{version}.yaml"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def frozen_items(n: int = 12, **overrides: Any) -> list[dict[str, Any]]:
    return [item(id=f"item-{i:02d}", **overrides) for i in range(n)]
