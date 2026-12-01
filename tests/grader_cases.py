"""Fixed-trace grader fixtures (REQUIREMENTS 5.3, 5.4, 11 M1).

Item shapes are trimmed from the EVAL_SPEC examples, with ``t-`` ids and
``example.invalid`` URLs. These are test fixtures, not the frozen suite, and
EVAL_SPEC.md itself is never loaded. Each case lists the expected result that
was worked out by hand from section 5 (see the ``why`` text).
"""

from __future__ import annotations

URL = "https://example.invalid/page"

# --- items ---------------------------------------------------------------------

SI = {  # exact_match, one computed field, gold.extracted present
    "id": "t-si-light-2s",
    "question": "q",
    "source_urls": [URL],
    "allowed_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "answer_fields": [
        {"name": "c_m_per_s", "type": "integer", "description": "c"},
        {"name": "distance_2s_m", "type": "integer", "computed": True, "description": "d"},
    ],
    "gold": {
        "extracted": {"c_m_per_s": "299792458"},
        "answer": {"c_m_per_s": "299792458", "distance_2s_m": "599584916"},
    },
    "scoring": {"method": "exact_match", "pass_threshold": 1},
    "require_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "min_citations": 1,
}

UDHR = {  # field_set, no computed field, no calculate allowed
    "id": "t-udhr-articles",
    "question": "q",
    "source_urls": [URL],
    "allowed_tools": ["fetch_url", "extract_fields", "cite"],
    "answer_fields": [
        {"name": "article_count", "type": "integer", "computed": False, "description": "n"},
        {"name": "proclaimed_on", "type": "string", "description": "d"},
    ],
    "gold": {"answer": {"article_count": "30", "proclaimed_on": "10 December 1948"}},
    "scoring": {"method": "field_set", "pass_threshold": 1, "case_sensitive": True},
    "require_tools": ["fetch_url", "extract_fields", "cite"],
}

EARTH = {  # numeric_tolerance absolute 0.001
    "id": "t-earth-diameter",
    "question": "q",
    "source_urls": [URL],
    "allowed_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "answer_fields": [
        {"name": "equatorial_diameter_km", "type": "number", "computed": True, "description": "d"},
    ],
    "gold": {
        "extracted": {"equatorial_radius_km": "6378.137"},
        "answer": {"equatorial_diameter_km": "12756.274"},
    },
    "scoring": {"method": "numeric_tolerance", "pass_threshold": 1, "absolute": "0.001", "relative": "0"},
    "require_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "min_citations": 1,
}

NOBEL = {  # rubric_checklist over three fields
    "id": "t-nobel-1921",
    "question": "q",
    "source_urls": [URL],
    "allowed_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "answer_fields": [
        {"name": "laureate", "type": "string", "description": "l"},
        {"name": "date_awarded", "type": "string", "description": "d"},
        {"name": "half_prize_sek", "type": "number", "computed": True, "description": "h"},
    ],
    "gold": {
        "extracted": {"prize_amount_sek": "121573"},
        "answer": {"laureate": "Albert Einstein", "date_awarded": "1922-11-09", "half_prize_sek": "60786.5"},
    },
    "scoring": {
        "method": "rubric_checklist",
        "pass_threshold": 1,
        "case_sensitive": True,
        "checks": [
            {"id": "laureate_name", "field": "laureate", "op": "eq"},
            {"id": "awarded_on", "field": "date_awarded", "op": "eq"},
            {"id": "half_amount", "field": "half_prize_sek", "op": "numeric_tolerance", "absolute": "0", "relative": "0"},
        ],
    },
    "require_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
}

# --- trace builders ------------------------------------------------------------


def fetch_ok():
    return {"name": "fetch_url", "ok": True, "error": None, "output": {"ok": True, "source_id": "s1"}}


def fetch_err(error):
    return {"name": "fetch_url", "ok": False, "error": error, "output": {"ok": False, "error": error}}


