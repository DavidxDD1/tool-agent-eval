"""Official runs, reports, runs/LATEST, --baseline and --replay
(REQUIREMENTS §7.1–§7.4). Temporary frozen-suite fixtures under
``tmp_path/eval/frozen``; injected prefetch and scripted adapter, so no
network and no model. The repository's real ``eval/frozen/v1.0.0.yaml`` is
never run here."""

from __future__ import annotations

import hashlib
import io
import json
import re
from pathlib import Path

import pytest

from tool_agent_eval import runner
from tool_agent_eval.agent import MODEL_ENV
from tool_agent_eval.grader import FAILURE_TYPES
from tool_agent_eval.report import COMPARISON_SENTENCES, ITEM_KEYS, UNOFFICIAL_SENTENCE
from tool_agent_eval.tools import _snapshot_directory

from agent_fakes import (
    GOOD_SCRIPT,
    PAGE,
    URL,
    FakePrefetch,
    ScriptedAdapter,
    failed_prefetch,
    frozen_items,
    item,
    ok_prefetch,
    write_frozen_suite,
    write_suite,
)

ENV = {MODEL_ENV: "scripted-test-model"}
N = 12
WRONG_FINAL = {"type": "final", "fields": {"radius_km": "1", "diameter_km": "2"}}


class NoPrefetch:
    """A replay must never prefetch."""

    calls = 0

    def __call__(self, item_id, url):
        NoPrefetch.calls += 1
        raise AssertionError(f"prefetch called during replay: {item_id} {url}")


def _run(tmp_path, argv, replies=None, prefetch_fn=None, environ=ENV):
    out, err = io.StringIO(), io.StringIO()
    adapters = []

    def make(model, env):
        a = ScriptedAdapter(GOOD_SCRIPT * N if replies is None else replies, model=model)
        adapters.append(a)
        return a

    rc = runner.main(
        argv,
        environ=environ,
        adapter_factory=make,
        prefetch_fn=prefetch_fn or FakePrefetch(),
        runs_dir=tmp_path / "runs",
        out=out,
        err=err,
    )
    summary = json.loads(out.getvalue()) if out.getvalue() else None
    return rc, summary, err.getvalue(), adapters


def _report(tmp_path, run_id):
    d = tmp_path / "runs" / run_id
    return json.loads((d / "report.json").read_text(encoding="utf-8")), (d / "report.md").read_text(encoding="utf-8")


def _latest(tmp_path):
    p = tmp_path / "runs" / "LATEST"
    return p.read_text(encoding="utf-8") if p.exists() else None


def _run_dirs(tmp_path):
    d = tmp_path / "runs"
    return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.exists() else []


def _comparison_section(md):
    return md.split("## 与上一次运行对比\n\n", 1)[1].split("\n", 1)[0]


def _official(tmp_path, suite, replies=None, prefetch_fn=None, extra=()):
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), *extra], replies, prefetch_fn)
    assert rc == 0, err
    return summary["run_id"]


# --------------------------------------------------------------------------
# Official path
# --------------------------------------------------------------------------


def test_official_frozen_run_without_history(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    fetch = FakePrefetch()
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)], prefetch_fn=fetch)
    assert rc == 0, err
    run_id = summary["run_id"]
    assert re.fullmatch(r"\d{8}T\d{6}Z-1\.0\.0-[0-9a-f]{8}", run_id)
    assert summary["official"] is True and summary["comparison_status"] == "no_previous_run"
    assert len(fetch.calls) == N

    report, md = _report(tmp_path, run_id)
    assert report["complete"] is True and report["official"] is True
    assert (report["suite_id"], report["suite_version"]) == ("frozen-v1", "1.0.0")
    assert report["suite_sha256"] == "sha256:" + hashlib.sha256(suite.read_bytes()).hexdigest()
    assert report["run_id"] == run_id and report["mode"] == "live"
    assert report["replay_of"] is None and report["snapshot_source_run_id"] == run_id
    for k in ("started_at", "finished_at"):
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", report[k])
    assert report["model"] == "scripted-test-model" and report["temperature"] == 0
    assert report["limits"] == {"max_steps": 8, "item_timeout_s": 120, "fetch_timeout_s": 20,
                                "max_body_bytes": 2000000, "model_text_chars": 32000,
                                "adapter_retry_wait_step_s": 1800, "adapter_retry_wait_run_s": 14400}
    assert (report["n_total"], report["n_passed"], report["n_failed"]) == (N, N, 0)
    assert report["success_rate"] == 1.0 and report["mean_value_score"] == 1.0
    assert report["failure_taxonomy"] == {k: 0 for k in FAILURE_TYPES}
    assert len(report["items"]) == N
    for it in report["items"]:
        assert set(ITEM_KEYS) <= set(it)
        assert set(it["citations"][0]) == {"url", "evidence", "field"}
        assert all(set(c) == {"step", "name", "ok", "error"} for c in it["tool_calls"])
        assert it["content_hashes"] == [{"url": URL, "content_hash": "sha256:" + hashlib.sha256(PAGE).hexdigest(),
                                         "truncated": False}]

    c = report["comparison"]
    assert c["status"] == "no_previous_run" and c["invalid_reason"] is None
    assert c["agent_delta_valid"] is False and c["baseline_run_id"] is None
    assert c["success_rate_delta"] is None and c["success_rate_before"] is None
    assert c["newly_passed"] == [] and c["newly_failed"] == []
    assert c["taxonomy_delta"] == {k: None for k in FAILURE_TYPES}

    assert md.startswith("# 评测报告\n\n- 套件：frozen-v1 1.0.0\n- 运行：" + run_id
                         + "\n- 模式：live\n- 模型：scripted-test-model\n- 官方运行：是\n\n## 成功率\n\n12/12（1.0）\n")
    assert UNOFFICIAL_SENTENCE not in md
    assert _comparison_section(md) == "没有上一次官方运行。"
    assert _latest(tmp_path) == run_id + "\n"
    manifest = json.loads((tmp_path / "runs" / run_id / "manifest.json").read_text())
    assert manifest["snapshot_source_run_id"] == run_id and len(manifest["records"]) == N


