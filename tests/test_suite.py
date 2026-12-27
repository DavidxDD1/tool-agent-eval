"""Suite loader (EVAL_SPEC §1, §2, §3, §4). No network, no model."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from tool_agent_eval.suite import SuiteError, load_dev_set, load_suite

from agent_fakes import ITEM, item, write_suite

REPO = Path(__file__).resolve().parents[1]


def _load(tmp_path, items, **suite):
    return load_suite(write_suite(tmp_path, items, **suite))


def _rejects(tmp_path, it, match=None, **suite):
    with pytest.raises(SuiteError, match=match):
        _load(tmp_path, [it], **suite)


# -- the committed dev set -------------------------------------------------


def test_repo_dev_set_loads():
    suites = load_dev_set(REPO / "eval" / "dev")
    items = [it for s in suites for it in s.items]
    assert 2 <= len(items) <= 5
    assert all(s.frozen is False and s.kind == "dev" for s in suites)
    assert all(it.get("example", False) is False for it in items)
    assert all(not it["id"].startswith("ex-") for it in items)


def test_repo_dev_file_loads_with_sha():
    s = load_suite(REPO / "eval" / "dev" / "m2-smoke.yaml")
    assert s.sha256.startswith("sha256:") and len(s.sha256) == 71
    assert s.version and s.id


def test_repo_frozen_v1_matches_pinned_bytes():
    suite = load_suite(REPO / "eval" / "frozen" / "v1.0.0.yaml")
    assert (suite.id, suite.version, suite.frozen, len(suite.items)) == ("frozen-v1", "1.0.0", True, 20)
    assert suite.sha256 == "sha256:21bef0f6e9d027d9d17263890f572f1ec05d0ec3a52f7fdc5ac1a9bca8e94581"


def test_valid_fixture_loads(tmp_path):
    s = _load(tmp_path, [item()])
    assert [it["id"] for it in s.items] == ["dev-sample-item"]


def test_real_yaml_parses_as_yaml_1_2(tmp_path):
    d = tmp_path / "eval" / "dev"
    d.mkdir(parents=True)
    p = d / "y.yaml"
    body = json.dumps(item(), ensure_ascii=False)
    p.write_text(f"id: dev-y\nversion: 1.0.0\nfrozen: false\nitems:\n  - {body}\n", encoding="utf-8")
    assert load_suite(p).items[0]["id"] == "dev-sample-item"


# -- paths -----------------------------------------------------------------


def test_docs_eval_spec_is_never_loaded():
    with pytest.raises(SuiteError, match="suite path"):
        load_suite(REPO / "docs" / "EVAL_SPEC.md")


def test_other_paths_rejected(tmp_path):
    p = tmp_path / "suite.yaml"
    p.write_text(json.dumps({"id": "x", "version": "1.0.0", "frozen": False, "items": [item()]}))
    with pytest.raises(SuiteError, match="suite path"):
        load_suite(p)


# -- parsing ---------------------------------------------------------------


@pytest.mark.parametrize("text", ["items: [", "id: a\nid: b\nversion: 1.0.0\nfrozen: false\nitems: []", "- 1\n- 2"])
def test_unparseable_or_non_mapping(tmp_path, text):
    d = tmp_path / "eval" / "dev"
    d.mkdir(parents=True)
    (d / "bad.yaml").write_text(text)
    with pytest.raises(SuiteError):
        load_suite(d / "bad.yaml")


def test_not_utf8(tmp_path):
    d = tmp_path / "eval" / "dev"
    d.mkdir(parents=True)
    (d / "bad.yaml").write_bytes(b"id: \xff\xfe")
    with pytest.raises(SuiteError, match="UTF-8"):
        load_suite(d / "bad.yaml")


@pytest.mark.parametrize("raw", [
    'x: !!bool invalid', r'x: "\UFFFFFFFF"', 'x: ' + '[' * 1200 + '0' + ']' * 1200,
], ids=["invalid-tag", "invalid-codepoint", "too-deep"])
def test_parse_failure_is_always_a_suite_error(tmp_path, raw):
    path = write_suite(tmp_path, [item()])
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(SuiteError, match="cannot parse"):
        load_suite(path)


@pytest.mark.parametrize("suffix", ["\U0001f4be", "\ud800", "\udfff"], ids=["pair", "high", "low"])
def test_json_unicode_escapes_are_decoded_before_validation(tmp_path, suffix):
    path = write_suite(tmp_path, [item()])
    data = json.loads(path.read_bytes())
    question = data["items"][0]["question"] + suffix
    data["items"][0]["question"] = question
    path.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
    if suffix == "\U0001f4be":
        assert load_suite(path).items[0]["question"] == question
    else:
        with pytest.raises(SuiteError):
            load_suite(path)


@pytest.mark.parametrize("key", ["id", "question", "source_urls", "allowed_tools", "answer_fields", "gold", "scoring", "require_tools"])
def test_missing_required_item_field(tmp_path, key):
    it = item()
    del it[key]
    _rejects(tmp_path, it, match="missing required|must")


@pytest.mark.parametrize("key", ["id", "version", "frozen", "items"])
def test_missing_required_suite_field(tmp_path, key):
    p = write_suite(tmp_path, [item()])
    data = json.loads(p.read_text())
    del data[key]
    p.write_text(json.dumps(data))
    with pytest.raises(SuiteError, match="missing required"):
        load_suite(p)


# -- suite-level rules -----------------------------------------------------


def test_dev_rejects_frozen_true(tmp_path):
    _rejects(tmp_path, item(), match="frozen: false", frozen=True)


@pytest.mark.parametrize("suite_id", ["Dev", "dev_set", "", "x" * 65, "dev\n"])
def test_dev_suite_id_rules(tmp_path, suite_id):
    _rejects(tmp_path, item(), match="dev suite id", id=suite_id)


@pytest.mark.parametrize("version", ["1.0", "v1.0.0", "01.0.0", 1, "1.0.0\n", "1.2.3９"])
def test_version_must_be_semver(tmp_path, version):
    _rejects(tmp_path, item(), match="semantic version", version=version)


def test_dev_rejects_more_than_five_items_in_total(tmp_path):
    items = [item(id=f"dev-item-{i}") for i in range(3)]
    write_suite(tmp_path, items, name="a.yaml")
    p = write_suite(tmp_path, [item(id=f"dev-other-{i}") for i in range(3)], name="b.yaml", id="dev-b")
    with pytest.raises(SuiteError, match="1-5 items"):
        load_suite(p)


def test_dev_rejects_more_than_five_files(tmp_path):
    for i in range(6):
        p = write_suite(tmp_path, [] if i else [item()], name=f"f{i}.yaml", id=f"dev-f{i}")
    with pytest.raises(SuiteError, match="more than 5 files"):
        load_suite(p)


def test_dev_validates_sibling_files(tmp_path):
    bad = item(id="dev-bad")
    bad["example"] = True
    write_suite(tmp_path, [bad], name="a.yaml", id="dev-a")
    p = write_suite(tmp_path, [item()], name="b.yaml", id="dev-b")
    with pytest.raises(SuiteError, match="example"):
        load_suite(p)


def test_duplicate_ids_in_suite(tmp_path):
    with pytest.raises(SuiteError, match="duplicate item id"):
        _load(tmp_path, [item(), item()])


def test_duplicate_ids_across_dev_files(tmp_path):
    write_suite(tmp_path, [item()], name="a.yaml", id="dev-a")
    p = write_suite(tmp_path, [item()], name="b.yaml", id="dev-b")
    with pytest.raises(SuiteError, match="duplicate item id"):
        load_suite(p)


# -- frozen-file rules (loader only; no frozen suite is written in M2) -----


def _frozen(tmp_path, n=12, name="v1.0.0.yaml", **suite):
    d = tmp_path / "eval" / "frozen"
    d.mkdir(parents=True, exist_ok=True)
    data = {"id": "frozen-v1", "version": "1.0.0", "frozen": True,
            "items": [item(id=f"item-{i}") for i in range(n)]}
    data.update(suite)
    p = d / name
    p.write_text(json.dumps(data, ensure_ascii=False))
    return p


def test_frozen_shape_loads(tmp_path):
    s = load_suite(_frozen(tmp_path))
    assert s.kind == "frozen" and len(s.items) == 12


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"n": 11}, "12-20"),
        ({"n": 21}, "12-20"),
        ({"frozen": False}, "frozen: true"),
        ({"id": "frozen-v2"}, "frozen-v1"),
        ({"version": "1.0.1"}, "file name"),
        ({"name": "frozen.yaml"}, "file name"),
    ],
)
def test_frozen_rules(tmp_path, kwargs, match):
    with pytest.raises(SuiteError, match=match):
        load_suite(_frozen(tmp_path, **kwargs))


def test_frozen_rejects_ex_prefix_and_example(tmp_path):
    p = _frozen(tmp_path)
    data = json.loads(p.read_text())
    data["items"][0]["id"] = "ex-item"
    p.write_text(json.dumps(data))
    with pytest.raises(SuiteError, match="ex-"):
        load_suite(p)
    data["items"][0]["id"] = "item-0"
    data["items"][0]["example"] = True
    p.write_text(json.dumps(data))
    with pytest.raises(SuiteError, match="example"):
        load_suite(p)


def test_frozen_requires_threshold_one(tmp_path):
    p = _frozen(tmp_path)
    data = json.loads(p.read_text())
    data["items"][0]["scoring"]["pass_threshold"] = 0.5
    p.write_text(json.dumps(data))
    with pytest.raises(SuiteError, match="pass_threshold 1"):
        load_suite(p)


# -- item rules ------------------------------------------------------------


def test_example_true_rejected_in_dev(tmp_path):
    _rejects(tmp_path, item(example=True), match="example")


def test_example_false_allowed(tmp_path):
    _load(tmp_path, [item(example=False)])


@pytest.mark.parametrize("bad_id", ["Dev-x", "dev--x", "-dev", "dev_x", "", "a" * 65, 7, "dev-x\n"])
def test_item_id_regex(tmp_path, bad_id):
    _rejects(tmp_path, item(id=bad_id), match="id must match")


@pytest.mark.parametrize("q", ["", "x" * 2001, 5])
def test_question_length(tmp_path, q):
    _rejects(tmp_path, item(question=q), match="question")


@pytest.mark.parametrize(
    "url, match",
    [
        ("http://example.org/a", "https"),
        ("https://user@example.org/a", "user info"),
        ("https://u:p@example.org/a", "user info"),
        ("https://example.org/a#frag", "fragment"),
        ("https://127.0.0.1/a", "IP literal"),
        ("https://[::1]/a", "IP literal"),
        ("https://127.1/a", "IP literal"),
        ("https:///a", "host"),
        ("/relative/path", "https"),
        ("https://example.org/" + "a" * 500, "500"),
        ("https://example.org:99999/", "parsed"),
        (" https://example.org/a", "whitespace"),
        ("https://exam ple.org/a", "whitespace"),
        ("https://example.org/a\tb", "whitespace"),
    ],
)
def test_source_url_rules(tmp_path, url, match):
    _rejects(tmp_path, item(source_urls=[url]), match=match)


def test_source_url_query_allowed(tmp_path):
    _load(tmp_path, [item(source_urls=["https://api.example.org/v1?year=1921&cat=phy"])])


@pytest.mark.parametrize(
    "urls",
    [[], ["https://example.org/a"] * 2, [f"https://example.org/{i}" for i in range(5)], "https://example.org/a"],
)
def test_source_urls_count_and_unique(tmp_path, urls):
    _rejects(tmp_path, item(source_urls=urls), match="source_urls")


@pytest.mark.parametrize(
    "allowed",
    [
        ["fetch_url", "extract_fields"],
        ["fetch_url", "extract_fields", "cite", "search"],
        ["fetch_url", "extract_fields", "cite", "cite"],
        [],
    ],
)
def test_allowed_tools_rules(tmp_path, allowed):
    _rejects(tmp_path, item(allowed_tools=allowed), match="allowed_tools|require_tools")


def test_require_tools_must_be_subset_and_include_mandatory(tmp_path):
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"])
    _rejects(tmp_path, it, match="subset")
    it = item(require_tools=["fetch_url", "calculate", "cite"])
    _rejects(tmp_path, it, match="require_tools must include")


@pytest.mark.parametrize(
    "fields, match",
    [
        ([], "1-8"),
        ([{"name": f"f{i}", "type": "string", "description": "d"} for i in range(9)], "1-8"),
        ([{"name": "Bad", "type": "string", "description": "d"}], "name must match"),
        ([{"name": "a\n", "type": "string", "description": "d"}], "name must match"),
        ([{"name": "a", "type": "string", "description": "d"}, {"name": "a", "type": "string", "description": "d"}], "duplicate"),
        ([{"name": "a", "type": "float", "description": "d"}], "type must be"),
        ([{"name": "a", "type": "string", "description": ""}], "description"),
        ([{"name": "a", "type": "string", "description": "x" * 201}], "description"),
        ([{"name": "a", "type": "string"}], "missing required"),
        ([{"name": "a", "type": "string", "description": "d", "computed": "yes"}], "boolean"),
    ],
)
def test_answer_field_rules(tmp_path, fields, match):
    it = item(answer_fields=fields, allowed_tools=["fetch_url", "extract_fields", "cite"],
              require_tools=["fetch_url", "extract_fields", "cite"])
    it["gold"] = {"answer": {f.get("name"): "v" for f in fields if isinstance(f.get("name"), str)}}
    _rejects(tmp_path, it, match=match)


def test_gold_answer_keys_must_match_fields(tmp_path):
    it = item()
    it["gold"]["answer"]["extra"] = "1"
    _rejects(tmp_path, it, match="gold.answer keys")
    it = item()
    del it["gold"]["answer"]["diameter_km"]
    _rejects(tmp_path, it, match="gold.answer keys")


@pytest.mark.parametrize(
    "ftype, value",
    [
        ("integer", "1.0"), ("integer", "+1"), ("integer", "01"), ("integer", "1e3"), ("integer", 12),
        ("number", "1.50"), ("number", "1."), ("number", "1e3"), ("number", "-0.0"), ("number", ".5"),
        ("integer", "3\n"), ("number", "3.5\n"),
        ("string", ""), ("string", "x" * 401), ("string", "   "),
    ],
)
def test_gold_answer_values_follow_type(tmp_path, ftype, value):
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    it["answer_fields"] = [{"name": "v", "type": ftype, "description": "d"}]
    it["gold"] = {"answer": {"v": value}}
    _rejects(tmp_path, it, match="does not fit")


@pytest.mark.parametrize("ftype, value", [("integer", "-12"), ("integer", "0"), ("number", "12.5"), ("number", "-3")])
def test_gold_answer_good_values(tmp_path, ftype, value):
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    it["answer_fields"] = [{"name": "v", "type": ftype, "description": "d"}]
    it["gold"] = {"answer": {"v": value}}
    _load(tmp_path, [it])


def test_calculate_requires_non_empty_extracted(tmp_path):
    it = item()
    del it["gold"]["extracted"]
    _rejects(tmp_path, it, match="gold.extracted")
    it = item()
    it["gold"]["extracted"] = {}
    _rejects(tmp_path, it, match="gold.extracted")


def test_extracted_only_with_calculate(tmp_path):
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    it["answer_fields"] = [it["answer_fields"][0]]
    it["gold"] = {"answer": {"radius_km": "6378.137"}, "extracted": {"radius_km": "6378.137"}}
    _rejects(tmp_path, it, match="only allowed")


def test_computed_needs_calculate_in_both_lists(tmp_path):
    it = item(require_tools=["fetch_url", "extract_fields", "cite"])
    _rejects(tmp_path, it, match="computed field needs calculate")
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    _rejects(tmp_path, it, match="computed field needs calculate")


def test_calculate_without_computed_field(tmp_path):
    it = item()
    it["answer_fields"][1]["computed"] = False
    _rejects(tmp_path, it, match="no answer field is computed")


def test_computed_name_in_extracted(tmp_path):
    it = item()
    it["gold"]["extracted"]["diameter_km"] = "12756.274"
    _rejects(tmp_path, it, match="must not appear in gold.extracted")


def test_extracted_and_answer_must_agree(tmp_path):
    it = item()
    it["gold"]["extracted"]["radius_km"] = "6378.1"
    _rejects(tmp_path, it, match="differ")
    it = item()
    it["gold"]["extracted"]["radius_km"] = "6378.1370"  # numerically equal
    _load(tmp_path, [it])


@pytest.mark.parametrize("mc", [0, 9, True, "1", 1.5])
def test_min_citations_range(tmp_path, mc):
    _rejects(tmp_path, item(min_citations=mc), match="min_citations")


def test_notes_length(tmp_path):
    _rejects(tmp_path, item(notes="x" * 2001), match="notes")


# -- scoring ---------------------------------------------------------------


@pytest.mark.parametrize(
    "scoring, match",
    [
        ({"method": "fuzzy", "pass_threshold": 1}, "method must be"),
        ({"method": "exact_match", "pass_threshold": 1.5}, "pass_threshold"),
        ({"method": "exact_match", "pass_threshold": -0.1}, "pass_threshold"),
        ({"method": "exact_match", "pass_threshold": True}, "pass_threshold"),
        ({"method": "exact_match", "pass_threshold": "1"}, "pass_threshold"),
        ({"method": "exact_match"}, "missing required"),
        ({"method": "exact_match", "pass_threshold": 1, "absolute": "0.1"}, "only allowed"),
        ({"method": "field_set", "pass_threshold": 1, "checks": []}, "only allowed"),
        ({"method": "exact_match", "pass_threshold": 1, "case_sensitive": "no"}, "boolean"),
        ({"method": "numeric_tolerance", "pass_threshold": 1, "absolute": 0.1}, "decimal string"),
        ({"method": "numeric_tolerance", "pass_threshold": 1, "relative": "-1"}, "decimal string"),
        ({"method": "rubric_checklist", "pass_threshold": 1}, "missing required"),
    ],
)
def test_scoring_rules(tmp_path, scoring, match):
    _rejects(tmp_path, item(scoring=scoring), match=match)


def test_numeric_tolerance_needs_numeric_fields(tmp_path):
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    it["answer_fields"] = [{"name": "s", "type": "string", "description": "d"}]
    it["gold"] = {"answer": {"s": "abc"}}
    it["scoring"] = {"method": "numeric_tolerance", "pass_threshold": 1, "absolute": "0.001"}
    _rejects(tmp_path, it, match="integer or number")


def _rubric(checks):
    return item(scoring={"method": "rubric_checklist", "pass_threshold": 1, "checks": checks})


def test_rubric_valid(tmp_path):
    _load(tmp_path, [_rubric([
        {"id": "r", "field": "radius_km", "op": "eq"},
        {"id": "d", "field": "diameter_km", "op": "numeric_tolerance", "absolute": "0.001"},
    ])])


@pytest.mark.parametrize("field", [[], {}])
def test_rubric_field_must_be_a_name(tmp_path, field):
    checks = [{"id": "r", "field": field, "op": "eq"}, {"id": "d", "field": "diameter_km", "op": "eq"}]
    _rejects(tmp_path, _rubric(checks), match="field must be an answer field")


@pytest.mark.parametrize(
    "checks, match",
    [
        ([{"id": "r", "field": "radius_km", "op": "eq"}], "cover every"),
        ([{"id": "r", "field": "radius_km", "op": "eq"}, {"id": "r", "field": "diameter_km", "op": "eq"}], "unique"),
        ([{"id": "r", "field": "radius_km", "op": "eq"}, {"id": "d", "field": "radius_km", "op": "eq"}], "more than one"),
        ([{"id": "r", "field": "nope", "op": "eq"}], "answer field"),
        ([{"id": "r", "field": "radius_km", "op": "approx"}], "op must be"),
        ([{"id": "r", "field": "radius_km", "op": "eq", "absolute": "1"}], "only allowed with op"),
        ([], "1-8"),
    ],
)
def test_rubric_rules(tmp_path, checks, match):
    _rejects(tmp_path, _rubric(checks), match=match)


# -- answer leak check -----------------------------------------------------


def test_leak_in_question(tmp_path):
    _rejects(tmp_path, item(question="Is the radius 6378.137 km? Double it with calculate."), match="answer leak")


def test_leak_in_description(tmp_path):
    it = item()
    it["answer_fields"][1]["description"] = "Should come out as 12756.274"
    _rejects(tmp_path, it, match="answer leak")


def test_leak_numeric_with_separators_in_gold(tmp_path):
    it = item(question="Find the 6378137 figure on the page and double it with calculate.")
    it["gold"]["extracted"] = {"radius_m": "6 378 137"}
    _rejects(tmp_path, it, match="answer leak")


@pytest.mark.parametrize("visible", ["６３７８．１３７", "6,378.137", "6\u00a0378.137", "6\u202f378.137"])
def test_numeric_leak_in_formatted_question(tmp_path, visible):
    _rejects(tmp_path, item(question=f"Is the radius {visible} km?"), match="answer leak")


def test_compatibility_characters_do_not_hide_answer_in_description(tmp_path):
    it = item()
    it["gold"]["extracted"]["reference"] = "ABC"
    it["answer_fields"][0]["description"] = "Look for the code ＡＢＣ"
    _rejects(tmp_path, it, match="answer leak")


def test_leak_check_keeps_visible_fields_separate(tmp_path):
    it = item(question="For table 6")
    it["answer_fields"][0]["description"] = "378.137 units from a different example"
    _load(tmp_path, [it])


def test_leak_after_nfkc(tmp_path):
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    it["answer_fields"] = [{"name": "s", "type": "string", "description": "d"}]
    it["gold"] = {"answer": {"s": "ＡＢＣ"}}  # fullwidth, NFKC -> ABC
    it["question"] = "Which code is ABC?"
    _rejects(tmp_path, it, match="answer leak")


def test_leak_check_ignores_source_urls_and_notes(tmp_path):
    it = item(source_urls=["https://example.org/6378.137"], notes="gold is 12756.274")
    _load(tmp_path, [it])
