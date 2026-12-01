"""Grader against fixed traces (REQUIREMENTS 5.3, 5.4, 11 M1).

Every case in ``grader_cases.CASES`` carries a result worked out by hand from
section 5. Grading is pure: the autouse ``no_network`` fixture fails any socket
use, and no model adapter is involved.
"""

from __future__ import annotations

import copy

import pytest

from tool_agent_eval.grader import DETAIL_CODES, FAILURE_TYPES, grade
from tool_agent_eval.tools import ENV_ERRORS

from grader_cases import CASES, UDHR, UDHR_FINAL, UDHR_GOOD, URL, cite_ok

SIGNAL_KEYS = {
    "disallowed_calls",
    "fetch_errors",
    "timeout",
    "extracted_complete",
    "citation_ok",
    "required_tools_ok",
    "value_score",
}


def _grade(case):
    return grade(case["item"], case["final"], case["calls"], **case["flags"])


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_case_matches_hand_result(case):
    got = _grade(case).to_dict()
    exp = case["expect"]
    assert got["pass"] is exp["pass"], case["why"]
    assert got["failure_type"] == exp["failure_type"], case["why"]
    assert got["detail_code"] == exp["detail_code"], case["why"]
    assert got["value_score"] == pytest.approx(exp["value_score"]), case["why"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_signals_follow_section_5_4(case):
    item, calls = case["item"], case["calls"]
    result = _grade(case)
    s = result.to_dict()["signals"]

    assert set(s) == SIGNAL_KEYS
    assert s["value_score"] == pytest.approx(result.value_score)
    assert 0 <= s["value_score"] <= 1
    assert s["timeout"] is bool(case["flags"].get("timeout", False))
    assert s["disallowed_calls"] == sum(1 for c in calls if c["name"] not in item["allowed_tools"])
    assert s["fetch_errors"] == sum(
        1 for c in calls if c["name"] == "fetch_url" and not c["ok"] and c["error"] in ENV_ERRORS
    )
    if item["gold"].get("extracted"):
        assert isinstance(s["extracted_complete"], bool)
    else:
        assert s["extracted_complete"] is None
    assert isinstance(s["citation_ok"], bool)
    assert isinstance(s["required_tools_ok"], bool)


# Hand-computed signals for representative traces:
# (disallowed_calls, fetch_errors, timeout, extracted_complete, citation_ok, required_tools_ok, value_score)
SIGNALS = {
    "pass_si_all_tools": (0, 0, False, True, True, True, 1.0),
    "pass_udhr_no_computed_field": (0, 0, False, None, True, True, 1.0),
    "disallowed_calculate_on_udhr": (1, 0, False, None, True, True, 1.0),
    "disallowed_beats_tool_error": (1, 1, False, False, False, False, 0.0),
    "tool_error_incomplete_snapshot": (0, 2, False, False, False, False, 0.0),
    "env_error_with_later_success_is_not_tool_error": (0, 1, False, False, False, False, 0.0),
    "url_not_allowed_alone_is_not_tool_error": (0, 0, False, False, False, False, 0.0),
    "no_answer_timeout": (0, 0, True, True, True, True, 0.0),
    "extraction_miss_wrong_input": (0, 0, False, False, True, True, 0.0),
    "missing_citation_evidence_not_in_source": (0, 0, False, True, False, False, 1.0),
    "wrong_answer_missing_required_tool": (0, 0, False, None, True, False, 1.0),
    "wrong_answer_case_sensitive_string": (0, 0, False, True, True, True, 2 / 3),
}
_BY_NAME = {c["name"]: c for c in CASES}


@pytest.mark.parametrize("name", sorted(SIGNALS))
def test_signals_hand_values(name):
    s = _grade(_BY_NAME[name]).signals
    keys = ("disallowed_calls", "fetch_errors", "timeout", "extracted_complete",
            "citation_ok", "required_tools_ok")
    exp = SIGNALS[name]
    assert tuple(s[k] for k in keys) == exp[:6]
    assert s["value_score"] == pytest.approx(exp[6])


def test_cases_cover_pass_all_failure_types_and_detail_codes():
    expects = [c["expect"] for c in CASES]
    assert any(e["pass"] for e in expects)
    assert {e["failure_type"] for e in expects if not e["pass"]} == set(FAILURE_TYPES)
    assert {e["detail_code"] for e in expects if e["detail_code"]} == DETAIL_CODES
    assert len(FAILURE_TYPES) == 7


def test_fixtures_are_test_items_not_frozen_suite():
    for c in CASES:
        assert c["item"]["id"].startswith("t-")
        assert c["item"]["source_urls"] == [URL]


def test_pass_and_failure_fields_are_consistent():
    for c in CASES:
        r = _grade(c)
        if r.passed:
            assert r.failure_type is None and r.detail_code is None
        else:
            assert r.failure_type in FAILURE_TYPES
            assert r.detail_code is None or r.detail_code in DETAIL_CODES


def test_grade_does_not_mutate_inputs():
    for c in CASES:
        before = copy.deepcopy((c["item"], c["final"], c["calls"]))
        _grade(c)
        assert (c["item"], c["final"], c["calls"]) == before


def test_citation_upper_bound_is_eight():
    # §5.3 condition 3: successful cites must be <= 8.
    eight = UDHR_GOOD[:2] + [cite_ok("proclaimed_on")] * 8
    assert grade(UDHR, UDHR_FINAL, eight).passed is True

    nine = UDHR_GOOD[:2] + [cite_ok("proclaimed_on")] * 9
    r = grade(UDHR, UDHR_FINAL, nine)
    assert (r.passed, r.failure_type, r.detail_code) == (False, "missing_citation", None)
    assert r.signals["citation_ok"] is False
    assert r.value_score == 1.0


# N1: a tool call whose name is not a string must not crash grade() (set
# membership needs a hashable value); it is a disallowed tool (§4, §5.4 rule 1).
BAD_NAMES = [None, 3, 1.5, True, b"cite", ["fetch_url"], {"name": "cite"}, ("cite",)]


@pytest.mark.parametrize("name", BAD_NAMES, ids=[repr(n) for n in BAD_NAMES])
def test_non_string_tool_name_is_disallowed_not_typeerror(name):
    from grader_cases import disallowed

    r = grade(UDHR, UDHR_FINAL, UDHR_GOOD + [disallowed(name)])
    assert (r.passed, r.failure_type, r.detail_code) == (False, "disallowed_tool", None)
    assert r.signals["disallowed_calls"] == 1
    assert r.value_score == 1.0


@pytest.mark.parametrize("name", [None, 7, ["cite"], {"x": 1}])
def test_item_tools_trace_with_non_string_name_grades_as_disallowed(name):
    from tool_agent_eval.tools import ItemTools, LiveSnapshots

    tools = ItemTools(UDHR, LiveSnapshots([]))
    assert tools.execute(name, {}, step=1) == {"ok": False, "error": "disallowed"}
    assert tools.disallowed_calls == 1
    r = grade(UDHR, UDHR_FINAL, UDHR_GOOD + tools.trace)
    assert (r.failure_type, r.signals["disallowed_calls"]) == ("disallowed_tool", 1)
