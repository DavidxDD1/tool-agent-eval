"""Section 4 tools: fetch_url, extract_fields, calculate, cite. No network, no model."""

from __future__ import annotations

import json
import os

import pytest

from tool_agent_eval.tools import (
    ENV_ERRORS,
    LIMITS,
    TOOL_NAMES,
    ItemTools,
    LiveSnapshots,
    PrefetchRecord,
    ReplaySnapshots,
    _snapshot_directory,
    calculate,
    sha256_ref,
    write_snapshot,
)

NNBSP = chr(0x202F)
E_ACUTE = chr(0xE9)

URL_A = "https://example.invalid/a"
URL_B = "https://example.invalid/b?x=1"
FINAL_A = "https://example.invalid/a/"

PAGE_A = (
    "<html><head><title>SI</title></head><body>"
    "<p>The speed of light in vacuum c is 299" + NNBSP + "792" + NNBSP + "458 m/s.</p>"
    "<table><tr><th>Equatorial radius (km)</th><td>6378.137</td><td>6356.752</td></tr></table>"
    "<p>Population 12340 and 1 234 people. Status 404 (Not Found).</p>"
    "</body></html>"
).encode("utf-8")
PAGE_B = b'{"prizeAmount": 121573, "dateAwarded": "1922-11-09"}'

ITEM = {
    "id": "t-si",
    "source_urls": [URL_A, URL_B],
    "allowed_tools": ["fetch_url", "extract_fields", "calculate", "cite"],
    "answer_fields": [
        {"name": "c_m_per_s", "type": "integer", "description": "c"},
        {"name": "distance_2s_m", "type": "integer", "computed": True, "description": "d"},
    ],
}


def record(url, body, *, item_id="t-si", content_type="text/html; charset=utf-8", final_url=None):
    return PrefetchRecord(
        item_id=item_id,
        requested_url=url,
        ok=True,
        error=None,
        final_url=final_url or url,
        content_type=content_type,
        content_hash=sha256_ref(body),
        byte_length=len(body),
        truncated=False,
    )


def failed(url, error, item_id="t-si"):
    return PrefetchRecord(item_id, url, False, error, None, None, None, None, None)


@pytest.fixture
def tools():
    snaps = LiveSnapshots(
        [
            (record(URL_A, PAGE_A, final_url=FINAL_A), PAGE_A),
            (record(URL_B, PAGE_B, content_type="application/json"), PAGE_B),
        ]
    )
    return ItemTools(ITEM, snaps)


# -- tool set and limits ----------------------------------------------------


def test_exactly_four_tools():
    assert TOOL_NAMES == ("fetch_url", "extract_fields", "calculate", "cite")


def test_limits_match_requirements_table():
    assert LIMITS == {
        "max_steps": 8,
        "item_timeout_s": 120,
        "fetch_timeout_s": 20,
        "max_body_bytes": 2000000,
        "model_text_chars": 32000,
        "adapter_retry_wait_step_s": 1800,
        "adapter_retry_wait_run_s": 14400,
    }


def test_environment_failures_are_exactly_the_table_rows():
    assert ENV_ERRORS == {
        "http_status", "timeout", "redirect_rejected", "address_rejected",
        "network_error", "snapshot_missing", "snapshot_mismatch",
    }


@pytest.mark.parametrize("name", ["search", "run_code", None, "fetch_url "])
def test_unknown_tools_are_disallowed(tools, name):
    assert tools.execute(name, {}) == {"ok": False, "error": "disallowed"}
    assert tools.disallowed_calls == 1


def test_tool_outside_allowed_tools_is_not_executed():
    item = dict(ITEM, allowed_tools=["fetch_url", "extract_fields", "cite"])
    t = ItemTools(item, LiveSnapshots([]))
    assert t.execute("calculate", {"expression": "1+1"}) == {"ok": False, "error": "disallowed"}
    assert t.disallowed_calls == 1
    assert t.trace[0]["error"] == "disallowed"


# -- fetch_url ----------------------------------------------------------------


