"""Offline checks on recorded V1 evidence, never an evaluation entry point."""

import json
import re
from pathlib import Path

import pytest

from tool_agent_eval.grader import grade
from tool_agent_eval.report import ITEM_KEYS, compare, no_previous_run, render_markdown
from tool_agent_eval.runner import ATTEMPT_KEYS, load_baseline, load_replay, replay_snapshot_complete
from tool_agent_eval.suite import load_suite
from tool_agent_eval.tools import LIMITS, ItemTools

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"


def _entries():
    log = (ROOT / "docs/ITERATION_LOG.md").read_text(encoding="utf-8")
    for block in log.split("\n## "):
        entry = dict(re.findall(r"^- (\w+):[ \t]*(.*)$", block, re.MULTILINE))
        if entry.get("suite") == "frozen-v1 1.0.0" and entry.get("entry_type") in ("baseline", "agent_change"):
            yield entry


def test_published_v1_reports_match_log():
    """Check the shareable evidence without claiming to have the private pages."""
    suite = load_suite(ROOT / "eval/frozen/v1.0.0.yaml")
    reports = {}
    for entry in _entries():
        rid = entry["after_run_id"]
        assert re.fullmatch(r"\d{8}T\d{6}Z-1\.0\.0-[0-9a-f]{8}", rid) and rid not in reports
        folder = RUNS / rid
        report = load_baseline(folder / "report.json", suite)
        assert report["run_id"] == rid and report["official"] is True and report["complete"] is True
        assert (report["suite_id"], report["suite_version"]) == (suite.id, suite.version)
        assert report["suite_sha256"] == entry["suite_sha256"] == suite.sha256
        assert report["temperature"] == 0 and report["limits"] == LIMITS
        assert report["mode"] == entry["mode"]
        assert report["n_total"] == int(entry["after_total"]) == len(suite.items) == 20
        assert report["n_passed"] == int(entry["after_passed"])
        assert report["success_rate"] == float(entry["after_success_rate"])
        for item, row in zip(suite.items, report["items"], strict=True):
            assert item["id"] == row["id"] and set(row) == set(ITEM_KEYS)
            calls = row["tool_calls"]
            assert all(set(c) == {"step", "name", "ok", "error"} for c in calls)
            assert all(set(a) == set(ATTEMPT_KEYS) for a in row["adapter_retries"])
            assert [ref["url"] for ref in row["content_hashes"]] == item["source_urls"]
            assert all(set(ref) == {"url", "content_hash", "truncated"} for ref in row["content_hashes"])
            assert len(row["citations"]) == sum(c["name"] == "cite" and c["ok"] for c in calls)
            for citation in row["citations"]:
                assert set(citation) == {"url", "evidence", "field"} and 1 <= len(citation["evidence"]) <= 400
            # Public calls omit tool outputs. Only recompute the value score and
            # signals that do not depend on extraction or calculation outputs.
            check = grade(item, row["final_fields"], calls)
            assert check.value_score == row["value_score"]
            for key in ("value_score", "disallowed_calls", "fetch_errors", "citation_ok", "required_tools_ok"):
                assert check.signals[key] == row["signals"][key], (rid, item["id"], key)
        assert (folder / "report.md").read_text(encoding="utf-8") == render_markdown(report)

        comparison = report["comparison"]
        assert comparison["agent_delta_valid"] is json.loads(entry["agent_delta_valid"])
        assert comparison["invalid_reason"] == (entry["invalid_reason"] or None)
        if entry["entry_type"] == "baseline":
            assert report["mode"] == "live" and report["snapshot_source_run_id"] == rid
            assert report["replay_of"] is None and comparison == no_previous_run(report["success_rate"])
        elif comparison["agent_delta_valid"]:
            before = reports[entry["before_run_id"]]
            assert report["model"] == before["model"]
            # Recompute the published claim under its stated snapshot condition.
            # The separate local test checks that condition against the actual bytes.
            assert comparison == compare(report, before, snapshot_complete=True)
            assert report["mode"] == "replay" and comparison["status"] == "compared"
            assert report["replay_of"] == entry["replay_of"] == comparison["baseline_run_id"] == before["run_id"]
            assert report["snapshot_source_run_id"] == before["snapshot_source_run_id"]
            assert int(entry["before_passed"]) == before["n_passed"]
            assert float(entry["before_success_rate"]) == comparison["success_rate_before"] == before["success_rate"]
            assert comparison["success_rate_delta"] == pytest.approx(report["success_rate"] - before["success_rate"])
            for key in ("newly_passed", "newly_failed", "taxonomy_delta"):
                assert comparison[key] == json.loads(entry[key])
            for row, prior in zip(report["items"], before["items"], strict=True):
                assert row["content_hashes"] == prior["content_hashes"]
        reports[rid] = report
    assert any(r["comparison"]["agent_delta_valid"] for r in reports.values())


def test_local_v1_snapshots_and_citations():
    """A clean clone contains reports only. A partial local archive must fail visibly."""
    suite = load_suite(ROOT / "eval/frozen/v1.0.0.yaml")
    ids = [entry["after_run_id"] for entry in _entries()]
    if not any((RUNS / rid / name).exists() for rid in ids for name in ("manifest.json", "snapshots")):
        pytest.skip("Private manifests and snapshots are not included in a clean checkout")
    for rid in ids:
        source = load_replay(RUNS, rid, suite)
        assert replay_snapshot_complete(source, suite.items), rid
        assert source.report is not None
        snapshots = source.snapshots()
        for item, row in zip(suite.items, source.report["items"], strict=True):
            assert item["id"] == row["id"]
            tools = ItemTools(item, snapshots)
            for url in item["source_urls"]:
                result = tools.execute("fetch_url", {"url": url})
                assert result["ok"] is snapshots.record(item["id"], url).ok
            for citation in row["citations"]:
                assert tools.execute("cite", citation)["ok"], (rid, item["id"], citation["field"])
