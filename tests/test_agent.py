"""Agent loop (REQUIREMENTS §5.2). Scripted adapter, injected prefetch records."""

from __future__ import annotations

import json
import threading
import time

import pytest

from tool_agent_eval.agent import (
    CONTRACT_ERROR_MESSAGE,
    PARSE_ERROR_MESSAGE,
    AdapterError,
    agent_task,
    parse_reply,
    run_agent,
)
from tool_agent_eval.grader import grade
from tool_agent_eval.tools import LIMITS, ItemTools, LiveSnapshots

from agent_fakes import GOOD_SCRIPT, URL, FakeClock, ScriptedAdapter, item, ok_prefetch


def _tools(it, body=None, content_type="text/html; charset=utf-8"):
    entries = [ok_prefetch(it["id"], u, **({"body": body} if body else {}), content_type=content_type) for u in it["source_urls"]]
    return ItemTools(it, LiveSnapshots(entries))


def _run(replies, it=None, **kw):
    it = it or item()
    tools = _tools(it)
    adapter = ScriptedAdapter(replies)
    res = run_agent(agent_task(it), tools, adapter, **kw)
    return res, tools, adapter, it


def test_good_script_reaches_valid_final_and_passes():
    res, tools, adapter, it = _run(GOOD_SCRIPT)
    assert res.final_fields == {"radius_km": "6378.137", "diameter_km": "12756.274"}
    assert res.steps == 5 and not res.timeout and not res.invalid_final_submitted
    assert [c["name"] for c in tools.trace] == ["fetch_url", "extract_fields", "calculate", "cite"]
    assert all(c["ok"] for c in tools.trace)
    assert [c["step"] for c in tools.trace] == [1, 2, 3, 4]
    g = grade(it, res.final_fields, tools.trace, timeout=res.timeout)
    assert g.passed, g


def test_conversation_shape_and_tool_messages():
    res, tools, adapter, it = _run(GOOD_SCRIPT)
    first = adapter.calls[0]
    assert [m["role"] for m in first] == ["system", "user"]
    last = adapter.calls[-1]
    roles = [m["role"] for m in last]
    assert roles == ["system", "user"] + ["assistant", "tool"] * 4
    tool_msgs = [json.loads(m["content"]) for m in last if m["role"] == "tool"]
    assert all("ok" in t for t in tool_msgs)
    assert tool_msgs[0]["source_id"] == "s1" and "text" in tool_msgs[0]
    assert tool_msgs[2] == {"ok": True, "result": "12756.274"}


def test_unparseable_reply_costs_a_step_and_adds_user_message():
    replies = ["not json at all", "```json\n" + json.dumps(GOOD_SCRIPT[0]) + "\n```", *GOOD_SCRIPT]
    res, tools, adapter, _ = _run(replies)
    assert res.steps == 7
    assert res.final_fields is not None
    third_call = adapter.calls[2]
    assert third_call[-4:] == [
        {"role": "assistant", "content": "not json at all"},
        {"role": "user", "content": PARSE_ERROR_MESSAGE},
        {"role": "assistant", "content": "```json\n" + json.dumps(GOOD_SCRIPT[0]) + "\n```"},
        {"role": "user", "content": PARSE_ERROR_MESSAGE},
    ]
    assert [e["kind"] for e in res.events[:2]] == ["parse_error", "parse_error"]


@pytest.mark.parametrize("text", ["", "[1, 2]", '"final"', "{} {}", '{"type": "final"', "42"])
def test_parse_reply_needs_exactly_one_object(text):
    assert parse_reply(text) is None


def test_parse_reply_accepts_surrounding_whitespace():
    assert parse_reply('  {"type": "final", "fields": {}}\n') == {"type": "final", "fields": {}}


def test_json_escapes_preserve_a_valid_non_bmp_character():
    assert parse_reply(r'{"label":"\ud83d\udcbe"}') == {"label": "\U0001f4be"}


@pytest.mark.parametrize("reply", [
    r'{"type":"final","fields":{"radius_km":"3","diameter_km":"\ud800"}}',
    '{"type":"tool","name":NaN,"arguments":{}}',
    '{"type":"tool","name":1e500,"arguments":{}}',
    '{"type":"tool","name":"fetch_url","name":"cite","arguments":{}}',
], ids=["surrogate", "nan", "overflow", "duplicate-key"])
def test_unusable_json_gets_one_correction_without_a_tool_call(reply):
    res, tools, adapter, _ = _run([reply, *GOOD_SCRIPT])
    assert res.steps == 6 and res.final_fields == GOOD_SCRIPT[-1]["fields"]
    assert res.events[0]["kind"] == "parse_error"
    assert adapter.calls[1][-1] == {"role": "user", "content": PARSE_ERROR_MESSAGE}
    assert [c["step"] for c in tools.trace] == [2, 3, 4, 5]