def test_fetch_success_payload(tools):
    r = tools.execute("fetch_url", {"url": URL_A}, step=1)
    assert r["ok"] is True
    assert set(r) == {
        "ok", "source_id", "requested_url", "final_url", "status", "content_type",
        "truncated", "text_truncated", "byte_length", "content_hash", "text",
    }
    assert r["source_id"] == "s1"
    assert r["requested_url"] == URL_A and r["final_url"] == FINAL_A
    assert r["status"] == 200
    assert r["content_type"] == "text/html; charset=utf-8"
    assert r["truncated"] is False and r["text_truncated"] is False
    assert r["byte_length"] == len(PAGE_A)
    assert r["content_hash"] == sha256_ref(PAGE_A)
    assert r["content_hash"].startswith("sha256:") and len(r["content_hash"]) == 7 + 64
    assert "6378.137 6356.752" in r["text"]
    assert "SI" not in r["text"].split()  # head/title removed
    assert tools.trace[0]["step"] == 1 and tools.trace[0]["ok"] is True


def test_source_ids_follow_prefetch_order(tools):
    assert tools.execute("fetch_url", {"url": URL_B})["source_id"] == "s2"
    assert tools.execute("fetch_url", {"url": URL_A})["source_id"] == "s1"


def test_json_is_returned_as_plain_text(tools):
    r = tools.execute("fetch_url", {"url": URL_B})
    assert r["text"] == PAGE_B.decode()
    assert r["content_type"] == "application/json"


@pytest.mark.parametrize(
    "url", ["https://example.invalid/a/", "https://EXAMPLE.invalid/a", "https://example.invalid/b", "http://example.invalid/a"]
)
def test_fetch_requires_exact_source_url(tools, url):
    assert tools.execute("fetch_url", {"url": url}) == {"ok": False, "error": "url_not_allowed"}


@pytest.mark.parametrize(
    "args", [{}, {"url": 1}, {"url": URL_A, "headers": {"X": "1"}}, [URL_A], None]
)
def test_fetch_invalid_arguments(tools, args):
    assert tools.execute("fetch_url", args) == {"ok": False, "error": "invalid_arguments"}


@pytest.mark.parametrize("error", sorted(ENV_ERRORS - {"snapshot_missing", "snapshot_mismatch"}))
def test_recorded_environment_failure_is_returned_without_text(error):
    t = ItemTools(ITEM, LiveSnapshots([(failed(URL_A, error), None)]))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": error}


def test_live_missing_record_is_snapshot_missing():
    t = ItemTools(ITEM, LiveSnapshots([]))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": "snapshot_missing"}


def test_truncated_flag_and_text_truncation():
    body = b"x" * (LIMITS["model_text_chars"] + 1)
    rec = PrefetchRecord("t-si", URL_A, True, None, URL_A, "text/plain", sha256_ref(body), len(body), True)
    r = ItemTools(ITEM, LiveSnapshots([(rec, body)])).execute("fetch_url", {"url": URL_A})
    assert r["truncated"] is True and r["text_truncated"] is True
    assert len(r["text"]) == LIMITS["model_text_chars"]


# -- live vs replay (REQUIREMENTS 4.1 / 7.2 / 11 M1 fixture) -----------------

LATIN1_PAGE = (
    "<html><head><meta charset=utf-8></head><body><table><tr><td>Caf" + E_ACUTE + "</td>"
    "<td>6378.137</td><td>6356.752</td></tr></table></body></html>"
).encode("iso-8859-1")