def extract_ok(*fields):
    out = [{"name": n, "type": t, "value": v} for n, t, v in fields]
    return {"name": "extract_fields", "ok": True, "error": None, "output": {"ok": True, "source_id": "s1", "fields": out}}


def extract_err(error="evidence_rejected"):
    return {"name": "extract_fields", "ok": False, "error": error, "output": {"ok": False, "error": error}}


def calc_ok(result):
    return {"name": "calculate", "ok": True, "error": None, "output": {"ok": True, "result": result}}


def cite_ok(field):
    return {"name": "cite", "ok": True, "error": None, "output": {"ok": True, "url": URL, "field": field, "evidence": "e"}}


def cite_err(error):
    return {"name": "cite", "ok": False, "error": error, "output": {"ok": False, "error": error}}


def disallowed(name):
    return {"name": name, "ok": False, "error": "disallowed", "output": {"ok": False, "error": "disallowed"}}


SI_FINAL = {"c_m_per_s": "299792458", "distance_2s_m": "599584916"}
SI_EXTRACT = extract_ok(("c_m_per_s", "integer", "299792458"))
SI_GOOD = [fetch_ok(), SI_EXTRACT, calc_ok("599584916"), cite_ok("c_m_per_s")]

UDHR_FINAL = {"article_count": "30", "proclaimed_on": "10 December 1948"}
UDHR_GOOD = [
    fetch_ok(),
    extract_ok(("article_count", "integer", "30"), ("proclaimed_on", "string", "10 December 1948")),
    cite_ok("proclaimed_on"),
]

EARTH_GOOD = [fetch_ok(), extract_ok(("equatorial_radius_km", "number", "6378.137")), calc_ok("12756.274"), cite_ok("equatorial_diameter_km")]

NOBEL_FINAL = {"laureate": "Albert Einstein", "date_awarded": "1922-11-09", "half_prize_sek": "60786.50"}
NOBEL_GOOD = [
    fetch_ok(),
    extract_ok(("laureate", "string", "Albert Einstein"), ("date_awarded", "string", "1922-11-09"), ("prize_amount_sek", "integer", "121573")),
    calc_ok("60786.5"),
    cite_ok("laureate"),
]


def case(name, item, final, calls, expect, why, **flags):
    return {"name": name, "item": item, "final": final, "calls": calls, "expect": expect, "why": why, "flags": flags}


def ok(score=1.0):
    return {"pass": True, "failure_type": None, "detail_code": None, "value_score": score}


def fail(failure_type, detail_code, score):
    return {"pass": False, "failure_type": failure_type, "detail_code": detail_code, "value_score": score}


# --- cases ---------------------------------------------------------------------