def test_unknown_type_is_a_contract_error_step():
    replies = [{"type": "answer", "fields": {}}, *GOOD_SCRIPT]
    res, _, adapter, _ = _run(replies)
    assert res.steps == 6 and res.final_fields is not None
    assert adapter.calls[1][-1] == {"role": "user", "content": CONTRACT_ERROR_MESSAGE}


@pytest.mark.parametrize(
    "fields",
    [
        {"radius_km": "6378.137"},  # missing key
        {"radius_km": "6378.137", "diameter_km": 12756.274},  # not a string
        {"radius_km": "6378.137", "diameter_km": "12756.274", "extra": "x"},  # extra key
        ["6378.137", "12756.274"],
        None,
    ],
)
def test_invalid_final_is_recorded_and_loop_continues(fields):
    replies = [*GOOD_SCRIPT[:4], {"type": "final", "fields": fields}, GOOD_SCRIPT[4]]
    res, tools, adapter, it = _run(replies)
    assert res.invalid_final_submitted
    assert res.final_fields == GOOD_SCRIPT[4]["fields"]
    assert res.steps == 6
    assert "not structurally valid" in adapter.calls[-1][-1]["content"]


def test_invalid_final_only_gives_no_answer_schema_invalid():
    replies = [*GOOD_SCRIPT[:4]] + [{"type": "final", "fields": {"radius_km": 1}}] * 4
    res, tools, _, it = _run(replies)
    assert res.final_fields is None and res.invalid_final_submitted and res.steps == 8
    g = grade(it, res.final_fields, tools.trace, timeout=res.timeout, invalid_final_submitted=True)
    assert (g.failure_type, g.detail_code) == ("no_answer", "schema_invalid")


def test_stops_after_max_steps():
    replies = [{"type": "tool", "name": "calculate", "arguments": {"expression": "1+1"}}] * 8
    res, tools, adapter, it = _run(replies)
    assert LIMITS["max_steps"] == 8
    assert res.steps == 8 and len(adapter.calls) == 8
    assert res.final_fields is None and not res.timeout
    g = grade(it, None, tools.trace, timeout=res.timeout)
    assert g.failure_type == "no_answer" and g.detail_code is None


def test_wall_clock_timeout_ends_item():
    clock = FakeClock()

    def slow(reply):
        def f(messages):
            clock.t += 50
            return json.dumps(reply)

        return f

    replies = [slow(GOOD_SCRIPT[0]), slow(GOOD_SCRIPT[1]), slow(GOOD_SCRIPT[2]), slow(GOOD_SCRIPT[3])]
    res, tools, adapter, it = _run(replies, clock=clock)
    # 50 s, 100 s fine; the third reply arrives at 150 s and is discarded.
    assert res.timeout and res.steps == 2 and len(adapter.calls) == 3
    assert [c["name"] for c in tools.trace] == ["fetch_url", "extract_fields"]
    g = grade(it, res.final_fields, tools.trace, timeout=res.timeout)
    assert (g.failure_type, g.detail_code) == ("no_answer", "timeout")


def test_in_flight_adapter_call_is_not_cut_off_at_the_deadline():
    """§5.2 M1: the loop waits for an in-flight call, then discards a late reply."""
    returned = threading.Event()

    class Slow:
        model = "slow"

        def complete(self, messages):
            time.sleep(0.3)  # real time, well past the 0.05 s item clock
            returned.set()
            return json.dumps(GOOD_SCRIPT[4])

    it = item()
    res = run_agent(agent_task(it), _tools(it), Slow(), item_timeout_s=0.05)
    assert returned.is_set()  # run_agent did not return before the call did
    assert res.timeout and res.steps == 0 and res.final_fields is None


def test_adapter_exception_is_adapter_error():
    class Boom:
        model = "boom"

        def complete(self, messages):
            raise RuntimeError("upstream down")

    it = item()
    with pytest.raises(AdapterError):
        run_agent(agent_task(it), _tools(it), Boom())


