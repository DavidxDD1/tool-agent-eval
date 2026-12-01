"""Pure grader: pass conditions (REQUIREMENTS §5.3), failure order (§5.4),
``value_score`` (EVAL_SPEC §3).

Inputs are the suite item, the final fields, the tool trace and the timeout /
invalid-final signals. No network, no model, no page bodies beyond what the
trace already carries.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any, Mapping, Sequence

from .decimals import exact, parse_decimal
from .tools import ENV_ERRORS, MAX_CITATIONS, SNAPSHOT_ERRORS

FAILURE_TYPES = (
    "no_answer",
    "tool_error",
    "disallowed_tool",
    "extraction_miss",
    "calculation_error",
    "missing_citation",
    "wrong_answer",
)
DETAIL_CODES = frozenset(
    {
        "timeout",
        "fetch_failed",
        "incomplete_snapshot",
        "schema_invalid",
        "no_calculate_call",
        "bad_calculate_result",
        "evidence_not_in_source",
        "missing_required_tool",
        "final_field_mismatch",
    }
)


@dataclass
class GradeResult:
    passed: bool
    value_score: float
    failure_type: str | None
    detail_code: str | None
    signals: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pass": self.passed,
            "value_score": self.value_score,
            "failure_type": self.failure_type,
            "detail_code": self.detail_code,
            "signals": dict(self.signals),
        }


# --------------------------------------------------------------------------
# Value comparison (EVAL_SPEC §3)
# --------------------------------------------------------------------------


def _norm_string(s: str, case_sensitive: bool) -> str:
    s = " ".join(unicodedata.normalize("NFKC", s).split())
    return s if case_sensitive else s.casefold()


def strings_equal(a: str, b: str, case_sensitive: bool = True) -> bool:
    return _norm_string(a, case_sensitive) == _norm_string(b, case_sensitive)


def _number(text: Any, ftype: str) -> Fraction | None:
    d = parse_decimal(text)
    if d is None:
        return None
    v = exact(d)
    if ftype == "integer" and v.denominator != 1:
        return None
    return v


def _param(value: Any) -> Fraction:
    d = parse_decimal(value) if isinstance(value, str) else None
    if d is None:
        raise ValueError(f"tolerance must be a decimal string, got {value!r}")
    return exact(d)


def _values_equal(ftype: str, actual: Any, expected: str, case_sensitive: bool) -> bool:
    if not isinstance(actual, str):
        return False
    if ftype == "string":
        return strings_equal(actual, expected, case_sensitive)
    a, e = _number(actual, ftype), _number(expected, ftype)
    return a is not None and e is not None and a == e


def _within_tolerance(ftype: str, actual: Any, expected: str, absolute: Any, relative: Any) -> bool:
    if ftype not in ("integer", "number"):
        return False
    a, e = _number(actual, ftype), _number(expected, ftype)
    if a is None or e is None:
        return False
    return abs(a - e) <= _param(absolute) + _param(relative) * abs(e)


class _Item:
    """Read-only view of the grading-relevant parts of a suite item."""

    def __init__(self, item: Mapping[str, Any]):
        self.raw = item
        self.fields = {f["name"]: f for f in item["answer_fields"]}
        self.computed = [f["name"] for f in item["answer_fields"] if f.get("computed", False) is True]
        self.gold_answer: Mapping[str, str] = item["gold"]["answer"]
        self.gold_extracted: Mapping[str, str] | None = item["gold"].get("extracted")
        self.scoring: Mapping[str, Any] = item["scoring"]
        self.method: str = self.scoring["method"]
        self.case_sensitive: bool = self.scoring.get("case_sensitive", True)
        self.allowed_tools = set(item["allowed_tools"])
        self.require_tools = list(item["require_tools"])
        self.min_citations: int = item.get("min_citations", 1)
        self.checks = {c["field"]: c for c in self.scoring.get("checks", [])}

    def tool_allowed(self, name: Any) -> bool:
        """A non-string name (``None``, a number, a list, a dict ...) is never
        an allowed tool; checking it must not hit set hashing."""
        return isinstance(name, str) and name in self.allowed_tools

    def field_matches(self, name: str, actual: Any) -> bool:
        """Whether ``actual`` passes this item's scoring comparison for ``name``."""
        ftype = self.fields[name]["type"]
        expected = self.gold_answer[name]
        if self.method in ("exact_match", "field_set"):
            return _values_equal(ftype, actual, expected, self.case_sensitive)
        if self.method == "numeric_tolerance":
            return _within_tolerance(
                ftype, actual, expected,
                self.scoring.get("absolute", "0"), self.scoring.get("relative", "0"),
            )
        if self.method == "rubric_checklist":
            check = self.checks[name]
            return self._check_passes(check, actual)
        raise ValueError(f"unknown scoring method {self.method!r}")

    def _check_passes(self, check: Mapping[str, Any], actual: Any) -> bool:
        ftype = self.fields[check["field"]]["type"]
        expected = self.gold_answer[check["field"]]
        if check["op"] == "eq":
            return _values_equal(ftype, actual, expected, self.case_sensitive)
        if check["op"] == "numeric_tolerance":
            return _within_tolerance(
                ftype, actual, expected, check.get("absolute", "0"), check.get("relative", "0")
            )
        raise ValueError(f"unknown check op {check['op']!r}")

    def value_score(self, final: Mapping[str, Any] | None) -> Fraction:
        if final is None:
            return Fraction(0)
        if self.method == "rubric_checklist":
            checks = self.scoring["checks"]
            passed = sum(self._check_passes(c, final.get(c["field"])) for c in checks)
            return Fraction(passed, len(checks))
        names = list(self.fields)
        matched = sum(self.field_matches(n, final.get(n)) for n in names)
        if self.method == "exact_match":
            return Fraction(1 if matched == len(names) else 0)
        return Fraction(matched, len(names))

    def pass_threshold(self) -> Fraction:
        t = self.scoring["pass_threshold"]
        if isinstance(t, bool) or not isinstance(t, (int, float, str, Decimal)):
            raise ValueError(f"bad pass_threshold {t!r}")
        return Fraction(Decimal(str(t)))

    def final_is_valid(self, final: Any) -> bool:
        return (
            isinstance(final, Mapping)
            and set(final) == set(self.fields)
            and all(isinstance(v, str) for v in final.values())
        )