@pytest.mark.parametrize(
    "body, content_type",
    [
        (LATIN1_PAGE, "text/html; charset=ISO-8859-1"),
        (PAGE_A, "text/html"),
        (PAGE_A, None),
        (PAGE_B, "application/json"),
    ],
)
def test_live_and_replay_give_identical_text(tmp_path, body, content_type):
    rec = record(URL_A, body, content_type=content_type)

    live = ItemTools(ITEM, LiveSnapshots([(rec, body)])).execute("fetch_url", {"url": URL_A})

    # Replay: same bytes on disk as snapshots/<content_hash>, same manifest
    # record after a JSON round trip, no network.
    snap_dir = tmp_path / "snapshots"
    assert write_snapshot(snap_dir, body) == rec.content_hash
    manifest = json.loads(json.dumps([rec.to_manifest()]))
    assert manifest[0]["content_type"] == content_type
    replay = ItemTools(ITEM, ReplaySnapshots(manifest, snap_dir)).execute("fetch_url", {"url": URL_A})

    assert live["ok"] is True and replay["ok"] is True
    assert replay["text"] == live["text"]
    assert replay == live


def test_live_replay_latin1_charset_from_recorded_header(tmp_path):
    rec = record(URL_A, LATIN1_PAGE, content_type="text/html; charset=ISO-8859-1")
    write_snapshot(tmp_path, LATIN1_PAGE)
    r = ItemTools(ITEM, ReplaySnapshots([rec.to_manifest()], tmp_path)).execute("fetch_url", {"url": URL_A})
    assert r["text"] == "Caf" + E_ACUTE + " 6378.137 6356.752"


def test_replay_without_record_is_snapshot_missing(tmp_path):
    t = ItemTools(ITEM, ReplaySnapshots([], tmp_path))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": "snapshot_missing"}


def test_replay_without_body_file_is_snapshot_missing(tmp_path):
    rec = record(URL_A, PAGE_A)
    t = ItemTools(ITEM, ReplaySnapshots([rec.to_manifest()], tmp_path))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": "snapshot_missing"}


def test_distinct_snapshots_are_regular_files_with_unchanged_hashes(tmp_path):
    for body in (PAGE_A, PAGE_B, PAGE_A):
        assert write_snapshot(tmp_path, body) == sha256_ref(body)
    # A directory copy must include both bodies, even on Windows/NTFS.
    files = list(tmp_path.iterdir())
    assert len(files) == 2
    assert {p.read_bytes() for p in files} == {PAGE_A, PAGE_B}


def test_shared_snapshot_is_not_rewritten_for_another_item(tmp_path):
    ref = write_snapshot(tmp_path, PAGE_A)
    stored, = _snapshot_directory(tmp_path).iterdir()
    # An interrupted second write could destroy the first item's evidence.
    os.utime(stored, (946684800, 946684800))
    previous = stored.stat().st_mtime_ns
    assert write_snapshot(tmp_path, PAGE_A) == ref
    assert stored.stat().st_mtime_ns == previous
    assert stored.read_bytes() == PAGE_A


def test_snapshot_conflict_preserves_the_existing_bytes(tmp_path):
    write_snapshot(tmp_path, PAGE_A)
    stored, = _snapshot_directory(tmp_path).iterdir()
    stored.write_bytes(PAGE_B)
    with pytest.raises(OSError, match="snapshot"):
        write_snapshot(tmp_path, PAGE_A)
    assert stored.read_bytes() == PAGE_B


@pytest.mark.parametrize("separator", [":", "-"])
def test_replay_original_and_windows_snapshot_names(tmp_path, separator):
    rec = record(URL_A, PAGE_A)
    (tmp_path / rec.content_hash.replace(":", separator)).write_bytes(PAGE_A)
    assert ReplaySnapshots([rec.to_manifest()], tmp_path).body(rec) == PAGE_A


@pytest.mark.parametrize("suffix", ["x" * 14, "\U0001f4c2" * 7], ids=["ascii", "non-bmp"])
def test_long_checkout_path_preserves_snapshot_hash_and_replay(tmp_path, suffix):
    # The folder itself fits MAX_PATH, but appending the full digest does not.
    folder = tmp_path / ("d" * max(1, 175 - len(str(tmp_path))) + suffix)
    rec = record(URL_A, PAGE_A)
    assert len(str(folder / rec.content_hash).encode("utf-16-le")) // 2 > 260
    assert write_snapshot(folder, PAGE_A) == rec.content_hash
    stored, = _snapshot_directory(folder).iterdir()
    try:
        assert stored.read_bytes() == PAGE_A
        tools = ItemTools(ITEM, ReplaySnapshots([rec.to_manifest()], folder))
        result = tools.execute("fetch_url", {"url": URL_A})
        assert result["ok"] and result["content_hash"] == rec.content_hash
    finally:
        # Ordinary temp cleanup can miss this file on Windows without long-path support.
        stored.unlink()


