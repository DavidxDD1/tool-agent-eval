"""Evaluation entry point: ``python -m tool_agent_eval.runner --suite <path>``.

M2 scope: this runs the dev set (``eval/dev/*.yaml``) live, item by item, to
exercise the agent loop. For each item the runner first prefetches every
``source_urls`` entry (§7.2), saves the bytes under
``runs/<run_id>/snapshots/<content_hash>`` and the records in
``runs/<run_id>/manifest.json``, then runs the model loop, whose
``fetch_url`` only reads that prefetch record.

Not here yet (M4): ``report.json`` / ``report.md``, comparison, ``--replay`` /
``--baseline`` and ``runs/LATEST``. A dev run is never official, prints a
per-item summary (no success rate) and never touches ``runs/LATEST``.

Exit codes (§7.1): 0 every selected item has a result; 2 suite validation
failed (nothing written); 3 configuration or runner error, e.g. no
``TOOL_AGENT_EVAL_MODEL`` or, for the production adapter, no ``OPENAI_API_KEY``
(both checked before the run directory exists or anything is prefetched).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

from .agent import (
    TEMPERATURE,
    AdapterError,
    ChatAdapter,
    ConfigError,
    agent_task,
    default_adapter,
    model_from_env,
    run_agent,
)
from .grader import grade
from .prefetch import PrefetchResult, prefetch
from .suite import Suite, SuiteError, load_suite
from .tools import LIMITS, ItemTools, LiveSnapshots, write_snapshot

AdapterFactory = Callable[[str, Mapping[str, str]], ChatAdapter]
PrefetchFn = Callable[[str, str], PrefetchResult]


def new_run_id(version: str, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{version}-{secrets.token_hex(4)}"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tool_agent_eval.runner")
    p.add_argument("--suite", required=True, help="eval/dev/<name>.yaml (M2: dev set only)")
    p.add_argument("--item", action="append", default=[], help="run only this item id (debug filter)")
    return p


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_item(
    item: Mapping[str, Any],
    adapter: ChatAdapter,
    run_dir: Path,
    prefetch_fn: PrefetchFn,
    clock: Callable[[], float],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Prefetch, loop and grade one item. Returns (summary, manifest records)."""
    entries = []
    for url in item["source_urls"]:
        record, body = prefetch_fn(item["id"], url)
        if record.ok and body is not None:
            write_snapshot(run_dir / "snapshots", body)
        entries.append((record, body))

    tools = ItemTools(item, LiveSnapshots(entries))
    result = run_agent(agent_task(item), tools, adapter, clock=clock)
    graded = grade(
        item,
        result.final_fields,
        tools.trace,
        timeout=result.timeout,
        invalid_final_submitted=result.invalid_final_submitted,
    )
    summary = {
        "id": item["id"],
        "final_valid": result.final_fields is not None,
        "final_fields": result.final_fields,
        "steps": result.steps,
        **graded.to_dict(),
        "citations": list(tools.citations),
        # No page text: only step, name, ok, error.
        "tool_calls": [
            {"step": c["step"], "name": c["name"], "ok": c["ok"], "error": c["error"]} for c in tools.trace
        ],
        "events": result.events,
        "content_hashes": [
            {"url": r.requested_url, "content_hash": r.content_hash, "truncated": r.truncated}
            for r, _ in entries
        ],
    }
    return summary, [r.to_manifest() for r, _ in entries]


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    adapter_factory: AdapterFactory | None = None,
    prefetch_fn: PrefetchFn | None = None,
    runs_dir: str | Path = "runs",
    clock: Callable[[], float] = time.monotonic,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    args = _parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    out = out or sys.stdout
    err = err or sys.stderr

    try:
        suite: Suite = load_suite(args.suite)
    except SuiteError as e:
        print(f"suite validation failed: {e}", file=err)
        return 2

    if suite.kind != "dev":
        print(
            "runner error: frozen-suite runs need report.json/report.md and runs/LATEST (M4), "
            "which are not implemented yet; M2 runs eval/dev/*.yaml only",
            file=err,
        )
        return 3

    items = suite.items
    if args.item:
        known = {it["id"] for it in items}
        unknown = [i for i in args.item if i not in known]
        if unknown:
            print(f"runner error: unknown item id(s) {unknown}", file=err)
            return 3
        items = [it for it in items if it["id"] in set(args.item)]

    try:
        model = model_from_env(environ)
        adapter = (adapter_factory or default_adapter)(model, environ)
    except ConfigError as e:
        print(f"configuration error: {e}", file=err)
        return 3

    run_id = new_run_id(suite.version)
    run_dir = Path(runs_dir) / run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        print(f"runner error: cannot create run directory {run_dir}: {e}", file=err)
        return 3

    manifest: dict[str, Any] = {"run_id": run_id, "snapshot_source_run_id": run_id, "records": []}
    summary: dict[str, Any] = {
        "run_id": run_id,
        "official": False,
        "mode": "live",
        "suite_id": suite.id,
        "suite_version": suite.version,
        "suite_sha256": suite.sha256,
        "model": adapter.model,
        "temperature": TEMPERATURE,
        "limits": dict(LIMITS),
        "complete": False,
        "items": [],
    }
    fetch = prefetch_fn or prefetch
    try:
        for item in items:  # one at a time, never in parallel (§5.2)
            item_summary, records = run_item(item, adapter, run_dir, fetch, clock)
            manifest["records"].extend(records)
            _write_json(run_dir / "manifest.json", manifest)
            summary["items"].append(item_summary)
    except AdapterError as e:
        _write_json(run_dir / "manifest.json", manifest)
        _write_json(run_dir / "dev-summary.json", summary)
        print(f"runner error: {e}", file=err)
        return 3

    summary["complete"] = True
    _write_json(run_dir / "manifest.json", manifest)
    _write_json(run_dir / "dev-summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