# --------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------


def _ok_calls(calls: Sequence[Mapping[str, Any]], name: str) -> list[Mapping[str, Any]]:
    return [c for c in calls if c.get("name") == name and c.get("ok") is True]


def _extracted_complete(item: _Item, calls: Sequence[Mapping[str, Any]]) -> bool | None:
    if not item.gold_extracted:
        return None
    extracted = [
        f
        for c in _ok_calls(calls, "extract_fields")
        for f in (c.get("output") or {}).get("fields", [])
    ]

    def found(gold_value: str) -> bool:
        for f in extracted:
            value = f.get("value")
            if not isinstance(value, str):
                continue
            if f.get("type") == "string":
                if strings_equal(value, gold_value, item.case_sensitive):
                    return True
            else:
                a, e = parse_decimal(value), parse_decimal(gold_value)
                if a is not None and e is not None and exact(a) == exact(e):
                    return True
        return False

    return all(found(v) for v in item.gold_extracted.values())


def grade(
    item: Mapping[str, Any],
    final_fields: Mapping[str, Any] | None,
    tool_calls: Sequence[Mapping[str, Any]],
    *,
    timeout: bool = False,
    invalid_final_submitted: bool = False,
) -> GradeResult:
    """Grade one item.

    ``final_fields`` is the ``fields`` object of the last ``final`` message (or
    ``None``). ``tool_calls`` entries carry ``name``, ``ok``, ``error`` and the
    tool ``output`` (``fields`` for ``extract_fields``, ``result`` for
    ``calculate``). ``timeout`` is true when the item ended at the 120 s limit;
    ``invalid_final_submitted`` is true when the model ever sent a ``final``
    that failed structural validation.
    """
    it = _Item(item)

    final = final_fields if it.final_is_valid(final_fields) else None
    if final_fields is not None and final is None:
        invalid_final_submitted = True

    score = it.value_score(final)
    threshold = it.pass_threshold()
    score_ok = score >= threshold

    disallowed_calls = sum(1 for c in tool_calls if not it.tool_allowed(c.get("name")))
    fetch_calls = [c for c in tool_calls if c.get("name") == "fetch_url"]
    env_errors = [c.get("error") for c in fetch_calls if c.get("ok") is not True and c.get("error") in ENV_ERRORS]
    any_fetch_ok = any(c.get("ok") is True for c in fetch_calls)

    cite_calls = [c for c in tool_calls if c.get("name") == "cite"]
    n_cites = sum(1 for c in cite_calls if c.get("ok") is True)
    citation_ok = it.min_citations <= n_cites <= MAX_CITATIONS
    cite_evidence_rejected = any(c.get("error") == "evidence_rejected" for c in cite_calls)

    required_tools_ok = all(_ok_calls(tool_calls, t) for t in it.require_tools)
    extracted_complete = _extracted_complete(it, tool_calls)

    calc_results = [
        (c.get("output") or {}).get("result") for c in _ok_calls(tool_calls, "calculate")
    ]
    calc_results = [r for r in calc_results if isinstance(r, str)]

    def calc_equals_final(name: str) -> bool:
        a = parse_decimal(final.get(name)) if final else None
        if a is None:
            return False
        return any(
            (d := parse_decimal(r)) is not None and exact(d) == exact(a) for r in calc_results
        )

    computed_ok = all(calc_equals_final(n) for n in it.computed)

    signals = {
        "disallowed_calls": disallowed_calls,
        "fetch_errors": len(env_errors),
        "timeout": bool(timeout),
        "extracted_complete": extracted_complete,
        "citation_ok": citation_ok,
        "required_tools_ok": required_tools_ok,
        "value_score": float(score),
    }

    passed = (
        final is not None
        and score_ok
        and citation_ok
        and required_tools_ok
        and disallowed_calls == 0
        and computed_ok
    )
    if passed:
        return GradeResult(True, float(score), None, None, signals)

    failure_type, detail = _classify(
        it,
        final=final,
        score_ok=score_ok,
        disallowed_calls=disallowed_calls,
        env_errors=env_errors,
        any_fetch_ok=any_fetch_ok,
        timeout=timeout,
        invalid_final_submitted=invalid_final_submitted,
        extracted_complete=extracted_complete,
        calc_results=calc_results,
        citation_ok=citation_ok,
        cite_evidence_rejected=cite_evidence_rejected,
        required_tools_ok=required_tools_ok,
    )
    assert failure_type in FAILURE_TYPES and (detail is None or detail in DETAIL_CODES)
    return GradeResult(False, float(score), failure_type, detail, signals)