CASES = [
    # ---- pass -------------------------------------------------------------
    case("pass_si_all_tools", SI, SI_FINAL, SI_GOOD, ok(),
         "valid final, score 1, 1 citation, all required tools ok, no disallowed, computed field equals calc result"),
    case("pass_udhr_no_computed_field", UDHR, UDHR_FINAL, UDHR_GOOD, ok(),
         "no computed field so condition 6 holds; integer article_count is not computed"),
    case("pass_earth_within_tolerance", EARTH, {"equatorial_diameter_km": "12756.2745"}, EARTH_GOOD[:2] + [calc_ok("12756.2745"), cite_ok("equatorial_diameter_km")], ok(),
         "|12756.2745-12756.274| = 0.0005 <= 0.001; computed final equals a calc result"),
    case("pass_nobel_rubric_trailing_zero", NOBEL, NOBEL_FINAL, NOBEL_GOOD, ok(),
         "60786.50 == 60786.5 decimally; three checks pass"),

    # ---- 1 disallowed_tool -------------------------------------------------
    case("disallowed_calculate_on_udhr", UDHR, UDHR_FINAL, UDHR_GOOD + [disallowed("calculate")], fail("disallowed_tool", None, 1.0),
         "step 1: disallowed_calls = 1 wins even though everything else passes"),
    case("disallowed_beats_tool_error", SI, None, [disallowed("search"), fetch_err("timeout")], fail("disallowed_tool", None, 0.0),
         "step 1 before step 2"),

    # ---- 2 tool_error -----------------------------------------------------------
    case("tool_error_fetch_failed", SI, None, [fetch_err("http_status")], fail("tool_error", "fetch_failed", 0.0),
         "environment failure, no successful fetch, no snapshot error"),
    case("tool_error_network_error_is_fetch_failed", SI, SI_FINAL, [fetch_err("network_error"), calc_ok("599584916")], fail("tool_error", "fetch_failed", 1.0),
         "step 2 precedes everything after it even with a final; network_error uses fetch_failed"),
    case("tool_error_incomplete_snapshot", SI, None, [fetch_err("timeout"), fetch_err("snapshot_mismatch")], fail("tool_error", "incomplete_snapshot", 0.0),
         "a snapshot_missing/mismatch among the environment failures gives incomplete_snapshot"),
    case("env_error_with_later_success_is_not_tool_error", SI, None, [fetch_err("timeout"), fetch_ok()], fail("no_answer", None, 0.0),
         "a successful fetch exists, step 2 does not apply; no final, not timeout, no invalid final"),
    case("url_not_allowed_alone_is_not_tool_error", SI, None, [fetch_err("url_not_allowed"), fetch_err("invalid_arguments")], fail("no_answer", None, 0.0),
         "argument errors do not take part in step 2"),

    # ---- 3 no_answer ------------------------------------------------------------
    case("no_answer_timeout", SI, None, SI_GOOD, fail("no_answer", "timeout", 0.0),
         "no valid final and the item timed out", timeout=True),
    case("no_answer_schema_invalid_flag", SI, None, SI_GOOD, fail("no_answer", "schema_invalid", 0.0),
         "model once sent a final that failed structure validation", invalid_final_submitted=True),
    case("no_answer_schema_invalid_wrong_keys", SI, {"c_m_per_s": "299792458"}, SI_GOOD, fail("no_answer", "schema_invalid", 0.0),
         "final keys differ from answer_fields"),
    case("no_answer_schema_invalid_non_string", SI, {"c_m_per_s": 299792458, "distance_2s_m": "599584916"}, SI_GOOD, fail("no_answer", "schema_invalid", 0.0),
         "values must be JSON strings"),
    case("no_answer_timeout_beats_schema_invalid", SI, None, SI_GOOD, fail("no_answer", "timeout", 0.0),
         "timeout detail is checked first", timeout=True, invalid_final_submitted=True),
    case("no_answer_steps_exhausted", SI, None, SI_GOOD, fail("no_answer", None, 0.0),
         "no final, no timeout, no invalid final: detail null"),

    # ---- 4 extraction_miss ------------------------------------------------------
    case("extraction_miss_wrong_input", EARTH, {"equatorial_diameter_km": "12713.504"},
         [fetch_ok(), extract_ok(("polar_radius_km", "number", "6356.752")), calc_ok("12713.504"), cite_ok("equatorial_diameter_km")],
         fail("extraction_miss", None, 0.0),
         "gold.extracted 6378.137 not among extracted values; score 0 < 1"),
    case("extraction_miss_only_failed_extract", SI, {"c_m_per_s": "299792458", "distance_2s_m": "1"},
         [fetch_ok(), extract_err(), calc_ok("1"), cite_ok("c_m_per_s")],
         fail("extraction_miss", None, 0.0),
         "failed extract_fields calls do not count toward extracted_complete"),

    # ---- 5 calculation_error -----------------------------------------------------
    case("calculation_error_no_calculate_call", SI, {"c_m_per_s": "299792458", "distance_2s_m": "599584000"},
         [fetch_ok(), SI_EXTRACT, cite_ok("c_m_per_s")],
         fail("calculation_error", "no_calculate_call", 0.0),
         "extracted complete, computed field unequal, no successful calculate"),
    case("calculation_error_bad_result", EARTH, {"equatorial_diameter_km": "12756"},
         [fetch_ok(), extract_ok(("equatorial_radius_km", "number", "6378.137")), calc_ok("12756"), cite_ok("equatorial_diameter_km")],
         fail("calculation_error", "bad_calculate_result", 0.0),
         "12756 is outside 0.001 of 12756.274 and no calc result passes the scoring comparison"),
    case("calculation_error_failed_calc_only", SI, {"c_m_per_s": "299792458", "distance_2s_m": "x"},
         [fetch_ok(), SI_EXTRACT, {"name": "calculate", "ok": False, "error": "syntax", "output": {"ok": False, "error": "syntax"}}, cite_ok("c_m_per_s")],
         fail("calculation_error", "no_calculate_call", 0.0),
         "a calculate with ok false is not a successful calculation"),

    # ---- 6 missing_citation -------------------------------------------------------
    case("missing_citation_evidence_not_in_source", SI, SI_FINAL,
         [fetch_ok(), SI_EXTRACT, calc_ok("599584916"), cite_err("evidence_rejected")],
         fail("missing_citation", "evidence_not_in_source", 1.0),
         "value score 1, zero successful cites, one rejected for evidence"),
    case("missing_citation_none_submitted", UDHR, UDHR_FINAL, UDHR_GOOD[:2], fail("missing_citation", None, 1.0),
         "value score 1, no cite at all: detail null"),
    case("missing_citation_below_min", dict(UDHR, min_citations=2), UDHR_FINAL, UDHR_GOOD + [cite_err("url_not_allowed")],
         fail("missing_citation", None, 1.0),
         "1 successful cite < min_citations 2; the failed cite was not an evidence rejection"),

    # ---- 7 wrong_answer -------------------------------------------------------------
    case("wrong_answer_final_field_mismatch", SI, {"c_m_per_s": "299792458", "distance_2s_m": "599584915"},
         [fetch_ok(), SI_EXTRACT, calc_ok("599584916"), cite_ok("c_m_per_s")],
         fail("wrong_answer", "final_field_mismatch", 0.0),
         "step 5 does not hit because a calc result equals gold; step 7 gives final_field_mismatch"),
    case("wrong_answer_missing_required_tool", UDHR, UDHR_FINAL, [fetch_ok(), cite_ok("proclaimed_on")],
         fail("wrong_answer", "missing_required_tool", 1.0),
         "value and citation ok but extract_fields never succeeded"),
    case("wrong_answer_partial_field_set", UDHR, {"article_count": "30", "proclaimed_on": "December 10, 1948"}, UDHR_GOOD,
         fail("wrong_answer", None, 0.5),
         "field_set 1/2 = 0.5 < 1; no gold.extracted so step 4 skipped; no computed fields"),
    case("wrong_answer_case_sensitive_string", NOBEL, dict(NOBEL_FINAL, laureate="albert einstein"), NOBEL_GOOD,
         fail("wrong_answer", None, 2 / 3),
         "rubric 2/3; extracted complete; computed field equal; citations fine"),
    case("wrong_answer_computed_without_matching_calc", SI, SI_FINAL,
         [fetch_ok(), SI_EXTRACT, calc_ok("599584000"), cite_ok("c_m_per_s")],
         fail("wrong_answer", None, 1.0),
         "pass condition 6 fails (final not equal to any calc result) but final equals gold, so steps 5 and 6 do not hit"),
    case("wrong_answer_integer_with_fraction", UDHR, {"article_count": "30.5", "proclaimed_on": "10 December 1948"}, UDHR_GOOD,
         fail("wrong_answer", None, 0.5),
         "integer text must have zero fractional part"),
]