def test_absolute_frozen_path_is_official(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items()).resolve()
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 0 and summary["official"] is True


def test_item_filter_on_frozen_suite_is_not_official(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    first = _official(tmp_path, suite)
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--item", "item-03"], GOOD_SCRIPT)
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    assert report["official"] is False and report["complete"] is True and report["n_total"] == 1
    assert UNOFFICIAL_SENTENCE in md and "- 官方运行：否" in md
    # Not compared with runs/LATEST, and runs/LATEST is untouched.
    assert report["comparison"]["status"] == "no_previous_run"
    assert _latest(tmp_path) == first + "\n"


def test_dev_run_does_not_compare_or_touch_latest(tmp_path):
    frozen = write_frozen_suite(tmp_path, frozen_items())
    first = _official(tmp_path, frozen)
    dev = write_suite(tmp_path, [item()])
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(dev)], GOOD_SCRIPT)
    assert rc == 0
    report, md = _report(tmp_path, summary["run_id"])
    assert report["official"] is False and report["comparison"]["status"] == "no_previous_run"
    assert UNOFFICIAL_SENTENCE in md and _comparison_section(md) == "没有上一次官方运行。"
    assert _latest(tmp_path) == first + "\n"


def test_invalid_frozen_suite_exits_2_without_run_dir(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items(11))
    fetch = FakePrefetch()
    rc, summary, err, adapters = _run(tmp_path, ["--suite", str(suite)], prefetch_fn=fetch)
    assert rc == 2 and summary is None and adapters == [] and fetch.calls == []
    assert not (tmp_path / "runs").exists()


def test_unfrozen_file_under_frozen_path_exits_2(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items(), frozen=False)
    rc, *_ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 2 and not (tmp_path / "runs").exists()


def test_missing_model_on_frozen_suite_exits_3_without_run_dir(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    fetch = FakePrefetch()
    rc, summary, err, adapters = _run(tmp_path, ["--suite", str(suite)], prefetch_fn=fetch, environ={})
    assert rc == 3 and MODEL_ENV in err and fetch.calls == [] and not (tmp_path / "runs").exists()


def test_adapter_failure_mid_run_exits_3_and_keeps_latest(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    first = _official(tmp_path, suite)

    def boom(messages):
        raise RuntimeError("upstream")

    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)], GOOD_SCRIPT * 3 + [boom])
    assert rc == 3 and summary is None and "adapter call failed" in err
    assert _latest(tmp_path) == first + "\n"
    (second,) = [d for d in _run_dirs(tmp_path) if d != first]
    report, md = _report(tmp_path, second)
    assert report["complete"] is False and report["official"] is False
    assert report["n_total"] == 3 and UNOFFICIAL_SENTENCE in md
    manifest = json.loads((tmp_path / "runs" / second / "manifest.json").read_bytes())
    # The failed item's prefetch is evidence even though it has no scored entry.
    assert [r["item_id"] for r in manifest["records"]] == [f"item-{i:02d}" for i in range(4)]


