"""Dev-set entry point (REQUIREMENTS §5.2, §7.1, §7.2). Injected prefetch and
scripted adapter: no network, no model."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from tool_agent_eval import runner
from tool_agent_eval.agent import MODEL_ENV, ConfigError, default_adapter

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
    return sorted(d.iterdir()) if d.exists() else []


def test_dev_run_end_to_end(tmp_path):
    suite = write_suite(tmp_path, [item()])
    fetch = FakePrefetch()
    rc, out, err, adapters = _main(["--suite", str(suite)], tmp_path, prefetch_fn=fetch)
    assert rc == 0, err
    summary = json.loads(out)
    assert summary["official"] is False and summary["mode"] == "live" and summary["complete"] is True
    assert summary["model"] == "scripted-test-model" and summary["temperature"] == 0
    assert "success_rate" not in summary
    (res,) = summary["items"]
    assert res["final_valid"] is True and res["pass"] is True
    assert res["final_fields"] == GOOD_SCRIPT[-1]["fields"]
    assert fetch.calls == [("dev-sample-item", URL)]

    (run_dir,) = _runs(tmp_path)
    assert run_dir.name.endswith("-0.1.0-" + run_dir.name[-8:])
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["snapshot_source_run_id"] == run_dir.name
    (rec,) = manifest["records"]
    assert set(rec) == {"item_id", "requested_url", "ok", "error", "final_url", "content_type",
                        "content_hash", "byte_length", "truncated"}
    assert (run_dir / "snapshots" / rec["content_hash"]).read_bytes() == PAGE
    assert not (tmp_path / "runs" / "LATEST").exists()
    assert not (run_dir / "report.json").exists()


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
    assert [r["id"] for r in json.loads(out)["items"]] == ["dev-b", "dev-a"]


def test_failed_prefetch_recorded_and_returned_to_model(tmp_path):
    suite = write_suite(tmp_path, [item()])
    fetch = FakePrefetch(lambda i, u: failed_prefetch(i, u, "timeout"))
    replies = [GOOD_SCRIPT[0], {"type": "final", "fields": {"radius_km": "1", "diameter_km": "2"}}]
    rc, out, *_ = _main(["--suite", str(suite)], tmp_path, replies=replies, prefetch_fn=fetch)
    assert rc == 0
    (res,) = json.loads(out)["items"]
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
    for blob in (out, (run_dir / "manifest.json").read_text(), (run_dir / "dev-summary.json").read_text()):
        assert "Planet" not in blob and '"text"' not in blob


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


def test_frozen_suite_not_run_in_m2(tmp_path):
    d = tmp_path / "eval" / "frozen"
    d.mkdir(parents=True)
    p = d / "v1.0.0.yaml"
    p.write_text(json.dumps({"id": "frozen-v1", "version": "1.0.0", "frozen": True,
                             "items": [item(id=f"item-{i}") for i in range(12)]}))
    rc, out, err, adapters = _main(["--suite", str(p)], tmp_path)
    assert rc == 3 and "M4" in err and _runs(tmp_path) == []


def test_item_filter(tmp_path):
    suite = write_suite(tmp_path, [item(id="dev-a"), item(id="dev-b")])
    fetch = FakePrefetch()
    rc, out, *_ = _main(["--suite", str(suite), "--item", "dev-b"], tmp_path, prefetch_fn=fetch)
    assert rc == 0 and [i for i, _ in fetch.calls] == ["dev-b"]
    rc, out, err, _ = _main(["--suite", str(suite), "--item", "nope"], tmp_path)
    assert rc == 3 and "unknown item" in err


def test_adapter_failure_exits_3(tmp_path):
    suite = write_suite(tmp_path, [item()])

    def boom(messages):
        raise RuntimeError("upstream")

    rc, out, err, _ = _main(["--suite", str(suite)], tmp_path, replies=[boom])
    assert rc == 3 and "adapter call failed" in err
    (run_dir,) = _runs(tmp_path)
    assert json.loads((run_dir / "dev-summary.json").read_text())["complete"] is False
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
            assert "sk-secret-value-123" not in f.read_text()