def test_non_text_reply_is_adapter_error():
    class Bad:
        model = "bad"

        def complete(self, messages):
            return {"type": "final"}

    it = item()
    with pytest.raises(AdapterError):
        run_agent(agent_task(it), _tools(it), Bad())


def test_disallowed_tool_is_not_executed_and_counted():
    it = item(allowed_tools=["fetch_url", "extract_fields", "cite"], require_tools=["fetch_url", "extract_fields", "cite"])
    it["answer_fields"] = [it["answer_fields"][0]]
    it["gold"] = {"answer": {"radius_km": "6378.137"}}
    replies = [
        GOOD_SCRIPT[0],
        GOOD_SCRIPT[1],
        {"type": "tool", "name": "calculate", "arguments": {"expression": "1+1"}},
        {"type": "tool", "name": "search", "arguments": {"q": "x"}},
        GOOD_SCRIPT[3],
        {"type": "final", "fields": {"radius_km": "6378.137"}},
    ]
    res, tools, adapter, _ = _run(replies, it=it)
    assert tools.disallowed_calls == 2
    disallowed = [json.loads(m["content"]) for m in adapter.calls[-1] if m["role"] == "tool"][2:4]
    assert disallowed == [{"ok": False, "error": "disallowed"}] * 2
    assert grade(it, res.final_fields, tools.trace).failure_type == "disallowed_tool"


def test_fetch_text_sent_to_model_is_capped_at_model_text_chars():
    it = item()
    body = ("word " * 20000).encode()
    tools = _tools(it, body=body, content_type="text/plain")
    adapter = ScriptedAdapter([GOOD_SCRIPT[0], {"type": "final", "fields": {"radius_km": "1", "diameter_km": "2"}}])
    run_agent(agent_task(it), tools, adapter)
    fetched = json.loads(adapter.calls[1][-1]["content"])
    assert fetched["ok"] is True and fetched["text_truncated"] is True
    assert len(fetched["text"]) == LIMITS["model_text_chars"] == 32000


def test_fetch_url_never_touches_the_network_and_reads_prefetch_record():
    # conftest blocks sockets; a URL outside source_urls is refused by the tool.
    replies = [
        {"type": "tool", "name": "fetch_url", "arguments": {"url": "https://example.org/not-listed"}},
        GOOD_SCRIPT[0],
        GOOD_SCRIPT[0],
        {"type": "final", "fields": {"radius_km": "1", "diameter_km": "2"}},
    ]
    res, tools, adapter, _ = _run(replies)
    assert [(c["ok"], c["error"]) for c in tools.trace] == [(False, "url_not_allowed"), (True, None), (True, None)]
    a, b = [json.loads(m["content"]) for m in adapter.calls[-1] if m["role"] == "tool"][1:]
    assert a == b  # same prefetch record both times


class _Guarded(dict):
    """Item mapping that fails the test if forbidden keys are read."""

    FORBIDDEN = {"id", "gold", "scoring", "require_tools", "min_citations", "notes", "example"}

    def __getitem__(self, key):
        assert key not in self.FORBIDDEN, f"agent read {key!r}"
        return super().__getitem__(key)

    def get(self, key, default=None):
        assert key not in self.FORBIDDEN, f"agent read {key!r}"
        return super().get(key, default)

    def __iter__(self):
        raise AssertionError("agent iterated the whole item")

    def items(self):
        raise AssertionError("agent iterated the whole item")

    def keys(self):
        raise AssertionError("agent iterated the whole item")

    def values(self):
        raise AssertionError("agent iterated the whole item")


def test_agent_task_reads_only_visible_fields():
    it = item(example=False)
    task = agent_task(_Guarded(it))
    assert task.question == it["question"]
    assert task.source_urls == (URL,)
    assert [f["computed"] for f in task.answer_fields] == [False, True]
    assert set(task.answer_fields[0]) == {"name", "type", "description", "computed"}


def test_loop_result_independent_of_hidden_fields():
    a, *_ = _run(GOOD_SCRIPT)
    hidden = item(gold={"answer": {"radius_km": "0", "diameter_km": "0"}, "extracted": {"x": "1"}},
                  scoring={"method": "field_set", "pass_threshold": 0.5}, notes="changed", min_citations=3)
    b, *_ = _run(GOOD_SCRIPT, it=hidden)
    assert a.final_fields == b.final_fields and a.events == b.events
