"""report.py: totals, comparison precedence and §7.4 wording. Pure functions."""

from __future__ import annotations

from pathlib import Path

import pytest

from tool_agent_eval.grader import FAILURE_TYPES
from tool_agent_eval.report import (
    COMPARISON_SENTENCES,
    DETAIL_LABELS,
    FAILURE_TYPE_LABELS,
    INVALID_REASONS,
    UNOFFICIAL_SENTENCE,
    build_report,
    item_note,
    render_markdown,
)

REPO = Path(__file__).resolve().parents[1]
SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64


def _item(id, passed, ft=None, detail=None, score=None):
    return {
        "id": id,
        "pass": passed,
        "value_score": (1.0 if passed else 0.0) if score is None else score,
        "failure_type": ft,
        "detail_code": detail,
        "signals": {},
        "final_fields": None,
        "citations": [],
        "tool_calls": [],
        "content_hashes": [],
        "adapter_retries": [],
    }


ITEMS = [
    _item("a", True),
    _item("b", False, "extraction_miss", None, 0.5),
    _item("c", False, "no_answer", "timeout"),
    _item("d", True),
]


def _report(items=ITEMS, baseline=None, mode="live", replay_of=None, version="1.0.0", sha=SHA_A,
            snapshot_complete=True, official=True):
    return build_report(
        complete=True, official=official, suite_id="frozen-v1", suite_version=version, suite_sha256=sha,
        run_id="R2", mode=mode, replay_of=replay_of, snapshot_source_run_id=replay_of or "R2",
        started_at="2027-01-08T01:02:03Z", finished_at="2027-01-08T01:20:00Z", model="m", temperature=0,
        limits={"max_steps": 8}, items=items, baseline=baseline, snapshot_complete=snapshot_complete,
    )


BASE = _report(items=[_item("a", False, "wrong_answer"), _item("b", True), _item("c", False, "no_answer"),
                      _item("d", True)])
BASE = {**BASE, "run_id": "R1"}


def test_totals():
    r = _report()
    assert (r["n_total"], r["n_passed"], r["n_failed"]) == (4, 2, 2)
    assert r["success_rate"] == 0.5 and r["mean_value_score"] == 0.625
    assert r["failure_taxonomy"] == {k: {"extraction_miss": 1, "no_answer": 1}.get(k, 0) for k in FAILURE_TYPES}
    assert sum(r["failure_taxonomy"].values()) == r["n_failed"]


def test_compared_deltas():
    c = _report(baseline=BASE, mode="replay", replay_of="R1")["comparison"]
    assert c["status"] == "compared" and c["agent_delta_valid"] is True and c["invalid_reason"] is None
    assert c["success_rate_before"] == 0.5 and c["success_rate_after"] == 0.5 and c["success_rate_delta"] == 0.0
    assert c["newly_passed"] == ["a"] and c["newly_failed"] == ["b"]
    assert c["taxonomy_delta"] == {k: {"wrong_answer": -1, "extraction_miss": 1}.get(k, 0) for k in FAILURE_TYPES}


@pytest.mark.parametrize(
    "kwargs,status,reason",
    [
        ({"baseline": None}, "no_previous_run", None),
        ({"version": "1.0.1", "sha": SHA_B, "mode": "replay", "replay_of": "R1"}, "suite_version_mismatch",
         "suite_version_mismatch"),
        ({"sha": SHA_B, "mode": "replay", "replay_of": "R1"}, "suite_version_mismatch", "suite_hash_mismatch"),
        ({"mode": "live"}, "compared", "live_network"),
        ({"mode": "replay", "replay_of": "R0"}, "compared", "replay_baseline_mismatch"),
        ({"mode": "replay", "replay_of": "R0", "snapshot_complete": False}, "compared", "replay_baseline_mismatch"),
        ({"mode": "replay", "replay_of": "R1", "snapshot_complete": False}, "compared", "incomplete_snapshot"),
        ({"mode": "live", "snapshot_complete": True}, "compared", "live_network"),
    ],
)
def test_comparison_precedence_and_sentence(kwargs, status, reason):
    kwargs = {"baseline": BASE, **kwargs}
    r = _report(**kwargs)
    c = r["comparison"]
    assert (c["status"], c["invalid_reason"]) == (status, reason)
    assert c["agent_delta_valid"] is False
    assert reason in INVALID_REASONS
    md = render_markdown(r)
    expected = COMPARISON_SENTENCES[reason or "no_previous_run"]
    assert f"## 与上一次运行对比\n\n{expected}\n\n## 逐题结果" in md
    if status != "compared":
        assert c["success_rate_delta"] is None and c["newly_passed"] == [] and c["newly_failed"] == []
        assert c["taxonomy_delta"] == {k: None for k in FAILURE_TYPES}
    if kwargs.get("mode", "live") == "live":
        assert COMPARISON_SENTENCES["agent_delta_valid"] not in md


def test_markdown_layout():
    md = render_markdown(_report(official=False))
    assert md.startswith(
        "# 评测报告\n\n- 套件：frozen-v1 1.0.0\n- 运行：R2\n- 模式：live\n- 模型：m\n- 官方运行：否\n\n"
        f"{UNOFFICIAL_SENTENCE}\n\n## 成功率\n\n2/4（0.5）\n\n## 平均分\n\n0.625\n\n## 失败类型\n\n"
        "| 失败类型 | 题数 |\n| --- | ---: |\n| 没有可评分的最终答案（no_answer） | 1 |\n"
    )
    assert "| 页面已取到，输入字段没抽对（extraction_miss） | 1 |\n" in md
    assert md.endswith(
        "| 题号 | 通过 | 得分 | 失败类型 | 说明 |\n| --- | --- | --- | --- | --- |\n"
        "| a | 是 | 1.0 |  |  |\n"
        "| b | 否 | 0.5 | extraction_miss | 页面已取到，输入字段没抽对（extraction_miss） |\n"
        "| c | 否 | 0.0 | no_answer | 超出单题时间（timeout） |\n"
        "| d | 是 | 1.0 |  |  |\n"
    )
    assert UNOFFICIAL_SENTENCE not in render_markdown(_report(official=True))
    assert "- 官方运行：是" in render_markdown(_report(official=True))


def test_item_note():
    assert item_note(_item("x", True)) == ""
    assert item_note(_item("x", False, "wrong_answer", "final_field_mismatch")) == (
        "计算工具结果正确，最终字段不一致（final_field_mismatch）")
    assert item_note(_item("x", False, "wrong_answer")) == "其余答错或未走完规定工具（wrong_answer）"


def test_locked_wording_matches_requirements():
    req = (REPO / "docs" / "REQUIREMENTS.md").read_text(encoding="utf-8")
    section = req.split("### 7.4", 1)[1].split("## 8.", 1)[0]
    for heading in ("# 评测报告", "## 成功率", "## 平均分", "## 失败类型", "## 与上一次运行对比", "## 逐题结果",
                    "| 失败类型 | 题数 |\n| --- | ---: |", "| 题号 | 通过 | 得分 | 失败类型 | 说明 |"):
        assert heading in section
    assert f"`{UNOFFICIAL_SENTENCE}`" in section
    for ft, label in FAILURE_TYPE_LABELS.items():
        assert f"| {label}（{ft}） | {{count}} |" in section
    for code, label in DETAIL_LABELS.items():
        assert f"| `{code}` | {label} |" in section
    for key, sentence in COMPARISON_SENTENCES.items():
        assert f"| {sentence} |" in section, key


def test_mode_must_be_live_or_replay():
    with pytest.raises(ValueError):
        _report(mode="dry")