def test_failed_prefetch_is_saved_before_adapter_error(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    rc, _, _, _ = _run(tmp_path, ["--suite", str(suite)], [], FakePrefetch(failed_prefetch))
    assert rc == 3 and _latest(tmp_path) is None
    (rid,) = _run_dirs(tmp_path)
    manifest = json.loads((tmp_path / "runs" / rid / "manifest.json").read_bytes())
    assert manifest["records"] == [failed_prefetch("item-00", URL).record.to_manifest()]
    assert _report(tmp_path, rid)[0]["items"] == []


def test_snapshot_write_failure_is_runner_error(tmp_path, monkeypatch):
    suite = write_frozen_suite(tmp_path, frozen_items())

    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(runner, "write_snapshot", full)
    rc, _, err, adapters = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 3 and "disk full" in err
    assert not adapters[0].calls and _latest(tmp_path) is None


@pytest.mark.parametrize("blocked", ["report.json", "report.md", "LATEST"])
def test_failed_publication_does_not_leave_an_official_result(tmp_path, monkeypatch, blocked):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    replace = runner.os.replace

    def fail_one_target(src, dst):
        if Path(dst).name == blocked:
            raise OSError("target unavailable")
        replace(src, dst)

    monkeypatch.setattr(runner.os, "replace", fail_one_target)
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 3 and summary is None and "target unavailable" in err
    assert _latest(tmp_path) == base + "\n" and _report(tmp_path, base)[0]["official"]
    (rid,) = set(_run_dirs(tmp_path)) - {base}
    folder = tmp_path / "runs" / rid
    assert len(json.loads((folder / "manifest.json").read_bytes())["records"]) == N
    if blocked != "report.json":
        data = json.loads((folder / "report.json").read_bytes())
        assert data["official"] is False and data["complete"] is False and len(data["items"]) == N
    if blocked != "report.md":
        assert UNOFFICIAL_SENTENCE in (folder / "report.md").read_text(encoding="utf-8")
    assert not list((tmp_path / "runs").rglob("*.tmp"))


def test_publishing_latest_does_not_reuse_a_shared_temporary_file(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    other = tmp_path / "runs" / "LATEST.tmp"
    other.parent.mkdir()
    other.write_bytes(b"another writer")
    current = _official(tmp_path, suite)
    assert _latest(tmp_path) == current + "\n"
    assert other.read_bytes() == b"another writer"


def test_secondary_write_failure_warns_about_unconfirmed_report(tmp_path, monkeypatch):
    suite = write_frozen_suite(tmp_path, frozen_items())
    replace = runner.os.replace

    def lose_write_access(src, dst):
        if Path(dst).name == "LATEST" or Path(src).name == "partial.json":
            raise OSError("write access lost")
        replace(src, dst)

    monkeypatch.setattr(runner.os, "replace", lose_write_access)
    rc, _, err, _ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 3 and "write access lost" in err and _latest(tmp_path) is None
    assert "do not use" in err and "report.json" in err


def test_existing_run_directory_is_not_overwritten(tmp_path, monkeypatch):
    suite = write_frozen_suite(tmp_path, frozen_items())
    monkeypatch.setattr(runner, "new_run_id", lambda version, now=None: "20270108T010203Z-1.0.0-a1b2c3d4")
    existing = tmp_path / "runs" / "20270108T010203Z-1.0.0-a1b2c3d4"
    existing.mkdir(parents=True)
    (existing / "keep").write_text("x")
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 3 and "cannot create run directory" in err
    assert [p.name for p in existing.iterdir()] == ["keep"] and _latest(tmp_path) is None


# --------------------------------------------------------------------------
# Automatic comparison with runs/LATEST
# --------------------------------------------------------------------------


def test_live_run_compares_with_latest_but_is_not_attributable(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    first = _official(tmp_path, suite)
    replies = GOOD_SCRIPT[:-1] + [WRONG_FINAL] + GOOD_SCRIPT * (N - 1)
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)], replies)
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    c = report["comparison"]
    assert c["status"] == "compared" and c["baseline_run_id"] == first
    assert c["agent_delta_valid"] is False and c["invalid_reason"] == "live_network"
    assert c["suite_version_match"] is True
    assert c["success_rate_before"] == 1.0 and c["success_rate_after"] == 11 / 12
    assert abs(c["success_rate_delta"] + 1 / 12) < 1e-12
    assert c["newly_failed"] == ["item-00"] and c["newly_passed"] == []
    assert sum(v for v in c["taxonomy_delta"].values()) == 1 and set(c["taxonomy_delta"]) == set(FAILURE_TYPES)
    assert _comparison_section(md) == COMPARISON_SENTENCES["live_network"]
    assert COMPARISON_SENTENCES["agent_delta_valid"] not in md
    assert _latest(tmp_path) == summary["run_id"] + "\n"


def test_latest_pointing_nowhere_is_no_previous_run(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "LATEST").write_text("20200101T000000Z-1.0.0-deadbeef\n")
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 0 and summary["comparison_status"] == "no_previous_run"


@pytest.mark.parametrize("problem", ["filtered", "wrong_run", "bad_count", "wrong_item"])
def test_automatic_comparison_ignores_unusable_latest(tmp_path, problem):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    if problem == "filtered":
        debug = _official(tmp_path, suite, GOOD_SCRIPT, extra=["--item", "item-03"])
        (tmp_path / "runs" / "LATEST").write_text(debug + "\n", encoding="utf-8")
    else:
        report, _ = _report(tmp_path, base)
        if problem == "wrong_run":
            report["run_id"] = "another-run"
        elif problem == "bad_count":
            report["n_passed"] -= 1
        else:
            report["items"][0]["id"] = "unknown"
        (tmp_path / "runs" / base / "report.json").write_text(json.dumps(report), encoding="utf-8")
    current = _official(tmp_path, suite)
    _assert_no_previous_run(*_report(tmp_path, current))
    assert _latest(tmp_path) == current + "\n"


