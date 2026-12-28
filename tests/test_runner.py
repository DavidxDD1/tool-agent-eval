"""Runner entry point on the dev set (REQUIREMENTS §5.2, §7.1, §7.2). Injected
prefetch and scripted adapter: no network, no model. Frozen-suite, replay and
comparison runs are in ``test_official_runs.py``."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from tool_agent_eval import runner
from tool_agent_eval.agent import MODEL_ENV, ConfigError, default_adapter
from tool_agent_eval.tools import read_snapshot, sha256_ref

from agent_fakes import (
    GOOD_SCRIPT,
    PAGE,
    URL,
    URL2,
    FakePrefetch,
    ScriptedAdapter,
    failed_prefetch,
    item,
    ok_prefetch,
    write_suite,
)

REPO = Path(__file__).resolve().parents[1]
ENV = {MODEL_ENV: "scripted-test-model"}


def _main(argv, tmp_path, replies=GOOD_SCRIPT, environ=ENV, prefetch_fn=None, factory=True):
    out, err = io.StringIO(), io.StringIO()
    adapters = []

    def make(model, env):
        a = ScriptedAdapter(replies, model=model)
        adapters.append(a)
        return a

    rc = runner.main(
        argv,
        environ=environ,
        adapter_factory=make if factory else None,
        prefetch_fn=prefetch_fn or FakePrefetch(),
        runs_dir=tmp_path / "runs",
        out=out,
        err=err,
    )
    return rc, out.getvalue(), err.getvalue(), adapters


def _runs(tmp_path):
    d = tmp_path / "runs"
    return sorted(p for p in d.iterdir() if p.is_dir()) if d.exists() else []


def _report(tmp_path):
    (run_dir,) = _runs(tmp_path)
    return json.loads((run_dir / "report.json").read_text(encoding="utf-8"))


def test_replay_help_discloses_model_calls_and_cost(capsys):
    with pytest.raises(SystemExit) as done:
        runner.main(["--help"])
    assert done.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--replay" in help_text and "model calls may incur charges" in help_text


@pytest.mark.parametrize("unknown", [False, True])
def test_narrow_console_does_not_lose_the_exit_code_or_report_path(tmp_path, unknown):
    suite = write_suite(tmp_path, [item()])
    runs = tmp_path / "结果\U0001f4be" / "runs"
    argv = ["--suite", str(suite)]
    if unknown:
        argv += ["--item", "调试\U0001f4be"]
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii") as stream:
        rc = runner.main(
            argv, environ=ENV, adapter_factory=lambda m, e: ScriptedAdapter(GOOD_SCRIPT),
            prefetch_fn=FakePrefetch(), runs_dir=runs, out=stream, err=stream,
        )
        stream.seek(0)
        if unknown:
            assert rc == 3 and "unknown item" in stream.read() and not runs.exists()
        else:
            summary = json.load(stream)
            assert rc == 0 and Path(summary["report_json"]) == runs / summary["run_id"] / "report.json"
            assert Path(summary["report_json"]).is_file()


def test_dev_run_end_to_end(tmp_path):
    suite = write_suite(tmp_path, [item()])
    fetch = FakePrefetch()
    rc, out, err, adapters = _main(["--suite", str(suite)], tmp_path, prefetch_fn=fetch)
    assert rc == 0, err
    summary = json.loads(out)
    assert summary["official"] is False and summary["mode"] == "live" and summary["complete"] is True
    assert summary["comparison_status"] == "no_previous_run"
    report = _report(tmp_path)
    assert report["official"] is False and report["mode"] == "live" and report["complete"] is True
    assert report["model"] == "scripted-test-model" and report["temperature"] == 0
    assert report["replay_of"] is None and report["snapshot_source_run_id"] == report["run_id"]
    assert (report["n_total"], report["n_passed"], report["success_rate"]) == (1, 1, 1.0)
    assert report["comparison"]["status"] == "no_previous_run"
    (res,) = report["items"]
    assert res["pass"] is True
    assert res["final_fields"] == GOOD_SCRIPT[-1]["fields"]
    assert fetch.calls == [("dev-sample-item", URL)]

    (run_dir,) = _runs(tmp_path)
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "- 官方运行：否\n\n非官方运行，不能写入迭代记录。\n\n## 成功率" in md
    assert "## 与上一次运行对比\n\n没有上一次官方运行。\n" in md
    assert run_dir.name.endswith("-0.1.0-" + run_dir.name[-8:])
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["snapshot_source_run_id"] == run_dir.name
    (rec,) = manifest["records"]
    assert set(rec) == {"item_id", "requested_url", "ok", "error", "final_url", "content_type",
                        "content_hash", "byte_length", "truncated"}
    (snapshot,) = (run_dir / "snapshots").iterdir()
    assert read_snapshot(snapshot.parent, rec["content_hash"]) == PAGE
    assert rec["content_hash"] == sha256_ref(PAGE)
    assert snapshot.name == (rec["content_hash"].replace(":", "-") if os.name == "nt" else rec["content_hash"])
    assert not (tmp_path / "runs" / "LATEST").exists()
    assert not (run_dir / "dev-summary.json").exists()


def test_prefetch_happens_before_model_loop(tmp_path):
    suite = write_suite(tmp_path, [item(source_urls=[URL, URL2])])
    order = []
    fetch = FakePrefetch(lambda i, u: (order.append(("prefetch", u)), ok_prefetch(i, u))[1])

    def first(messages):
        order.append(("model", None))
        return json.dumps(GOOD_SCRIPT[0])

    rc, out, *_ = _main(["--suite", str(suite)], tmp_path, replies=[first, *GOOD_SCRIPT[1:]], prefetch_fn=fetch)
    assert rc == 0
    assert order[:3] == [("prefetch", URL), ("prefetch", URL2), ("model", None)]


def test_items_run_in_order_one_at_a_time(tmp_path):
    items = [item(id="dev-b"), item(id="dev-a")]
    suite = write_suite(tmp_path, items)
    fetch = FakePrefetch()
    rc, out, *_ = _main(["--suite", str(suite)], tmp_path, replies=GOOD_SCRIPT * 2, prefetch_fn=fetch)
    assert rc == 0
    assert [i for i, _ in fetch.calls] == ["dev-b", "dev-a"]
    assert [r["id"] for r in _report(tmp_path)["items"]] == ["dev-b", "dev-a"]


def test_failed_prefetch_recorded_and_returned_to_model(tmp_path):
    suite = write_suite(tmp_path, [item()])
    fetch = FakePrefetch(lambda i, u: failed_prefetch(i, u, "timeout"))
    replies = [GOOD_SCRIPT[0], {"type": "final", "fields": {"radius_km": "1", "diameter_km": "2"}}]
    rc, out, *_ = _main(["--suite", str(suite)], tmp_path, replies=replies, prefetch_fn=fetch)
    assert rc == 0
    (res,) = _report(tmp_path)["items"]
    assert res["tool_calls"][0] == {"step": 1, "name": "fetch_url", "ok": False, "error": "timeout"}
    assert (res["failure_type"], res["detail_code"]) == ("tool_error", "fetch_failed")
    (run_dir,) = _runs(tmp_path)
    (rec,) = json.loads((run_dir / "manifest.json").read_text())["records"]
    assert rec["ok"] is False and rec["error"] == "timeout" and rec["content_hash"] is None
    assert not (run_dir / "snapshots").exists()


def test_no_page_text_in_outputs(tmp_path):
    suite = write_suite(tmp_path, [item()])
    rc, out, *_ = _main(["--suite", str(suite)], tmp_path)
    assert rc == 0
    (run_dir,) = _runs(tmp_path)
    blobs = [out] + [(run_dir / f).read_text(encoding="utf-8") for f in ("manifest.json", "report.json", "report.md")]
    for blob in blobs:
        assert "Planet" not in blob and '"text"' not in blob


@pytest.mark.parametrize("name", [PAGE.decode(), {"text": PAGE.decode()}, ["Planet", "Radius"]])
def test_invalid_tool_names_cannot_copy_page_content_into_a_report(tmp_path, name):
    suite = write_suite(tmp_path, [item()])
    replies = [
        GOOD_SCRIPT[0],
        {"type": "tool", "name": name, "arguments": {}},
        {"type": "tool", "name": "search", "arguments": {}},
        *GOOD_SCRIPT[1:],
    ]
    rc, out, err, _ = _main(["--suite", str(suite)], tmp_path, replies)
    assert rc == 0, err
    report = _report(tmp_path)
    row, = report["items"]
    assert row["failure_type"] == "disallowed_tool" and row["signals"]["disallowed_calls"] == 2
    assert row["tool_calls"][1] == {"step": 2, "name": "[REDACTED]", "ok": False, "error": "disallowed"}
    assert row["tool_calls"][2]["name"] == "search"
    assert "Planet" not in out + err + json.dumps(report)


@pytest.mark.parametrize("call_cite", [True, False], ids=["real-cite", "inline-claim"])
def test_v1_result_checks_do_not_prove_the_derivation(tmp_path, call_cite):
    """The offline counterexample in ITERATION_LOG, under §§4.4 and 5.3."""
    task = item(
        question="What is the total price for two units?",
        answer_fields=[{"name": "total", "type": "integer", "computed": True, "description": "Total price"}],
        gold={"extracted": {"price": "47"}, "answer": {"total": "94"}},
    )
    suite = write_suite(tmp_path, [task])
    fetch = FakePrefetch(lambda i, u: ok_prefetch(i, u, b"Catalog year 2035\nUnit price 47", "text/plain"))
    year = {"name": "year", "type": "integer", "value": "2035", "evidence": "Catalog year 2035"}
    citation = {"url": URL, "evidence": year["evidence"], "field": "total"}
    replies = [
        GOOD_SCRIPT[0],
        {"type": "tool", "name": "extract_fields", "arguments": {"source_id": "s1", "fields": [year]}},
        {"type": "tool", "name": "calculate", "arguments": {"expression": "90 + 4"}},
    ]
    final = {"type": "final", "fields": {"total": "94"}}
    if call_cite:
        replies.append({"type": "tool", "name": "cite", "arguments": citation})
    else:
        final["citations"] = [citation]
    rc, _, err, _ = _main(["--suite", str(suite)], tmp_path, [*replies, final], prefetch_fn=fetch)
    assert rc == 0, err
    row, = _report(tmp_path)["items"]
    assert row["signals"]["extracted_complete"] is False and row["value_score"] == 1
    assert row["citations"] == ([citation] if call_cite else [])
    assert row["signals"]["citation_ok"] is call_cite and row["pass"] is call_cite


def test_missing_model_env_exits_3_without_writing(tmp_path):
    suite = write_suite(tmp_path, [item()])
    fetch = FakePrefetch()
    rc, out, err, adapters = _main(["--suite", str(suite)], tmp_path, environ={}, prefetch_fn=fetch)
    assert rc == 3 and MODEL_ENV in err
    assert adapters == [] and fetch.calls == [] and _runs(tmp_path) == []


def test_blank_model_env_exits_3(tmp_path):
    suite = write_suite(tmp_path, [item()])
    rc, *_ = _main(["--suite", str(suite)], tmp_path, environ={MODEL_ENV: "  "})
    assert rc == 3 and _runs(tmp_path) == []


def test_production_adapter_without_key_is_config_error(tmp_path):
    # The model env alone is not enough for the production adapter (§5.2):
    # OPENAI_API_KEY is checked before mkdir and prefetch.
    suite = write_suite(tmp_path, [item()])
    fetch = FakePrefetch()
    rc, out, err, _ = _main(["--suite", str(suite)], tmp_path, factory=False, prefetch_fn=fetch)
    assert rc == 3 and "OPENAI_API_KEY" in err
    assert fetch.calls == [] and _runs(tmp_path) == []
    with pytest.raises(ConfigError):
        default_adapter("m", {})
    assert default_adapter("m", {"OPENAI_API_KEY": "k"}).model == "m"


def test_invalid_suite_exits_2_before_anything(tmp_path):
    suite = write_suite(tmp_path, [item(example=True)])
    fetch = FakePrefetch()
    rc, out, err, adapters = _main(["--suite", str(suite)], tmp_path, prefetch_fn=fetch)
    assert rc == 2 and "example" in err
    assert adapters == [] and fetch.calls == [] and _runs(tmp_path) == []


def test_eval_spec_doc_is_rejected(tmp_path):
    rc, out, err, _ = _main(["--suite", str(REPO / "docs" / "EVAL_SPEC.md")], tmp_path)
    assert rc == 2


def test_item_filter(tmp_path):
    suite = write_suite(tmp_path, [item(id="dev-a"), item(id="dev-b")])
    fetch = FakePrefetch()
    rc, out, *_ = _main(["--suite", str(suite), "--item", "dev-b"], tmp_path, prefetch_fn=fetch)
    assert rc == 0 and [i for i, _ in fetch.calls] == ["dev-b"]
    assert [r["id"] for r in _report(tmp_path)["items"]] == ["dev-b"]
    rc, out, err, _ = _main(["--suite", str(suite), "--item", "nope"], tmp_path)
    assert rc == 3 and "unknown item" in err


def test_adapter_failure_exits_3(tmp_path):
    suite = write_suite(tmp_path, [item()])

    def boom(messages):
        raise RuntimeError("upstream")

    rc, out, err, _ = _main(["--suite", str(suite)], tmp_path, replies=[boom])
    assert rc == 3 and "adapter call failed" in err
    report = _report(tmp_path)
    assert report["complete"] is False and report["official"] is False
    assert not (tmp_path / "runs" / "LATEST").exists()


def test_run_id_shape():
    from datetime import datetime, timezone

    rid = runner.new_run_id("1.0.0", datetime(2027, 1, 8, 1, 2, 3, tzinfo=timezone.utc))
    assert rid.startswith("20270108T010203Z-1.0.0-") and len(rid.rsplit("-", 1)[1]) == 8


def test_secret_like_env_not_written(tmp_path):
    suite = write_suite(tmp_path, [item()])
    env = {**ENV, "SOME_PROVIDER_API_KEY": "sk-secret-value-123"}
    rc, out, *_ = _main(["--suite", str(suite)], tmp_path, environ=env)
    assert rc == 0 and "sk-secret-value-123" not in out
    (run_dir,) = _runs(tmp_path)
    for f in run_dir.iterdir():
        if f.is_file():
            assert "sk-secret-value-123" not in f.read_text(encoding="utf-8")