def test_replay_hash_mismatch(tmp_path):
    rec = record(URL_A, PAGE_A)
    (tmp_path / rec.content_hash).write_bytes(PAGE_A + b"tampered")
    t = ItemTools(ITEM, ReplaySnapshots([rec.to_manifest()], tmp_path))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": "snapshot_mismatch"}


def test_replay_returns_recorded_environment_failure(tmp_path):
    t = ItemTools(ITEM, ReplaySnapshots([failed(URL_A, "timeout").to_manifest()], tmp_path))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": "timeout"}


def test_replay_record_of_other_item_does_not_match(tmp_path):
    write_snapshot(tmp_path, PAGE_A)
    rec = record(URL_A, PAGE_A, item_id="other")
    t = ItemTools(ITEM, ReplaySnapshots([rec.to_manifest()], tmp_path))
    assert t.execute("fetch_url", {"url": URL_A}) == {"ok": False, "error": "snapshot_missing"}


# -- extract_fields -----------------------------------------------------------


def field(name, ftype, value, evidence):
    return {"name": name, "type": ftype, "value": value, "evidence": evidence}


def test_extract_requires_successful_fetch(tools):
    args = {"source_id": "s1", "fields": [field("c_m_per_s", "integer", "299792458", "299 792 458 m/s")]}
    assert tools.execute("extract_fields", args) == {"ok": False, "error": "unknown_source"}
    tools.execute("fetch_url", {"url": URL_A})
    r = tools.execute("extract_fields", args)
    assert r == {
        "ok": True,
        "source_id": "s1",
        "fields": [{"name": "c_m_per_s", "type": "integer", "value": "299792458"}],
    }


def test_extract_unknown_source_after_failed_fetch():
    t = ItemTools(ITEM, LiveSnapshots([(failed(URL_A, "http_status"), None)]))
    t.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("x", "string", "a", "a")]}
    assert t.execute("extract_fields", args)["error"] == "unknown_source"


def test_extract_type_must_match_answer_field(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("c_m_per_s", "number", "299792458", "299 792 458")]}
    assert tools.execute("extract_fields", args)["error"] == "invalid_arguments"


def test_extract_non_answer_name_uses_given_type(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("equatorial_radius_km", "number", "6378.137", "(km) 6378.137")]}
    assert tools.execute("extract_fields", args)["ok"] is True


@pytest.mark.parametrize(
    "fields",
    [
        [],
        [field("x", "string", "a", "a")] * 9,
        [field("x", "string", "a", "")],
        [field("x", "string", "a", "a" * 401)],
        [field("x", "float", "1", "1")],
        [{"name": "x", "value": "1", "evidence": "1"}],
        [field("x", "integer", 1, "1")],
        [field("", "string", "a", "a")],
    ],
)
def test_extract_invalid_arguments(tools, fields):
    tools.execute("fetch_url", {"url": URL_A})
    assert tools.execute("extract_fields", {"source_id": "s1", "fields": fields})["error"] == "invalid_arguments"


def test_extract_evidence_400_chars_is_allowed_length(tools):
    tools.execute("fetch_url", {"url": URL_A})
    r = tools.execute("extract_fields", {"source_id": "s1", "fields": [field("x", "string", "a", "a" * 400)]})
    assert r["error"] == "evidence_rejected"  # length ok, but not in text


def test_extract_string_value_must_be_in_evidence(tools):
    tools.execute("fetch_url", {"url": URL_A})
    ok = {"source_id": "s1", "fields": [field("phrase", "string", "Not Found", "404 (Not  Found)")]}
    assert tools.execute("extract_fields", ok)["ok"] is True
    bad = {"source_id": "s1", "fields": [field("phrase", "string", "not found", "404 (Not Found)")]}
    assert tools.execute("extract_fields", bad) == {
        "ok": False, "error": "evidence_rejected", "failed_fields": ["phrase"],
    }