def _assert_no_previous_run(report, md):
    c = report["comparison"]
    assert c["status"] == "no_previous_run" and c["invalid_reason"] is None
    assert c["baseline_run_id"] is None and c["baseline_suite_version"] is None
    assert c["baseline_suite_sha256"] is None and c["suite_version_match"] is None
    assert c["agent_delta_valid"] is False
    assert c["success_rate_before"] is None and c["success_rate_delta"] is None
    assert c["newly_passed"] == [] and c["newly_failed"] == []
    assert c["taxonomy_delta"] == {k: None for k in FAILURE_TYPES} and len(c["taxonomy_delta"]) == 7
    assert _comparison_section(md) == "没有上一次官方运行。"
    assert "suite_version_mismatch" not in json.dumps(report) and "suite_hash_mismatch" not in json.dumps(report)


def test_new_suite_version_does_not_compare_with_latest(tmp_path):
    # §7.1: automatic comparison only when runs/LATEST is of the same suite bytes.
    first = _official(tmp_path, write_frozen_suite(tmp_path, frozen_items()))
    suite2 = write_frozen_suite(tmp_path, frozen_items(), version="1.0.1")
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite2)])
    assert rc == 0, err
    assert summary["comparison_status"] == "no_previous_run"
    report, md = _report(tmp_path, summary["run_id"])
    assert report["suite_version"] == "1.0.1"
    _assert_no_previous_run(report, md)
    assert _latest(tmp_path) == summary["run_id"] + "\n" != first + "\n"


def test_same_version_changed_suite_bytes_does_not_compare_with_latest(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    first = _official(tmp_path, suite)
    assert _latest(tmp_path) == first + "\n"
    first_report, _ = _report(tmp_path, first)
    write_frozen_suite(tmp_path, frozen_items(notes="edited fixture"))  # same version, other bytes
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)])
    assert rc == 0, err
    assert summary["comparison_status"] == "no_previous_run"
    report, md = _report(tmp_path, summary["run_id"])
    assert report["suite_version"] == first_report["suite_version"]
    assert report["suite_sha256"] != first_report["suite_sha256"]
    _assert_no_previous_run(report, md)
    assert _latest(tmp_path) == summary["run_id"] + "\n"


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------


