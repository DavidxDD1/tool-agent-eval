"""Summary, comparison and the two report files (REQUIREMENTS §7.3, §7.4).

Pure functions: nothing here touches the network or calls a model. The runner
collects per-item results, then calls :func:`build_report` and
:func:`render_markdown`.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Mapping, Sequence

from .grader import FAILURE_TYPES

# Keys every report item carries (§7.3).
ITEM_KEYS = (
    "id",
    "pass",
    "value_score",
    "failure_type",
    "detail_code",
    "signals",
    "final_fields",
    "citations",
    "tool_calls",
    "content_hashes",
    "adapter_retries",
)

INVALID_REASONS = (
    None,
    "live_network",
    "replay_baseline_mismatch",
    "incomplete_snapshot",
    "suite_version_mismatch",
    "suite_hash_mismatch",
)

# §7.4 locked wording. Do not edit without editing REQUIREMENTS §7.4 first.
TITLE = "# 评测报告"
UNOFFICIAL_SENTENCE = "非官方运行，不能写入迭代记录。"
FAILURE_TYPE_LABELS = {
    "no_answer": "没有可评分的最终答案",
    "tool_error": "公开页面或 API 没有取到",
    "disallowed_tool": "调用了本题不允许的工具",
    "extraction_miss": "页面已取到，输入字段没抽对",
    "calculation_error": "输入抽对了，计算结果不对",
    "missing_citation": "答案值通过，引用不成立",
    "wrong_answer": "其余答错或未走完规定工具",
}
DETAIL_LABELS = {
    "timeout": "超出单题时间",
    "fetch_failed": "抓取失败",
    "incomplete_snapshot": "回放快照缺少该 URL 或哈希不一致",
    "schema_invalid": "最终答案结构不合法",
    "no_calculate_call": "没有成功的计算",
    "bad_calculate_result": "计算工具的结果与标准值不同",
    "evidence_not_in_source": "引用证据不在已抓取文本中",
    "missing_required_tool": "缺少规定工具的成功调用",
    "final_field_mismatch": "计算工具结果正确，最终字段不一致",
}
COMPARISON_SENTENCES = {
    "no_previous_run": "没有上一次官方运行。",
    "agent_delta_valid": "这次对比可以归因于智能体改动：套件版本相同，并且本次抓取回放了基线快照。",
    "live_network": "这次对比不能归因于智能体改动，因为本次是 live 抓取。",
    "replay_baseline_mismatch": "这次回放的不是对比基线那一次运行，不把分数差归因于智能体。",
    "suite_version_mismatch": "套件版本不同，不计算成功率差值。",
    "suite_hash_mismatch": "套件版本号相同但文件内容已变，不计算成功率差值。",
    "incomplete_snapshot": "回放快照不完整，不把分数差归因于智能体。",
}

assert tuple(FAILURE_TYPE_LABELS) == FAILURE_TYPES


# --------------------------------------------------------------------------
# Totals
# --------------------------------------------------------------------------


def _rate(n_passed: int, n_total: int) -> Fraction:
    return Fraction(n_passed, n_total) if n_total else Fraction(0)


def totals(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``n_total`` … ``failure_taxonomy`` for the graded items."""
    n_total = len(items)
    n_passed = sum(1 for it in items if it["pass"])
    taxonomy = {k: 0 for k in FAILURE_TYPES}
    for it in items:
        if not it["pass"]:
            taxonomy[it["failure_type"]] += 1
    mean = sum((Fraction(it["value_score"]) for it in items), Fraction(0)) / n_total if n_total else Fraction(0)
    return {
        "n_total": n_total,
        "n_passed": n_passed,
        "n_failed": n_total - n_passed,
        "success_rate": float(_rate(n_passed, n_total)),
        "mean_value_score": float(mean),
        "failure_taxonomy": taxonomy,
    }


# --------------------------------------------------------------------------
# Comparison (§7.3)
# --------------------------------------------------------------------------


def no_previous_run(success_rate_after: float) -> dict[str, Any]:
    return {
        "status": "no_previous_run",
        "baseline_run_id": None,
        "baseline_suite_version": None,
        "baseline_suite_sha256": None,
        "suite_version_match": None,
        "agent_delta_valid": False,
        "invalid_reason": None,
        "success_rate_before": None,
        "success_rate_after": success_rate_after,
        "success_rate_delta": None,
        "newly_passed": [],
        "newly_failed": [],
        "taxonomy_delta": {k: None for k in FAILURE_TYPES},
    }