def test_extract_evidence_must_be_in_text_case_sensitive(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("phrase", "string", "not", "status 404 (not found)")]}
    assert tools.execute("extract_fields", args)["error"] == "evidence_rejected"


def test_extract_numeric_thousands_separators(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("n", "integer", "1234", "and 1 234 people")]}
    assert tools.execute("extract_fields", args)["ok"] is True


@pytest.mark.parametrize("evidence", ["Population 12340", "Population 1234", "1234"])
def test_extract_numeric_cannot_truncate_longer_digit_run(tools, evidence):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("n", "integer", "1234", evidence)]}
    assert tools.execute("extract_fields", args)["error"] == "evidence_rejected"


@pytest.mark.parametrize(
    "text, evidence, value, ok",
    [
        ("Stock 12340; reserve 1234", "Stock 1234", "1234", False),
        ("Stock 12340 parts", "2340 parts", "2340", False),
        ("12340 and 91234", "1234", "1234", False),
        ("12340 and 1234", "1234", "1234", True),
        ("12.75", "12", "12", False),
        ("12.75", "75", "75", False),
        ("12.75", ".75", "0.75", False),
        ("12.75", "12.7", "12.7", False),
        ("1 234.50", "1 234.5", "1234.5", False),
        ("Value １２３４０", "Value 1234", "1234", False),
        ("Stock 1234.", "1234", "1234", True),
        ("1,234.50", "1,234.50", "1234.5", True),
        ("12.75 14.25", "12.75", "12.750", True),
        ("12.75 14.25", "14.25", "14.25", True),
        ("12340 or 1234", "2340 or 1234", "2340", False),
        ("12340 or 1234", "2340 or 1234", "1234", True),
    ],
)
def test_extract_numeric_checks_source_boundaries(text, evidence, value, ok):
    body = text.encode("utf-8")
    tools = ItemTools(ITEM, LiveSnapshots([(record(URL_A, body), body)]))
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("qty", "number", value, evidence)]}
    result = tools.execute("extract_fields", args)
    assert result["ok"] is ok
    if not ok:
        assert result == {"ok": False, "error": "evidence_rejected", "failed_fields": ["qty"]}


def test_extract_numeric_decimal_equality(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"source_id": "s1", "fields": [field("r", "number", "6378.1370", "radius (km) 6378.137")]}
    assert tools.execute("extract_fields", args)["ok"] is True


def test_extract_one_bad_field_rejects_whole_call(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {
        "source_id": "s1",
        "fields": [
            field("c_m_per_s", "integer", "299792458", "299 792 458 m/s"),
            field("r", "number", "6356.752", "radius (km) 6378.137"),
        ],
    }
    assert tools.execute("extract_fields", args) == {
        "ok": False, "error": "evidence_rejected", "failed_fields": ["r"],
    }


def test_extract_from_json_source(tools):
    tools.execute("fetch_url", {"url": URL_B})
    args = {"source_id": "s2", "fields": [field("prize_amount_sek", "integer", "121573", '"prizeAmount": 121573')]}
    assert tools.execute("extract_fields", args)["ok"] is True


# -- calculate ------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr, result",
    [
        ("100*2", "200"),
        ("200*1", "200"),
        ("299792458*2", "599584916"),
        ("6378.137 * 2", "12756.274"),
        ("121573/2", "60786.5"),
        ("2.50*2", "5"),
        ("(1+2)*3", "9"),
        ("1-3", "-2"),
        ("-0", "0"),
        ("0*-1", "0"),
        ("1/3", "0.3333333333333333333333333333"),
        ("2/3", "0.6666666666666666666666666667"),
        ("0.1+0.2", "0.3"),
        ("1000000*1000000", "1000000000000"),
        (".5+.5", "1"),
    ],
)
def test_calculate_results(expr, result):
    assert calculate(expr) == {"ok": True, "result": result}