def test_replay_of_baseline_is_attributable(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    NoPrefetch.calls = 0
    rc, summary, err, adapters = _run(tmp_path, ["--suite", str(suite), "--replay", base], prefetch_fn=NoPrefetch())
    assert rc == 0, err
    assert NoPrefetch.calls == 0
    report, md = _report(tmp_path, summary["run_id"])
    assert report["mode"] == "replay" and report["replay_of"] == base
    assert report["snapshot_source_run_id"] == base and report["official"] is True
    assert report["n_passed"] == N
    c = report["comparison"]
    assert c["status"] == "compared" and c["baseline_run_id"] == base
    assert c["agent_delta_valid"] is True and c["invalid_reason"] is None
    assert c["success_rate_delta"] == 0.0 and c["taxonomy_delta"] == {k: 0 for k in FAILURE_TYPES}
    assert "- 模式：replay" in md
    assert _comparison_section(md) == "这次对比可以归因于智能体改动：套件版本相同，并且本次抓取回放了基线快照。"
    assert _latest(tmp_path) == summary["run_id"] + "\n"

    run_dir = tmp_path / "runs" / summary["run_id"]
    manifest = json.loads((run_dir / "manifest.json").read_text())
    base_manifest = json.loads((tmp_path / "runs" / base / "manifest.json").read_text())
    assert manifest["snapshot_source_run_id"] == base and manifest["replay_of"] == base
    assert manifest["records"] == base_manifest["records"]
    assert not (run_dir / "snapshots").exists()


def test_replay_gives_model_the_same_fetch_result_as_live(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    rc, live, _, live_adapters = _run(tmp_path, ["--suite", str(suite)])
    rc, _, _, replay_adapters = _run(tmp_path, ["--suite", str(suite), "--replay", live["run_id"]],
                                     prefetch_fn=NoPrefetch())
    assert rc == 0
    tool_msg = lambda a: a.calls[1][-1]  # noqa: E731 - the fetch_url result sent with step 2
    assert tool_msg(live_adapters[0])["role"] == "tool"
    assert tool_msg(live_adapters[0]) == tool_msg(replay_adapters[0])


def test_chained_replay_reads_the_original_live_snapshots(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    live = _official(tmp_path, suite)
    first = _official(tmp_path, suite, prefetch_fn=NoPrefetch(), extra=["--replay", live])
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", first], prefetch_fn=NoPrefetch())
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    assert report["replay_of"] == first and report["snapshot_source_run_id"] == live
    assert report["n_passed"] == N
    c = report["comparison"]
    assert c["baseline_run_id"] == first and c["agent_delta_valid"] is True


@pytest.mark.parametrize("field", ["content_type", "final_url", "replay_of", "source_identity"])
def test_conflicting_copy_of_live_manifest_stops_before_model(tmp_path, field):
    suite = write_frozen_suite(tmp_path, frozen_items())
    live = _official(tmp_path, suite)
    prior = _official(tmp_path, suite, prefetch_fn=NoPrefetch(), extra=["--replay", live])
    path = tmp_path / "runs" / (live if field == "source_identity" else prior) / "manifest.json"
    manifest = json.loads(path.read_bytes())
    if field == "source_identity":
        manifest["snapshot_source_run_id"] = prior
    elif field == "replay_of":
        manifest["replay_of"] = "unrelated"
    else:
        manifest["records"][0][field] = "text/plain" if field == "content_type" else URL + "/wrong"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    rc, summary, err, adapters = _run(tmp_path, ["--suite", str(suite), "--replay", prior], prefetch_fn=NoPrefetch())
    assert rc == 3 and summary is None and "manifest" in err
    assert not adapters[0].calls and _latest(tmp_path) == prior + "\n"
    assert set(_run_dirs(tmp_path)) == {live, prior}


def test_replaced_body_and_manifest_hash_conflict_with_report(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    live = _official(tmp_path, suite)
    folder = tmp_path / "runs" / live
    manifest = json.loads((folder / "manifest.json").read_bytes())
    replacement = PAGE + b" "
    manifest["records"][0].update(
        content_hash=runner.write_snapshot(folder / "snapshots", replacement),
        byte_length=len(replacement),
    )
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    rc, _, err, adapters = _run(tmp_path, ["--suite", str(suite), "--replay", live], prefetch_fn=NoPrefetch())
    assert rc == 3 and "manifest" in err and not adapters[0].calls
    assert _run_dirs(tmp_path) == [live] and _latest(tmp_path) == live + "\n"


def test_replay_with_other_baseline_is_replay_baseline_mismatch(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    a = _official(tmp_path, suite)
    b = _official(tmp_path, suite)
    rc, summary, err, _ = _run(
        tmp_path,
        ["--suite", str(suite), "--replay", a, "--baseline", str(tmp_path / "runs" / b / "report.json")],
        prefetch_fn=NoPrefetch(),
    )
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    c = report["comparison"]
    assert (c["status"], c["baseline_run_id"], c["invalid_reason"]) == ("compared", b, "replay_baseline_mismatch")
    assert c["agent_delta_valid"] is False
    assert _comparison_section(md) == "这次回放的不是对比基线那一次运行，不把分数差归因于智能体。"


def test_replay_after_suite_bytes_changed_is_hash_mismatch(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    write_frozen_suite(tmp_path, frozen_items(notes="edited fixture"))
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", base], prefetch_fn=NoPrefetch())
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    c = report["comparison"]
    assert (c["status"], c["invalid_reason"]) == ("suite_version_mismatch", "suite_hash_mismatch")
    assert c["suite_version_match"] is True and c["success_rate_delta"] is None
    assert _comparison_section(md) == "套件版本号相同但文件内容已变，不计算成功率差值。"


def _fixture_bodies(tmp_path, base):
    directory = tmp_path / "runs" / base / "snapshots"
    return _snapshot_directory(directory).iterdir()


def test_replay_with_missing_snapshot_body(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    for f in _fixture_bodies(tmp_path, base):
        f.unlink()
    replies = [GOOD_SCRIPT[0], WRONG_FINAL] * N
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", base], replies, NoPrefetch())
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    it = report["items"][0]
    assert it["tool_calls"][0]["error"] == "snapshot_missing"
    assert (it["failure_type"], it["detail_code"]) == ("tool_error", "incomplete_snapshot")
    assert "| item-00 | 否 | 0.0 | tool_error | 回放快照缺少该 URL 或哈希不一致（incomplete_snapshot） |" in md
    c = report["comparison"]
    assert (c["status"], c["invalid_reason"], c["agent_delta_valid"]) == ("compared", "incomplete_snapshot", False)
    assert c["newly_failed"] == [f"item-{i:02d}" for i in range(N)]
    assert _comparison_section(md) == "回放快照不完整，不把分数差归因于智能体。"


def test_replay_with_tampered_snapshot_is_mismatch(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    for f in _fixture_bodies(tmp_path, base):
        f.write_bytes(b"tampered")
    replies = [GOOD_SCRIPT[0], WRONG_FINAL] * N
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", base], replies, NoPrefetch())
    report, _ = _report(tmp_path, summary["run_id"])
    assert report["items"][0]["tool_calls"][0]["error"] == "snapshot_mismatch"
    assert report["comparison"]["invalid_reason"] == "incomplete_snapshot"


def test_replay_manifest_missing_a_record_is_incomplete_even_if_unfetched(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    mpath = tmp_path / "runs" / base / "manifest.json"
    manifest = json.loads(mpath.read_text())
    manifest["records"] = manifest["records"][1:]
    mpath.write_text(json.dumps(manifest))
    # item-00 now has no record; the model never calls fetch_url for it.
    replies = [WRONG_FINAL] + GOOD_SCRIPT * (N - 1)
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", base], replies, NoPrefetch())
    assert rc == 0, err
    report, _ = _report(tmp_path, summary["run_id"])
    assert report["comparison"]["invalid_reason"] == "incomplete_snapshot"


@pytest.mark.parametrize("field", ["ok", "content_type", "byte_length", "truncated"])
def test_incomplete_prefetch_record_is_not_attributable(tmp_path, field):
    items = frozen_items()
    base = _official(tmp_path, write_frozen_suite(tmp_path, items))
    source = runner.load_replay(tmp_path / "runs", base)
    del source.records[0][field]
    assert not runner.replay_snapshot_complete(source, items)


def test_inconsistent_prefetch_metadata_is_not_attributable(tmp_path):
    items = frozen_items()
    base = _official(tmp_path, write_frozen_suite(tmp_path, items))
    source = runner.load_replay(tmp_path / "runs", base)
    source.records[0]["byte_length"] += 1
    assert not runner.replay_snapshot_complete(source, items)
    source.records[0] = failed_prefetch("item-00", URL, "snapshot_missing").record.to_manifest()
    assert not runner.replay_snapshot_complete(source, items)


@pytest.mark.parametrize("field, value", [("byte_length", float(len(PAGE))), ("ok", 1), ("truncated", 0)])
def test_manifest_does_not_confuse_json_numbers_and_booleans(tmp_path, field, value):
    items = frozen_items()
    base = _official(tmp_path, write_frozen_suite(tmp_path, items))
    source = runner.load_replay(tmp_path / "runs", base)
    source.records[0][field] = value
    assert not runner.replay_snapshot_complete(source, items)


@pytest.mark.parametrize("field, value", [("final_url", None), ("final_url", ""), ("truncated", True)])
def test_successful_snapshot_needs_a_destination_and_consistent_length(tmp_path, field, value):
    items = frozen_items()
    base = _official(tmp_path, write_frozen_suite(tmp_path, items))
    source = runner.load_replay(tmp_path / "runs", base)
    source.records[0][field] = value  # PAGE is shorter than the truncation limit.
    assert not runner.replay_snapshot_complete(source, items)


@pytest.mark.parametrize("field, value", [("byte_length", 12), ("truncated", True)])
def test_recorded_failure_cannot_claim_a_stored_body(tmp_path, field, value):
    items = frozen_items()
    base = _official(tmp_path, write_frozen_suite(tmp_path, items))
    source = runner.load_replay(tmp_path / "runs", base)
    source.records[0] = failed_prefetch("item-00", URL).record.to_manifest()
    assert runner.replay_snapshot_complete(source, items)
    source.records[0][field] = value
    assert not runner.replay_snapshot_complete(source, items)


@pytest.mark.parametrize("key", ["run_id", "snapshot_source_run_id", "live_source", "item_id", "content_type", "error"])
def test_malformed_manifest_stops_before_model(tmp_path, key):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    path = tmp_path / "runs" / base / "manifest.json"
    manifest = json.loads(path.read_bytes())
    if key == "live_source":
        report, _ = _report(tmp_path, base)
        manifest["snapshot_source_run_id"] = report["snapshot_source_run_id"] = "different-run"
        path.with_name("report.json").write_text(json.dumps(report), encoding="utf-8")
    elif key in manifest:
        manifest[key] = "different-run"
    else:
        manifest["records"][0][key] = ["bad type"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    rc, _, err, adapters = _run(tmp_path, ["--suite", str(suite), "--replay", base], prefetch_fn=NoPrefetch())
    assert rc == 3 and "manifest" in err and not adapters[0].calls
    assert _run_dirs(tmp_path) == [base] and _latest(tmp_path) == base + "\n"


def test_recorded_environment_failure_keeps_replay_attributable(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())

    def fetch(item_id, url):
        return failed_prefetch(item_id, url, "timeout") if item_id == "item-00" else ok_prefetch(item_id, url)

    replies = [GOOD_SCRIPT[0], WRONG_FINAL] + GOOD_SCRIPT * (N - 1)
    base = _official(tmp_path, suite, replies, FakePrefetch(fetch))
    manifest = json.loads((tmp_path / "runs" / base / "manifest.json").read_text())
    assert manifest["records"][0]["ok"] is False and manifest["records"][0]["error"] == "timeout"

    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", base], replies, NoPrefetch())
    assert rc == 0, err
    report, md = _report(tmp_path, summary["run_id"])
    it = report["items"][0]
    assert it["tool_calls"][0]["error"] == "timeout"
    assert (it["failure_type"], it["detail_code"]) == ("tool_error", "fetch_failed")
    assert it["content_hashes"] == [{"url": URL, "content_hash": None, "truncated": None}]
    c = report["comparison"]
    assert c["agent_delta_valid"] is True and c["invalid_reason"] is None
    assert "| item-00 | 否 | 0.0 | tool_error | 抓取失败（fetch_failed） |" in md


def test_replay_of_unknown_run_exits_3_before_run_dir(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    for bad in ("20200101T000000Z-1.0.0-deadbeef", "../x", ".."):
        rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", bad], prefetch_fn=NoPrefetch())
        assert rc == 3 and summary is None
    assert _run_dirs(tmp_path) == []


def test_unreadable_baseline_exits_3_before_run_dir(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    for path in (bad, tmp_path / "missing.json"):
        rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--baseline", str(path)])
        assert rc == 3 and "baseline" in err
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("flag", ["--baseline", "--replay"])
@pytest.mark.parametrize("problem", [
    "item", "duplicate", "pass", "rate", "taxonomy", "bool_count", "json", "null",
    "conflicting_keys", "surrogate", "non_finite", "too_deep",
    "no_final", "no_trace", "no_refs", "duplicate_ref", "other_url", "conflicting_score", "below_threshold",
    "changed_answer", "stale_score", "empty_trace", "lost_citation", "stale_signal",
    "bad_call", "bad_error", "bad_step", "timed_out_final",
])
def test_corrupt_comparison_input_stops_before_paid_work(tmp_path, flag, problem):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    path = tmp_path / "runs" / base / "report.json"
    data = json.loads(path.read_bytes())
    first = data["items"][0]
    if problem == "item":
        data["items"][0] = None
    elif problem == "duplicate":
        data["items"][0]["id"] = data["items"][1]["id"]
    elif problem == "pass":
        data["items"][0]["pass"] = "false"
    elif problem == "rate":
        data["success_rate"] = 0.25
    elif problem == "taxonomy":
        data["failure_taxonomy"]["wrong_answer"] = "broken"
    elif problem == "bool_count":
        data["n_failed"] = False
    elif problem == "no_final":
        data["items"][0]["final_fields"] = None  # still claims a pass
    elif problem == "no_trace":
        del data["items"][0]["tool_calls"]
    elif problem == "no_refs":
        data["items"][0]["content_hashes"] = []
    elif problem == "duplicate_ref":
        data["items"][0]["content_hashes"] *= 2
    elif problem == "other_url":
        data["items"][0]["content_hashes"][0]["url"] = URL + "/other"
    elif problem == "conflicting_score":
        data["items"][0]["signals"]["value_score"] = 0
    elif problem == "below_threshold":
        data["items"][0]["signals"]["value_score"] = data["items"][0]["value_score"] = 0.5
        data.update(runner.totals(data["items"]))
    elif problem == "changed_answer":
        first["final_fields"]["radius_km"] = "12"
    elif problem == "stale_score":
        # The answers are unchanged. Lowering both scores and recalculating
        # totals used to manufacture a one-item gain on identical replies.
        first["signals"]["value_score"] = first["value_score"] = 0
        first.update({"pass": False, "failure_type": "wrong_answer"})
        data.update(runner.totals(data["items"]))
    elif problem == "empty_trace":
        first["tool_calls"] = []
        first["citations"] = []
    elif problem == "lost_citation":
        first["citations"] = []
    elif problem == "stale_signal":
        first["signals"]["fetch_errors"] = 1
    elif problem == "bad_call":
        first["tool_calls"][0] = None
    elif problem == "bad_error":
        first["tool_calls"][0].update(ok=False, error=[])
    elif problem == "bad_step":
        first["tool_calls"][-1]["step"] = data["limits"]["max_steps"]  # no step left for final
    elif problem == "timed_out_final":
        first["signals"]["timeout"] = True
    body = {"json": "{", "null": "null"}.get(problem, json.dumps(data))
    if problem == "conflicting_keys":
        body = '{"official": false,' + body[1:]
    elif problem == "surrogate":
        body = json.dumps(dict(data, model="\ud800"))
    elif problem == "non_finite":
        body = json.dumps(dict(data, temperature=float("inf")))
    elif problem == "too_deep":
        body = "[" * 1200 + "0" + "]" * 1200
    path.write_text(body, encoding="utf-8")
    fetch = FakePrefetch()
    args = ["--suite", str(suite), flag, str(path) if flag == "--baseline" else base]
    rc, summary, err, adapters = _run(tmp_path, args, prefetch_fn=fetch)
    assert rc == 3 and summary is None and "report" in err
    assert not fetch.calls and not adapters[0].calls
    assert _run_dirs(tmp_path) == [base] and _latest(tmp_path) == base + "\n"


def test_direct_answer_cannot_be_marked_wrong_to_inflate_a_later_gain(tmp_path):
    task = item(question="What radius does the page give?")
    task["require_tools"].remove("calculate")
    task["answer_fields"].pop()
    task["gold"] = {"answer": {"radius_km": "6378.137"}}
    suite = write_suite(tmp_path, [task])
    script = [GOOD_SCRIPT[0], GOOD_SCRIPT[1], GOOD_SCRIPT[3], {"type": "final", "fields": {"radius_km": "6378.137"}}]
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite)], script)
    assert rc == 0 and summary["n_passed"] == 1, err
    rid = summary["run_id"]
    saved, _ = _report(tmp_path, rid)
    saved["items"][0].update({"pass": False, "failure_type": "wrong_answer"})
    saved.update(runner.totals(saved["items"]))
    (tmp_path / "runs" / rid / "report.json").write_text(json.dumps(saved), encoding="utf-8")
    rc, _, _, adapters = _run(tmp_path, ["--suite", str(suite), "--replay", rid], script, NoPrefetch())
    assert rc == 3 and not adapters[0].calls


def test_replay_keeps_real_failure_when_calculation_output_was_omitted(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    # The final answer matches gold, but the calculator returned another
    # value. Published call summaries intentionally omit the result (§7.3).
    first = list(GOOD_SCRIPT)
    first[2] = dict(first[2], arguments={"expression": "2+3"})
    base = _official(tmp_path, suite, replies=first + GOOD_SCRIPT * (N - 1))
    failed = _report(tmp_path, base)[0]["items"][0]
    assert not failed["pass"] and failed["value_score"] == 1
    rc, replay, err, _ = _run(tmp_path, ["--suite", str(suite), "--replay", base], prefetch_fn=NoPrefetch())
    assert rc == 0, err
    comparison = _report(tmp_path, replay["run_id"])[0]["comparison"]
    assert comparison["agent_delta_valid"] and comparison["newly_passed"] == [failed["id"]]


def test_explicit_copy_cannot_disagree_with_the_replayed_run(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    base = _official(tmp_path, suite)
    other = _official(tmp_path, suite, replies=[WRONG_FINAL] * N)
    copy = tmp_path / "copy.json"
    # Two plausible reports, same identity, opposite scores. Treat this as a
    # corrupt input before charging for a replay, not a 0% -> 100% improvement.
    edited, _ = _report(tmp_path, other)
    edited["run_id"] = edited["snapshot_source_run_id"] = base
    copy.write_text(json.dumps(edited), encoding="utf-8")
    args = ["--suite", str(suite), "--replay", base, "--baseline", str(copy)]
    rc, summary, err, adapters = _run(tmp_path, args, prefetch_fn=NoPrefetch())
    assert rc == 3 and summary is None and "baseline" in err and not adapters[0].calls
    assert _run_dirs(tmp_path) == sorted([base, other]) and _latest(tmp_path) == other + "\n"

    # Whitespace and JSON key order do not change the meaning of the report.
    copy.write_text(json.dumps(_report(tmp_path, base)[0], sort_keys=True), encoding="utf-8")
    rc, summary, err, _ = _run(tmp_path, args, prefetch_fn=NoPrefetch())
    assert rc == 0, err
    comparison = _report(tmp_path, summary["run_id"])[0]["comparison"]
    assert comparison["agent_delta_valid"] and comparison["success_rate_delta"] == 0


def test_explicit_baseline_on_live_run(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    a = _official(tmp_path, suite)
    _official(tmp_path, suite)
    rc, summary, err, _ = _run(tmp_path, ["--suite", str(suite), "--baseline", str(tmp_path / "runs" / a / "report.json")])
    report, _ = _report(tmp_path, summary["run_id"])
    assert report["comparison"]["baseline_run_id"] == a
    assert report["comparison"]["invalid_reason"] == "live_network"


# --------------------------------------------------------------------------
# No page text, no secrets
# --------------------------------------------------------------------------


def test_reports_hold_no_page_text_or_secrets(tmp_path):
    suite = write_frozen_suite(tmp_path, frozen_items())
    env = {**ENV, "OPENAI_API_KEY": "sk-secret-value-123", "SOME_TOKEN": "tok-secret-456"}
    outs = []
    rc, live, *_ = _run(tmp_path, ["--suite", str(suite)], environ=env)
    outs.append(json.dumps(live))
    rc, replay, *_ = _run(tmp_path, ["--suite", str(suite), "--replay", live["run_id"]],
                          prefetch_fn=NoPrefetch(), environ=env)
    outs.append(json.dumps(replay))
    for rid in (live["run_id"], replay["run_id"]):
        d = tmp_path / "runs" / rid
        outs += [(d / f).read_text(encoding="utf-8") for f in ("report.json", "report.md", "manifest.json")]
    outs.append((tmp_path / "runs" / "LATEST").read_text())
    for blob in outs:
        assert "Planet" not in blob and '"text"' not in blob
        assert "sk-secret-value-123" not in blob and "tok-secret-456" not in blob