def _classify(
    it: _Item,
    *,
    final: Mapping[str, str] | None,
    score_ok: bool,
    disallowed_calls: int,
    env_errors: list[str],
    any_fetch_ok: bool,
    timeout: bool,
    invalid_final_submitted: bool,
    extracted_complete: bool | None,
    calc_results: list[str],
    citation_ok: bool,
    cite_evidence_rejected: bool,
    required_tools_ok: bool,
) -> tuple[str, str | None]:
    """§5.4: first matching rule wins."""
    # 1
    if disallowed_calls > 0:
        return "disallowed_tool", None
    # 2
    if env_errors and not any_fetch_ok:
        if any(e in SNAPSHOT_ERRORS for e in env_errors):
            return "tool_error", "incomplete_snapshot"
        return "tool_error", "fetch_failed"
    # 3
    if final is None:
        if timeout:
            return "no_answer", "timeout"
        if invalid_final_submitted:
            return "no_answer", "schema_invalid"
        return "no_answer", None
    # 4
    if it.gold_extracted and extracted_complete is False and not score_ok:
        return "extraction_miss", None

    # Computed fields whose final value fails the scoring comparison, and
    # whether some successful calculate result passes it for each of them.
    unequal = [n for n in it.computed if not it.field_matches(n, final[n])]
    calc_hits_gold = {n: any(it.field_matches(n, r) for r in calc_results) for n in unequal}

    # 5
    if "calculate" in it.require_tools and extracted_complete is True and unequal:
        if not all(calc_hits_gold.values()):
            return "calculation_error", ("no_calculate_call" if not calc_results else "bad_calculate_result")
    # 6
    if score_ok and not citation_ok:
        return "missing_citation", ("evidence_not_in_source" if cite_evidence_rejected else None)
    # 7
    if unequal and all(calc_hits_gold.values()):
        return "wrong_answer", "final_field_mismatch"
    if not required_tools_ok:
        return "wrong_answer", "missing_required_tool"
    return "wrong_answer", None