@pytest.mark.parametrize("expr", ["2^3", "1e3", "abs(1)", "x+1", "", "()", "1 2", "1+", "(1", "1)", "1..2", "2**3", "1\t+1"])
def test_calculate_syntax(expr):
    assert calculate(expr) == {"ok": False, "error": "syntax"}


@pytest.mark.parametrize("expr", ["1/0", "0/0", "1/(2-2)"])
def test_calculate_division_by_zero(expr):
    assert calculate(expr) == {"ok": False, "error": "division_by_zero"}


def test_calculate_length_and_operator_limits():
    assert calculate("1" * 200)["ok"] is True
    assert calculate("1" * 201) == {"ok": False, "error": "invalid_arguments"}
    assert calculate("+".join(["1"] * 33))["ok"] is True  # 32 operators
    assert calculate("+".join(["1"] * 34)) == {"ok": False, "error": "invalid_arguments"}
    assert calculate(12) == {"ok": False, "error": "invalid_arguments"}


@pytest.mark.parametrize("args", [{}, {"expression": 1}, {"expression": "1", "x": 1}, "1+1"])
def test_calculate_tool_invalid_arguments(tools, args):
    assert tools.execute("calculate", args) == {"ok": False, "error": "invalid_arguments"}


# -- cite -------------------------------------------------------------------------


def test_cite_requires_successful_fetch_url(tools):
    args = {"url": URL_A, "evidence": "299 792 458 m/s", "field": "c_m_per_s"}
    assert tools.execute("cite", args)["error"] == "url_not_allowed"
    tools.execute("fetch_url", {"url": URL_A})
    assert tools.execute("cite", args) == {"ok": True, **args}
    final_args = dict(args, url=FINAL_A)
    assert tools.execute("cite", final_args)["ok"] is True
    assert tools.execute("cite", dict(args, url=URL_B))["error"] == "url_not_allowed"


def test_cite_field_must_be_answer_field(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"url": URL_A, "evidence": "6378.137", "field": "equatorial_radius_km"}
    assert tools.execute("cite", args)["error"] == "invalid_arguments"


def test_cite_evidence_must_be_in_text_prefix(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"url": URL_A, "evidence": "SI", "field": "c_m_per_s"}  # only in <title>
    assert tools.execute("cite", args)["error"] == "evidence_rejected"
    args = {"url": URL_A, "evidence": "   ", "field": "c_m_per_s"}
    assert tools.execute("cite", args)["error"] == "evidence_rejected"


def test_cite_evidence_beyond_model_text_prefix_is_rejected():
    body = b"a" * LIMITS["model_text_chars"] + b" tail evidence"
    rec = PrefetchRecord("t-si", URL_A, True, None, URL_A, "text/plain", sha256_ref(body), len(body), False)
    t = ItemTools(ITEM, LiveSnapshots([(rec, body)]))
    t.execute("fetch_url", {"url": URL_A})
    assert t.execute("cite", {"url": URL_A, "evidence": "tail evidence", "field": "c_m_per_s"})["error"] == "evidence_rejected"


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"url": URL_A, "evidence": "x"},
        {"url": URL_A, "evidence": "", "field": "c_m_per_s"},
        {"url": URL_A, "evidence": "x" * 401, "field": "c_m_per_s"},
        {"url": URL_A, "evidence": 3, "field": "c_m_per_s"},
    ],
)
def test_cite_invalid_arguments(tools, args):
    tools.execute("fetch_url", {"url": URL_A})
    assert tools.execute("cite", args)["error"] == "invalid_arguments"


def test_cite_limit_is_eight(tools):
    tools.execute("fetch_url", {"url": URL_A})
    args = {"url": URL_A, "evidence": "299 792 458 m/s", "field": "c_m_per_s"}
    for _ in range(8):
        assert tools.execute("cite", args)["ok"] is True
    assert tools.execute("cite", args) == {"ok": False, "error": "citation_limit"}
    assert len(tools.citations) == 8
