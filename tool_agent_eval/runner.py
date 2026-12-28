"""Evaluation entry point: ``python -m tool_agent_eval.runner --suite <path>``.

This is the only evaluation entry (REQUIREMENTS §7.1). Comparison and replay
are options of the same command:

- ``--baseline runs/<run_id>/report.json``: compare against that report.
- ``--replay <run_id>``: model calls still run. ``fetch_url`` reads only the prefetch
  records of that run and the snapshot bytes of its ``snapshot_source_run_id``
  (§7.2). Without ``--baseline`` the replayed run is the baseline.
- ``--item <id>`` (repeatable): debug filter; the run is then not official.

Live runs prefetch every ``source_urls`` entry of an item before that item's
model loop, store bytes under ``runs/<run_id>/snapshots/<content_hash>`` and
records in ``runs/<run_id>/manifest.json``. Every run that starts writes
``runs/<run_id>/report.json`` and ``report.md``.

A run is official only when the suite path is ``eval/frozen/v<version>.yaml``,
the suite has ``frozen: true``, no ``--item`` was given and every item ran.
Only an official, complete run updates ``runs/LATEST``, after both reports are
written. An official run without ``--baseline`` / ``--replay`` compares itself
with the report ``runs/LATEST`` points to, if that report is readable,
complete and of the same suite bytes (same ``suite_version`` and
``suite_sha256``); otherwise the comparison is ``no_previous_run``. Other non-official
runs without ``--baseline`` / ``--replay`` (dev set, ``--item``) are not
compared with ``runs/LATEST``.

Exit codes (§7.1): 0 every selected item has a result and the reports are
written; 2 suite validation failed (nothing written, no run directory); 3
configuration or runner error, e.g. no ``TOOL_AGENT_EVAL_MODEL``, no
``OPENAI_API_KEY`` for the production adapter, unknown ``--item``, unreadable
``--baseline`` / ``--replay`` run (all checked before the run directory exists
or anything is prefetched), or an adapter failure mid-run, i.e. an
overload-wait cap (``adapter_retry_wait_step_s`` / ``adapter_retry_wait_run_s``)
exceeded or an error that is not retried (the reports are then written with
``complete: false``, ``official: false``; the failing item has no entry and
its per-attempt records go to stderr). Exit 3 never updates ``runs/LATEST``.
Only the counted ``item_timeout_s`` running out makes an item a timeout
(``no_answer``); overload wait is not counted (§5.2).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import tempfile
import time
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

from ._json import decode_json
from .agent import (
    TEMPERATURE,
    AdapterError,
    ChatAdapter,
    ConfigError,
    agent_task,
    default_adapter,
    final_is_valid,
    model_from_env,
    run_agent,
)
from .grader import FAILURE_TYPES, grade
from .prefetch import NETWORK_ERRORS, PrefetchResult, prefetch
from .report import ITEM_KEYS, build_report, render_markdown, totals
from .suite import Suite, SuiteError, load_suite
from .tools import (
    LIMITS,
    SNAPSHOT_ERRORS,
    ItemTools,
    LiveSnapshots,
    PrefetchRecord,
    ReplaySnapshots,
    read_snapshot,
    sha256_ref,
    write_snapshot,
)

AdapterFactory = Callable[[str, Mapping[str, str]], ChatAdapter]
PrefetchFn = Callable[[str, str], PrefetchResult]

LATEST = "LATEST"


class RunnerError(Exception):
    """Configuration or runner error (exit code 3)."""


def new_run_id(version: str, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{version}-{secrets.token_hex(4)}"


def _utc(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tool_agent_eval.runner")
    p.add_argument("--suite", required=True, help="eval/frozen/v<version>.yaml (official) or eval/dev/<name>.yaml")
    p.add_argument("--item", action="append", default=[], help="run only this item id (debug filter; not official)")
    p.add_argument("--baseline", help="compare against this runs/<run_id>/report.json")
    p.add_argument(
        "--replay", metavar="RUN_ID",
        help="reuse saved pages without refetching them. New model calls may incur charges.",
    )
    return p


def _json_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(_json_text(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _publish_reports(run_dir: Path, report: dict[str, Any]) -> None:
    """Publish both reports before LATEST, with per-run staging and rollback."""
    with tempfile.TemporaryDirectory(dir=run_dir, ignore_cleanup_errors=True) as tmp:
        staging = Path(tmp)

        def stage(name: str, data: dict[str, Any]) -> None:
            (staging / f"{name}.json").write_text(_json_text(data), encoding="utf-8")
            (staging / f"{name}.md").write_text(render_markdown(data), encoding="utf-8")

        # Reserve a diagnostic copy before exposing any official files. Even
        # a later disk-full error then needs only renames, not new writes.
        if report["complete"]:
            stage("partial", dict(report, official=False, complete=False))
        try:
            stage("report", report)
            if report["official"]:
                (staging / LATEST).write_text(report["run_id"] + "\n", encoding="utf-8")
            for name in ("report.json", "report.md"):
                os.replace(staging / name, run_dir / name)
            if report["official"]:
                os.replace(staging / LATEST, run_dir.parent / LATEST)
        except OSError as error:
            unconfirmed = []
            if report["complete"]:
                for suffix in ("json", "md"):
                    dest = run_dir / f"report.{suffix}"
                    try:
                        os.replace(staging / f"partial.{suffix}", dest)
                    except OSError:
                        unconfirmed.append(dest.name)
            if unconfirmed:
                raise OSError(f"{error}; do not use unconfirmed {', '.join(unconfirmed)}") from error
            raise


# --------------------------------------------------------------------------
# Reading earlier runs
# --------------------------------------------------------------------------


def _run_dir(runs_dir: Path, run_id: Any, what: str) -> Path:
    if not isinstance(run_id, str) or not run_id.strip() or run_id in (".", "..") or "/" in run_id or "\\" in run_id:
        raise RunnerError(f"{what} is not a run id: {run_id!r}")
    return runs_dir / run_id


def _read_json(path: Path) -> Any:
    return decode_json(path.read_text(encoding="utf-8"))


def _matches_summary(row: dict[str, Any], spec: Mapping[str, Any]) -> bool:
    """Check only what can be recomputed from the same suite and public fields."""
    calls, signals = row["tool_calls"], row["signals"]
    has_final = row["final_fields"] is not None
    if type(signals.get("timeout")) is not bool or (has_final and signals["timeout"]):
        return False
    last_tool_step = LIMITS["max_steps"] - (1 if has_final else 0)
    previous = 0
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"step", "name", "ok", "error"}:
            return False
        if type(call["step"]) is not int or not previous < call["step"] <= last_tool_step:
            return False
        previous = call["step"]
        if call["ok"] is not (call["error"] is None) or not isinstance(call["error"], str | None):
            return False
    if len(row["citations"]) != sum(c["name"] == "cite" and c["ok"] for c in calls):
        return False
    check = grade(spec, row["final_fields"], calls)
    if check.value_score != row["value_score"]:
        return False
    for key in ("disallowed_calls", "fetch_errors", "citation_ok", "required_tools_ok"):
        if type(signals.get(key)) is not type(check.signals[key]) or signals[key] != check.signals[key]:
            return False
    # Only direct answers have all pass conditions visible. For computed
    # answers the saved calls omit calculation outputs, so a correct final
    # value may still legitimately have failed.
    if "calculate" not in spec["require_tools"]:
        return row["pass"] is check.passed
    return not row["pass"] or (
        signals["citation_ok"] and signals["required_tools_ok"] and not signals["disallowed_calls"]
    )


def _usable_evidence(row: dict[str, Any], spec: Mapping[str, Any] | None) -> bool:
    """Check internal consistency before comparing a saved item."""
    if not set(ITEM_KEYS).issubset(row) or not isinstance(row["signals"], dict):
        return False
    score = row["signals"].get("value_score")
    if type(score) not in (int, float) or score != row["value_score"]:
        return False
    if row["pass"] and spec is not None and score < spec["scoring"]["pass_threshold"]:
        return False
    if not all(isinstance(row[k], list) for k in ("citations", "tool_calls", "adapter_retries", "content_hashes")):
        return False
    fields = row["final_fields"]
    if fields is None:
        if row["pass"] or row["value_score"] != 0:
            return False
    elif not isinstance(fields, dict):
        return False
    elif spec is not None and not final_is_valid(fields, [f["name"] for f in spec["answer_fields"]]):
        return False
    if spec is not None and not _matches_summary(row, spec):
        return False
    urls = set()
    for ref in row["content_hashes"]:
        if not isinstance(ref, dict) or not {"url", "content_hash", "truncated"}.issubset(ref):
            return False
        if not isinstance(ref["url"], str) or not ref["url"] or ref["url"] in urls:
            return False
        urls.add(ref["url"])
    return bool(urls) and (spec is None or urls == set(spec["source_urls"]))


def _usable_report(data: Any, suite: Suite | None = None) -> bool:
    """Check comparison inputs before starting any fetch or model call."""
    if not isinstance(data, dict) or data.get("complete") is not True or type(data.get("official")) is not bool:
        return False
    if not all(isinstance(data.get(k), str) and data[k] for k in ("run_id", "suite_version", "suite_sha256")):
        return False
    items, taxonomy = data.get("items"), data.get("failure_taxonomy")
    if not isinstance(items, list) or not items or not isinstance(taxonomy, dict):
        return False
    if any(type(data.get(k)) is not int for k in ("n_total", "n_passed", "n_failed")):
        return False
    if any(type(v) is not int for v in taxonomy.values()):
        return False
    if any(type(data.get(k)) not in (int, float) for k in ("success_rate", "mean_value_score")):
        return False
    specs = {it["id"]: it for it in suite.items} if suite and data["suite_sha256"] == suite.sha256 else None
    ids = set()
    for row in items:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in ids:
            return False
        ids.add(row["id"])
        if type(row.get("value_score")) not in (int, float) or not 0 <= row["value_score"] <= 1:
            return False
        if type(row.get("pass")) is not bool or "failure_type" not in row:
            return False
        if row["failure_type"] not in ((None,) if row["pass"] else FAILURE_TYPES):
            return False
        if specs is not None and row["id"] not in specs:
            return False
        if not _usable_evidence(row, specs[row["id"]] if specs is not None else None):
            return False
    if specs is not None and data["official"] and ids != specs.keys():
        return False
    return all(data.get(key) == value for key, value in totals(items).items())


def load_baseline(path: str | Path, suite: Suite | None = None) -> dict[str, Any]:
    """An explicitly named ``--baseline`` report; unusable is a runner error."""
    try:
        data = _read_json(Path(path))
    except (OSError, ValueError) as e:
        raise RunnerError(f"cannot read baseline report {path}: {e}") from None
    if not _usable_report(data, suite):
        raise RunnerError(f"baseline report {path} is not a complete report.json")
    return data


def latest_baseline(
    runs_dir: Path, suite_version: str, suite_sha256: str, *, suite: Suite | None = None,
) -> dict[str, Any] | None:
    """The complete report ``runs/LATEST`` points to, if it is of the same
    suite bytes (same ``suite_version`` and ``suite_sha256``); else ``None``.

    §7.1: an official run without arguments compares itself automatically only
    with a complete report of the same suite bytes; anything else is
    ``no_previous_run``. Explicit ``--baseline`` / ``--replay`` are unaffected.
    """
    try:
        run_id = (runs_dir / LATEST).read_text(encoding="utf-8").strip()
        data = _read_json(_run_dir(runs_dir, run_id, "runs/LATEST") / "report.json")
    except (OSError, ValueError, RunnerError):
        return None
    if not _usable_report(data, suite) or data.get("official") is not True or data["run_id"] != run_id:
        return None
    if data["suite_version"] != suite_version or data["suite_sha256"] != suite_sha256:
        return None
    return data


@dataclass
class ReplaySource:
    replay_of: str
    snapshot_source_run_id: str
    records: list[dict[str, Any]]  # the replayed run's manifest records, as stored
    snapshots_dir: Path
    report: dict[str, Any] | None  # the replayed run's report, if usable

    def snapshots(self) -> ReplaySnapshots:
        return ReplaySnapshots(self.records, self.snapshots_dir)


def _read_manifest(run_dir: Path) -> dict[str, Any]:
    try:
        manifest = _read_json(run_dir / "manifest.json")
    except (OSError, ValueError) as e:
        raise RunnerError(f"cannot read manifest of run {run_dir.name}: {e}") from None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("records"), list) or not all(
        isinstance(r, dict) for r in manifest["records"]
    ):
        raise RunnerError(f"manifest of run {run_dir.name} has no records list")
    if manifest.get("run_id") != run_dir.name:
        raise RunnerError(f"manifest run_id does not match {run_dir.name}")
    for record in manifest["records"]:
        if not all(isinstance(record.get(k), str) for k in ("item_id", "requested_url")) or any(
            record.get(k) is not None and not isinstance(record[k], str)
            for k in ("error", "final_url", "content_type", "content_hash")
        ):
            raise RunnerError(f"invalid record in manifest of {run_dir.name}")
    return manifest


def _check_snapshot_refs(report: dict[str, Any], records: list[dict[str, Any]]) -> None:
    # Missing records and missing/damaged bodies go through fetch_url (§7.2).
    # Contradictory identities in two stored documents are input errors.
    by_url = {(r["item_id"], r["requested_url"]): r for r in records}
    for item in report["items"]:
        for ref in item["content_hashes"]:
            record = by_url.get((item["id"], ref["url"]))
            if record is not None and any(
                k in record and record[k] != ref.get(k) for k in ("content_hash", "truncated")
            ):
                raise RunnerError(f"report and manifest disagree for {item['id']}")


def load_replay(runs_dir: Path, replay_of: str, suite: Suite | None = None) -> ReplaySource:
    """Locate the manifest of ``runs/<replay_of>`` and the snapshot bytes of
    its ``snapshot_source_run_id`` (copied along replay chains, §7.2)."""
    run_dir = _run_dir(runs_dir, replay_of, "--replay")
    manifest = _read_manifest(run_dir)

    try:
        report = _read_json(run_dir / "report.json")
    except FileNotFoundError:
        report = None  # A manifest can survive an interrupted run.
    except (OSError, ValueError) as e:
        raise RunnerError(f"cannot read report of replayed run {replay_of}: {e}") from None
    else:
        if not isinstance(report, dict) or type(report.get("complete")) is not bool:
            raise RunnerError(f"invalid report.json for {replay_of}")
    source = manifest.get("snapshot_source_run_id")
    if report is not None and (
        report.get("run_id") != replay_of or report.get("snapshot_source_run_id") != source
        or report.get("replay_of") != manifest.get("replay_of")
        or report.get("mode") != ("live" if source == replay_of else "replay")
    ):
        raise RunnerError(f"inconsistent report or manifest identity for {replay_of}")
    if report is not None and not report["complete"]:
        report = None
    if report is not None:
        if not _usable_report(report, suite):
            raise RunnerError(f"inconsistent report.json for {replay_of}")
        _check_snapshot_refs(report, manifest["records"])
    source_dir = _run_dir(runs_dir, source, f"snapshot_source_run_id of {replay_of}")
    if source != replay_of and (source_dir / "manifest.json").is_file():
        # Content-Type, for example, changes the model text without changing the body hash.
        original = _read_manifest(source_dir)
        if original.get("snapshot_source_run_id") != source or any(
            record not in original["records"] for record in manifest["records"]
        ):
            raise RunnerError(f"manifest of {replay_of} conflicts with source manifest {source}")
    return ReplaySource(
        replay_of=replay_of,
        snapshot_source_run_id=source,
        records=list(manifest["records"]),
        snapshots_dir=source_dir / "snapshots",
        report=report,
    )


def replay_snapshot_complete(source: ReplaySource, suite_items: Sequence[Mapping[str, Any]]) -> bool:
    """§7.3 snapshot conditions that do not depend on the model's calls:
    the source run directory exists, every ``source_urls`` entry of every
    suite item has exactly one manifest record, and every successful record's
    bytes are there with the recorded hash. Recorded environment failures
    (``ok: false``) are fine."""
    if not source.snapshots_dir.parent.is_dir():
        return False
    wanted = {(it["id"], u) for it in suite_items for u in it["source_urls"]}
    counts = Counter((r.get("item_id"), r.get("requested_url")) for r in source.records)
    if any(counts[key] != 1 for key in wanted):
        return False
    for r in source.records:
        if (r.get("item_id"), r.get("requested_url")) not in wanted:
            continue
        # Missing metadata (especially content_type) is not a recorded
        # environment failure and can change the text seen on replay.
        if not PrefetchRecord.__dataclass_fields__.keys() <= r.keys():
            return False
        if r["ok"] is False:
            if r["error"] not in NETWORK_ERRORS or any(
                r[key] is not None for key in ("content_hash", "byte_length", "truncated")
            ):
                return False
            continue
        if r["ok"] is not True or r["error"] is not None or not isinstance(r["truncated"], bool):
            return False
        if not r["final_url"] or (r["truncated"] and r["byte_length"] != LIMITS["max_body_bytes"]):
            return False
        if type(r["byte_length"]) is not int or not 0 <= r["byte_length"] <= LIMITS["max_body_bytes"]:
            return False
        try:
            body = read_snapshot(source.snapshots_dir, r["content_hash"])
        except OSError:
            return False
        if len(body) != r["byte_length"] or sha256_ref(body) != r["content_hash"]:
            return False
    return True


# --------------------------------------------------------------------------
# One item
# --------------------------------------------------------------------------


def _reported_tool_name(name: Any) -> str:
    # Keep even unknown function identifiers for diagnosis. A malformed
    # name can be arbitrary model-supplied text or a copy of a tool output.
    # Only the public summary is filtered, after grading the original trace.
    return name if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) else "[REDACTED]"


def _grade_item(
    item: Mapping[str, Any],
    tools: ItemTools,
    adapter: ChatAdapter,
    clock: Callable[[], float],
    records: Sequence[PrefetchRecord | None],
) -> dict[str, Any]:
    result = run_agent(agent_task(item), tools, adapter, clock=clock)
    graded = grade(
        item,
        result.final_fields,
        tools.trace,
        timeout=result.timeout,
        invalid_final_submitted=result.invalid_final_submitted,
    )
    return {
        "id": item["id"],
        **graded.to_dict(),
        "final_fields": result.final_fields,
        "steps": result.steps,
        "citations": list(tools.citations),
        # No page text: only step, name, ok, error.
        "tool_calls": [
            {"step": c["step"], "name": _reported_tool_name(c["name"]), "ok": c["ok"], "error": c["error"]}
            for c in tools.trace
        ],
        # Every attempt of the steps that needed a retry (§5.2); no key, no page text.
        "adapter_retries": [
            {k: e.get(k) for k in ATTEMPT_KEYS} for e in result.events if e["kind"] == "adapter_retry"
        ],
        "content_hashes": [
            {
                "url": url,
                "content_hash": r.content_hash if r else None,
                "truncated": r.truncated if r else None,
            }
            for url, r in zip(item["source_urls"], records)
        ],
    }


# Per-attempt record keys, in report and error-output order (§5.2).
ATTEMPT_KEYS = (
    "step",
    "attempt",
    "status",
    "error",
    "outcome",
    "backoff_s",
    "timestamp",
    "duration_s",
    "item_wait_s",
    "step_wait_s",
    "run_wait_s",
)


def attempt_lines(item_id: str, error: AdapterError) -> list[str]:
    """The failed item's per-attempt records, one line each (attempt, status
    (``null`` without an HTTP status), the already redacted error, outcome,
    backoff, timestamp, duration and the item / step / run cumulative
    overload wait), then one line with the step and run totals and the cap
    that was exceeded (``null`` if none)."""
    lines = [
        f"item {item_id} attempt {a.get('attempt')} status {json.dumps(a.get('status'))} "
        f"error {json.dumps(a.get('error'), ensure_ascii=False)} "
        + " ".join(f"{k} {json.dumps(a.get(k), ensure_ascii=False)}" for k in ATTEMPT_KEYS[4:])
        for a in error.attempts
    ]
    if error.attempts or error.cap is not None:
        lines.append(
            f"item {item_id} overload wait step_wait_s {json.dumps(error.step_wait_s)} "
            f"run_wait_s {json.dumps(error.run_wait_s)} cap {json.dumps(error.cap)}"
            + (f" cap_s {LIMITS[error.cap]}" if error.cap in LIMITS else "")
        )
    return lines


def run_item(
    item: Mapping[str, Any],
    adapter: ChatAdapter,
    run_dir: Path,
    prefetch_fn: PrefetchFn,
    clock: Callable[[], float],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """Live: prefetch every ``source_urls`` entry once, then loop and grade."""
    entries = []
    for url in item["source_urls"]:
        record, body = prefetch_fn(item["id"], url)
        if record.ok and body is not None:
            write_snapshot(run_dir / "snapshots", body)
        entries.append((record, body))
    # Persist successes and failures before a model request can abort the item.
    manifest["records"].extend(r.to_manifest() for r, _ in entries)
    _write_json(run_dir / "manifest.json", manifest)
    tools = ItemTools(item, LiveSnapshots(entries))
    return _grade_item(item, tools, adapter, clock, [r for r, _ in entries])


def replay_item(
    item: Mapping[str, Any],
    adapter: ChatAdapter,
    snapshots: ReplaySnapshots,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Replay the stored pages while running the agent with its normal model adapter."""
    tools = ItemTools(item, snapshots)
    records = [snapshots.record(item["id"], url) for url in item["source_urls"]]
    return _grade_item(item, tools, adapter, clock, records)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    adapter_factory: AdapterFactory | None = None,
    prefetch_fn: PrefetchFn | None = None,
    runs_dir: str | Path = "runs",
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    args = _parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    out = out or sys.stdout
    err = err or sys.stderr
    runs_dir = Path(runs_dir)

    def diagnostic(message: str) -> None:
        try:
            print(message, file=err)
        except UnicodeEncodeError:
            # Redirected output can use a legacy Windows code page.
            print(message.encode("ascii", "backslashreplace").decode("ascii"), file=err)

    try:
        suite: Suite = load_suite(args.suite)
    except SuiteError as e:
        diagnostic(f"suite validation failed: {e}")
        return 2

    items = suite.items
    if args.item:
        known = {it["id"] for it in items}
        unknown = [i for i in args.item if i not in known]
        if unknown:
            diagnostic(f"runner error: unknown item id(s) {unknown}")
            return 3
        items = [it for it in items if it["id"] in set(args.item)]

    # §7.1: path eval/frozen/v<version>.yaml (the loader enforces the file
    # name for kind "frozen"), frozen: true, no item filter; plus every item
    # ran, checked at the end.
    official_eligible = suite.kind == "frozen" and suite.frozen is True and not args.item

    try:
        model = model_from_env(environ)
        adapter = (adapter_factory or default_adapter)(model, environ)
    except ConfigError as e:
        diagnostic(f"configuration error: {e}")
        return 3

    try:
        replay = load_replay(runs_dir, args.replay, suite) if args.replay is not None else None
        if args.baseline is not None:
            baseline = load_baseline(args.baseline, suite)
            if replay and replay.report and baseline["run_id"] == replay.replay_of and baseline != replay.report:
                raise RunnerError("explicit baseline conflicts with the report of the same replayed run")
        elif replay is not None:
            baseline = replay.report
        elif official_eligible:
            baseline = latest_baseline(runs_dir, suite.version, suite.sha256, suite=suite)
        else:
            baseline = None
    except RunnerError as e:
        diagnostic(f"runner error: {e}")
        return 3

    started = now()
    run_id = new_run_id(suite.version, started)
    run_dir = runs_dir / run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        diagnostic(f"runner error: cannot create run directory {run_dir}: {e}")
        return 3

    if replay is None:
        mode, replay_of, source_run_id = "live", None, run_id
        manifest: dict[str, Any] = {"run_id": run_id, "snapshot_source_run_id": run_id, "records": []}
    else:
        mode, replay_of, source_run_id = "replay", replay.replay_of, replay.snapshot_source_run_id
        manifest = {
            "run_id": run_id,
            "replay_of": replay_of,
            "snapshot_source_run_id": source_run_id,
            "records": list(replay.records),  # copied from the replayed run (§7.2)
        }

    results: list[dict[str, Any]] = []
    fetch = prefetch_fn or prefetch
    snapshots = replay.snapshots() if replay is not None else None
    failure: str | None = None
    failure_lines: list[str] = []
    try:
        _write_json(run_dir / "manifest.json", manifest)
        for item in items:  # one at a time, never in parallel (§5.2)
            if snapshots is None:
                summary = run_item(item, adapter, run_dir, fetch, clock, manifest)
            else:
                summary = replay_item(item, adapter, snapshots, clock)
            results.append(summary)
    except AdapterError as e:
        failure = str(e)
        # The item has no report entry; its per-attempt record goes out with the error (§5.2).
        failure_lines = attempt_lines(item["id"], e)
    except OSError as e:
        failure = f"cannot store run data in {run_dir}: {e}"

    complete = failure is None and len(results) == len(items)
    official = official_eligible and complete
    snapshot_complete = replay is not None and replay_snapshot_complete(replay, suite.items) and not any(
        c["error"] in SNAPSHOT_ERRORS for r in results for c in r["tool_calls"]
    )
    report = build_report(
        complete=complete,
        official=official,
        suite_id=suite.id,
        suite_version=suite.version,
        suite_sha256=suite.sha256,
        run_id=run_id,
        mode=mode,
        replay_of=replay_of,
        snapshot_source_run_id=source_run_id,
        started_at=_utc(started),
        finished_at=_utc(now()),
        model=adapter.model,
        temperature=TEMPERATURE,
        limits=LIMITS,
        items=results,
        baseline=baseline,
        snapshot_complete=snapshot_complete,
    )
    try:
        _publish_reports(run_dir, report)
    except OSError as e:
        diagnostic(f"runner error: cannot publish reports or LATEST for {run_dir}: {e}")
        return 3

    if failure is not None:
        diagnostic(f"runner error: {failure}")
        for line in failure_lines:
            diagnostic(f"runner error: {line}")
        return 3

    comparison = report["comparison"]
    print(
        json.dumps(
            {
                "run_id": run_id,
                "official": official,
                "complete": complete,
                "mode": mode,
                "n_passed": report["n_passed"],
                "n_total": report["n_total"],
                "success_rate": report["success_rate"],
                "comparison_status": comparison["status"],
                "invalid_reason": comparison["invalid_reason"],
                "report_json": str(run_dir / "report.json"),
                "report_md": str(run_dir / "report.md"),
            },
            # Paths must round-trip through the console after publication.
            ensure_ascii=True,
            indent=2,
        ),
        file=out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