def compare(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any] | None,
    *,
    snapshot_complete: bool,
) -> dict[str, Any]:
    """The ``comparison`` object for ``current`` (a report without it).

    ``snapshot_complete`` is the runner's verdict on the replay snapshot
    conditions of §7.3 (source run found, exactly one manifest record for
    every ``source_urls`` entry of the suite, no ``snapshot_missing`` /
    ``snapshot_mismatch``). It is ignored for live runs.
    """
    if baseline is None:
        return no_previous_run(current["success_rate"])

    version_match = baseline.get("suite_version") == current["suite_version"]
    hash_match = baseline.get("suite_sha256") == current["suite_sha256"]
    same_suite = version_match and hash_match

    if not version_match:
        reason: str | None = "suite_version_mismatch"
    elif not hash_match:
        reason = "suite_hash_mismatch"
    elif current["mode"] == "live":
        reason = "live_network"
    elif current["replay_of"] != baseline.get("run_id"):
        reason = "replay_baseline_mismatch"
    elif not snapshot_complete:
        reason = "incomplete_snapshot"
    else:
        reason = None

    before = baseline.get("success_rate")
    comparison: dict[str, Any] = {
        "status": "compared" if same_suite else "suite_version_mismatch",
        "baseline_run_id": baseline.get("run_id"),
        "baseline_suite_version": baseline.get("suite_version"),
        "baseline_suite_sha256": baseline.get("suite_sha256"),
        "suite_version_match": version_match,
        "agent_delta_valid": reason is None,
        "invalid_reason": reason,
        "success_rate_before": before,
        "success_rate_after": current["success_rate"],
        "success_rate_delta": None,
        "newly_passed": [],
        "newly_failed": [],
        "taxonomy_delta": {k: None for k in FAILURE_TYPES},
    }
    if not same_suite:
        return comparison

    delta = _rate(current["n_passed"], current["n_total"]) - _rate(baseline["n_passed"], baseline["n_total"])
    comparison["success_rate_delta"] = float(delta)
    base_pass = {it["id"]: bool(it.get("pass")) for it in baseline.get("items", [])}
    for it in current["items"]:
        if it["id"] not in base_pass:
            continue
        if it["pass"] and not base_pass[it["id"]]:
            comparison["newly_passed"].append(it["id"])
        elif not it["pass"] and base_pass[it["id"]]:
            comparison["newly_failed"].append(it["id"])
    base_tax = baseline.get("failure_taxonomy") or {}
    comparison["taxonomy_delta"] = {
        k: current["failure_taxonomy"][k] - int(base_tax.get(k, 0)) for k in FAILURE_TYPES
    }
    return comparison


# --------------------------------------------------------------------------
# report.json
# --------------------------------------------------------------------------


def build_report(
    *,
    complete: bool,
    official: bool,
    suite_id: str,
    suite_version: str,
    suite_sha256: str,
    run_id: str,
    mode: str,
    replay_of: str | None,
    snapshot_source_run_id: str,
    started_at: str,
    finished_at: str,
    model: str,
    temperature: int,
    limits: Mapping[str, int],
    items: Sequence[Mapping[str, Any]],
    baseline: Mapping[str, Any] | None,
    snapshot_complete: bool,
) -> dict[str, Any]:
    if mode not in ("live", "replay"):
        raise ValueError(f"mode must be live or replay, not {mode!r}")
    report: dict[str, Any] = {
        "complete": complete,
        "official": official,
        "suite_id": suite_id,
        "suite_version": suite_version,
        "suite_sha256": suite_sha256,
        "run_id": run_id,
        "mode": mode,
        "replay_of": replay_of,
        "snapshot_source_run_id": snapshot_source_run_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "model": model,
        "temperature": temperature,
        "limits": dict(limits),
        **totals(items),
        "comparison": None,
        "items": [{k: it[k] for k in ITEM_KEYS} for it in items],
    }
    report["comparison"] = compare(report, baseline, snapshot_complete=snapshot_complete)
    return report


# --------------------------------------------------------------------------
# report.md (§7.4)
# --------------------------------------------------------------------------


def _num(x: Any) -> str:
    return "" if x is None else str(x)


def comparison_sentence(comparison: Mapping[str, Any]) -> str:
    if comparison["status"] == "no_previous_run":
        return COMPARISON_SENTENCES["no_previous_run"]
    if comparison["agent_delta_valid"]:
        return COMPARISON_SENTENCES["agent_delta_valid"]
    return COMPARISON_SENTENCES[comparison["invalid_reason"]]


def item_note(item: Mapping[str, Any]) -> str:
    """The 说明 column: empty for a pass, else 中文（code）."""
    if item["pass"]:
        return ""
    code = item["detail_code"]
    if code is not None:
        return f"{DETAIL_LABELS[code]}（{code}）"
    ft = item["failure_type"]
    return f"{FAILURE_TYPE_LABELS[ft]}（{ft}）"


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        TITLE,
        "",
        f"- 套件：{report['suite_id']} {report['suite_version']}",
        f"- 运行：{report['run_id']}",
        f"- 模式：{report['mode']}",
        f"- 模型：{report['model']}",
        f"- 官方运行：{'是' if report['official'] else '否'}",
        "",
    ]
    if not report["official"]:
        lines += [UNOFFICIAL_SENTENCE, ""]
    lines += [
        "## 成功率",
        "",
        f"{report['n_passed']}/{report['n_total']}（{_num(report['success_rate'])}）",
        "",
        "## 平均分",
        "",
        _num(report["mean_value_score"]),
        "",
        "## 失败类型",
        "",
        "| 失败类型 | 题数 |",
        "| --- | ---: |",
    ]
    for ft in FAILURE_TYPES:
        lines.append(f"| {FAILURE_TYPE_LABELS[ft]}（{ft}） | {report['failure_taxonomy'][ft]} |")
    lines += [
        "",
        "## 与上一次运行对比",
        "",
        comparison_sentence(report["comparison"]),
        "",
        "## 逐题结果",
        "",
        "| 题号 | 通过 | 得分 | 失败类型 | 说明 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for it in report["items"]:
        lines.append(
            f"| {it['id']} | {'是' if it['pass'] else '否'} | {_num(it['value_score'])} "
            f"| {it['failure_type'] or ''} | {item_note(it)} |"
        )
    return "\n".join(lines) + "\n"
