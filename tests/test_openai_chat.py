"""Production adapter (REQUIREMENTS §5.2): OpenAI-compatible Chat Completions
with tool / function calling. Offline: every request goes to a fake transport;
conftest fails any real socket use."""

from __future__ import annotations

import io
import json
import traceback
import urllib.error
import urllib.request

import pytest

from tool_agent_eval import openai_chat, runner
from tool_agent_eval.agent import (
    MODEL_ENV,
    PARSE_ERROR_MESSAGE,
    AdapterError,
    ConfigError,
    build_messages,
    agent_task,
    default_adapter,
)
from tool_agent_eval.openai_chat import (
    API_KEY_ENV,
    BASE_URL_ENV,
    DEFAULT_BASE_URL,
    USER_AGENT,
    OpenAIChatAdapter,
    adapter_from_env,
    reply_text,
    to_chat_messages,
    tool_definitions,
    urllib_transport,
)
from tool_agent_eval.tools import TOOL_NAMES

from agent_fakes import GOOD_SCRIPT, URL, FakePrefetch, item, write_suite

KEY = "sk-test-SECRET-0123456789abcdef"
MODEL = "gpt-test-model"
ENV = {MODEL_ENV: MODEL, API_KEY_ENV: KEY}
OFFICIAL_URL = "https://api.openai.com/v1/chat/completions"


class FakeTransport:
    """Records each request and returns the scripted (status, body) replies."""

    def __init__(self, responses=()):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "body": json.loads(body), "timeout": timeout})
        if len(self.calls) > len(self.responses):
            raise AssertionError("transport called more often than scripted")
        r = self.responses[len(self.calls) - 1]
        if isinstance(r, BaseException):
            raise r
        status, data = r
        return status, data if isinstance(data, bytes) else json.dumps(data).encode()


def tool_resp(name, arguments, *more_calls):
    args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    calls = [{"id": "native_1", "type": "function", "function": {"name": name, "arguments": args}}, *more_calls]
    return 200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": calls}}]}


def text_resp(text):
    return 200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}}]}


def script_as_native(script):
    """GOOD_SCRIPT-style replies as the responses a function-calling endpoint gives."""
    return [
        tool_resp(r["name"], r["arguments"]) if r["type"] == "tool" else text_resp(json.dumps(r))
        for r in script
    ]


def adapter(transport, env=ENV):
    a = adapter_from_env(env[MODEL_ENV], env)
    a._transport = transport
    return a


def task_messages(**overrides):
    return build_messages(agent_task(item(**overrides)))


# --------------------------------------------------------------------------
# Request shape: temperature 0, model, base URL
# --------------------------------------------------------------------------


def test_request_carries_temperature_0_and_model():
    t = FakeTransport([text_resp("{}")])
    adapter(t).complete(task_messages())
    (call,) = t.calls
    body = call["body"]
    assert body["temperature"] == 0 and type(body["temperature"]) is int
    assert "thinking" not in body
    assert body["model"] == MODEL
    assert call["headers"]["Authorization"] == f"Bearer {KEY}"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["headers"]["User-Agent"] == USER_AGENT


def test_flash_disables_thinking_so_temperature_zero_applies():
    t = FakeTransport(script_as_native(GOOD_SCRIPT))
    a = adapter(t, {**ENV, MODEL_ENV: "deepseek-flash", BASE_URL_ENV: "https://gateway.example.test"})
    a.complete(task_messages())
    (call,) = t.calls
    assert call["url"] == "https://gateway.example.test/chat/completions"
    body = call["body"]
    assert body["model"] == "deepseek-flash" and body["temperature"] == 0
    assert body["thinking"] == {"type": "disabled"}
    assert body["tools"] == tool_definitions(item()["allowed_tools"])


def test_every_request_carries_the_same_browser_user_agent():
    t = FakeTransport([text_resp("{}"), text_resp("{}")])
    a = adapter(t)
    a.complete(task_messages())
    a.complete(task_messages())
    agents = [c["headers"].get("User-Agent") for c in t.calls]
    assert agents == [USER_AGENT, USER_AGENT]
    assert USER_AGENT.startswith("Mozilla/5.0 ") and "Chrome/" in USER_AGENT
    assert not USER_AGENT.startswith("Python-urllib") and "urllib" not in USER_AGENT.lower()


@pytest.mark.parametrize("base", [None, "", "   ", "\t\n"])
def test_base_url_unset_or_blank_falls_back_to_official(base):
    env = dict(ENV) if base is None else {**ENV, BASE_URL_ENV: base}
    t = FakeTransport([text_resp("{}")])
    adapter(t, env).complete(task_messages())
    assert DEFAULT_BASE_URL == "https://api.openai.com/v1"
    assert t.calls[0]["url"] == OFFICIAL_URL


@pytest.mark.parametrize(
    "base, expected",
    [
        ("https://gateway.example.test/v1", "https://gateway.example.test/v1/chat/completions"),
        ("https://gateway.example.test/v1/", "https://gateway.example.test/v1/chat/completions"),
        (" http://localhost:8080/openai/v1 ", "http://localhost:8080/openai/v1/chat/completions"),
        ("https://gateway.example.test/v1/chat/completions", "https://gateway.example.test/v1/chat/completions"),
    ],
)
def test_base_url_from_env(base, expected):
    t = FakeTransport([text_resp("{}")])
    adapter(t, {**ENV, BASE_URL_ENV: base}).complete(task_messages())
    assert t.calls[0]["url"] == expected


@pytest.mark.parametrize("path", ["/v1/", "/v1/chat/completions"])
def test_base_url_query_is_preserved_after_the_completions_path(path):
    query = "?revision=preview&route=internal%2Ftest"
    t = FakeTransport([text_resp("{}")])
    a = adapter(t, {**ENV, BASE_URL_ENV: "https://gateway.example.test" + path + query})
    a.complete(task_messages())
    assert t.calls[0]["url"] == "https://gateway.example.test/v1/chat/completions" + query
    assert "internal" not in repr(a)


@pytest.mark.parametrize("base", ["ftp://example.test/v1", "example.test/v1", "https://"])
def test_bad_base_url_is_config_error(base):
    with pytest.raises(ConfigError) as e:
        adapter_from_env(MODEL, {**ENV, BASE_URL_ENV: base})
    assert BASE_URL_ENV in str(e.value) and KEY not in str(e.value)


def test_temperature_rejected_is_adapter_error_without_retry():
    body = {"error": {"message": "Unsupported value: 'temperature' does not support 0 with this model."}}
    t = FakeTransport([(400, body)])
    with pytest.raises(AdapterError) as e:
        adapter(t).complete(task_messages())
    assert "HTTP 400" in str(e.value) and "temperature" in str(e.value)
    assert len(t.calls) == 1 and t.calls[0]["body"]["temperature"] == 0


@pytest.mark.parametrize(
    "resp",
    [
        (200, b"not json"),
        (200, {"choices": []}),
        (200, {"choices": [{"message": None}]}),
        (200, {"error": {"message": "invalid request"}}),
        (501, b""),
    ],
)
def test_bad_responses_are_adapter_errors(resp):
    t = FakeTransport([resp])
    with pytest.raises(AdapterError):
        adapter(t).complete(task_messages())
    assert len(t.calls) == 1  # none of these is retried


# --------------------------------------------------------------------------
# Tool definitions
# --------------------------------------------------------------------------


def test_tools_are_the_four_repository_tools_filtered_by_allowed_tools():
    t = FakeTransport([text_resp("{}"), text_resp("{}")])
    a = adapter(t)
    a.complete(task_messages())
    a.complete(task_messages(allowed_tools=["fetch_url", "cite"]))
    names = [[d["function"]["name"] for d in c["body"]["tools"]] for c in t.calls]
    assert names == [list(TOOL_NAMES), ["fetch_url", "cite"]]
    for d in t.calls[0]["body"]["tools"]:
        assert d["type"] == "function" and d["function"]["parameters"]["type"] == "object"
    assert [d["function"]["name"] for d in tool_definitions()] == list(TOOL_NAMES)
    assert tool_definitions(["fetch_url", "made_up_tool"]) == tool_definitions(["fetch_url"])


# --------------------------------------------------------------------------
# Mapping: loop messages <-> native tool_calls
# --------------------------------------------------------------------------


def test_outgoing_tool_json_and_tool_result_become_tool_call_pairs():
    fetch = GOOD_SCRIPT[0]
    calc = GOOD_SCRIPT[2]
    fetch_result = json.dumps({"ok": True, "source_id": "s1", "text": "Radius 6378.137 km"})
    calc_result = json.dumps({"ok": True, "result": "12756.274"})
    loop = [
        *task_messages(),
        {"role": "assistant", "content": json.dumps(fetch)},
        {"role": "tool", "content": fetch_result},
        {"role": "assistant", "content": "not json"},
        {"role": "user", "content": PARSE_ERROR_MESSAGE},
        {"role": "assistant", "content": json.dumps(calc)},
        {"role": "tool", "content": calc_result},
        {"role": "assistant", "content": '{"type": "final", "fields": {}}'},
        {"role": "user", "content": "Your final answer was not structurally valid"},
    ]
    t = FakeTransport([text_resp("{}")])
    adapter(t).complete(loop)
    sent = t.calls[0]["body"]["messages"]

    assert [m["role"] for m in sent] == [m["role"] for m in loop]  # no role rewritten
    assert sent[0] == loop[0] and sent[1] == loop[1]
    assert sent[2] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "fetch_url", "arguments": json.dumps(fetch["arguments"])}}
        ],
    }
    assert sent[3] == {"role": "tool", "tool_call_id": "call_1", "content": fetch_result}
    # The parse failure and its correction stay plain assistant / user text.
    assert sent[4] == {"role": "assistant", "content": "not json"}
    assert sent[5] == {"role": "user", "content": PARSE_ERROR_MESSAGE}
    assert sent[6]["tool_calls"][0]["id"] == "call_2"
    assert json.loads(sent[6]["tool_calls"][0]["function"]["arguments"]) == calc["arguments"]
    assert sent[7] == {"role": "tool", "tool_call_id": "call_2", "content": calc_result}
    assert sent[8]["content"] == loop[8]["content"] and "tool_calls" not in sent[8]
    assert sent[9] == loop[9]


def test_tool_message_without_a_preceding_tool_call_is_not_rewritten():
    with pytest.raises(AdapterError):
        to_chat_messages([{"role": "user", "content": "x"}, {"role": "tool", "content": "{}"}])


def test_native_tool_calls_become_section_5_2_tool_json():
    second = {"id": "native_2", "type": "function", "function": {"name": "cite", "arguments": "{}"}}
    t = FakeTransport([tool_resp("fetch_url", {"url": URL}, second)])
    text = adapter(t).complete(task_messages())
    # Only the first call is serialised: one JSON object per step.
    assert json.loads(text) == {"type": "tool", "name": "fetch_url", "arguments": {"url": URL}}


def test_unparseable_native_arguments_are_kept_and_round_trip():
    text = reply_text({"tool_calls": [{"function": {"name": "calculate", "arguments": "{bad"}}]})
    assert json.loads(text) == {"type": "tool", "name": "calculate", "arguments": "{bad"}
    sent = to_chat_messages(
        [{"role": "assistant", "content": text}, {"role": "tool", "content": '{"ok": false}'}]
    )
    assert sent[0]["tool_calls"][0]["function"] == {"name": "calculate", "arguments": "{bad"}


def test_ambiguous_native_arguments_are_not_silently_rewritten():
    raw = '{"expression":"1", "expression":"2"}'
    reply = reply_text({"tool_calls": [{"function": {"name": "calculate", "arguments": raw}}]})
    assert json.loads(reply)["arguments"] == raw


def test_plain_content_is_returned_unchanged():
    final = '{"type": "final", "fields": {"radius_km": "6378.137"}}'
    t = FakeTransport([text_resp(final), text_resp("```json\n{}\n```"), (200, {"choices": [{"message": {"content": None}}]})])
    a = adapter(t)
    assert a.complete(task_messages()) == final
    assert a.complete(task_messages()) == "```json\n{}\n```"
    assert a.complete(task_messages()) == ""


# --------------------------------------------------------------------------
# Missing configuration: exit 3, no run directory, no prefetch
# --------------------------------------------------------------------------


def _run(tmp_path, monkeypatch, environ, transport=None, fetch=None):
    transport = transport or FakeTransport()
    monkeypatch.setattr(openai_chat, "default_transport", transport)
    fetch = fetch or FakePrefetch()
    suite = write_suite(tmp_path, [item()])
    out, err = io.StringIO(), io.StringIO()
    rc = runner.main(
        ["--suite", str(suite)], environ=environ, prefetch_fn=fetch, runs_dir=tmp_path / "runs", out=out, err=err
    )
    return rc, out.getvalue(), err.getvalue(), transport, fetch


@pytest.mark.parametrize(
    "environ, missing",
    [
        ({MODEL_ENV: MODEL}, API_KEY_ENV),
        ({MODEL_ENV: MODEL, API_KEY_ENV: ""}, API_KEY_ENV),
        ({MODEL_ENV: MODEL, API_KEY_ENV: "  \t"}, API_KEY_ENV),
        ({API_KEY_ENV: KEY}, MODEL_ENV),
        ({API_KEY_ENV: KEY, MODEL_ENV: ""}, MODEL_ENV),
        ({API_KEY_ENV: KEY, MODEL_ENV: "   "}, MODEL_ENV),
        ({}, MODEL_ENV),
    ],
)
def test_missing_config_exits_3_before_run_dir_and_prefetch(tmp_path, monkeypatch, environ, missing):
    rc, out, err, transport, fetch = _run(tmp_path, monkeypatch, environ)
    assert rc == 3 and "configuration error" in err and missing in err
    assert not (tmp_path / "runs").exists()
    assert fetch.calls == [] and transport.calls == []
    assert out == "" and KEY not in err


@pytest.mark.parametrize("setting,value", [
    pytest.param(MODEL_ENV, KEY, id="key-in-model"),
    pytest.param(BASE_URL_ENV, "https://gateway.example.test/" + KEY, id="key-in-endpoint"),
    (BASE_URL_ENV, "https://[broken"),
    (BASE_URL_ENV, "https://:443"),
    (BASE_URL_ENV, "https://gateway.example.test:bad"),
    (BASE_URL_ENV, "https://gateway.example.test:65536"),
    (BASE_URL_ENV, "https://gate way.example.test/v1"),
    (BASE_URL_ENV, "https://gateway.example.test/v1#path"),
    (BASE_URL_ENV, "https://user:password@gateway.example.test/v1"),
    (API_KEY_ENV, "invalid\nheader"),
    (API_KEY_ENV, "粘贴密钥到这里"),
])
def test_invalid_endpoint_or_misplaced_key_stops_before_fetch(tmp_path, monkeypatch, setting, value):
    rc, out, err, transport, fetch = _run(tmp_path, monkeypatch, {**ENV, setting: value})
    assert rc == 3 and setting in err and KEY not in out + err and value not in out + err
    assert not transport.calls and not fetch.calls and not (tmp_path / "runs").exists()


# --------------------------------------------------------------------------
# End to end through the runner, and the key never leaks
# --------------------------------------------------------------------------


def _all_run_text(tmp_path):
    return "".join(
        p.read_text(encoding="utf-8", errors="replace") for p in (tmp_path / "runs").rglob("*") if p.is_file()
    )


def test_runner_with_production_adapter_end_to_end(tmp_path, monkeypatch):
    transport = FakeTransport(script_as_native(GOOD_SCRIPT))
    rc, out, err, transport, fetch = _run(tmp_path, monkeypatch, ENV, transport)
    assert rc == 0, err
    (run_dir,) = [d for d in (tmp_path / "runs").iterdir() if d.is_dir()]
    report = json.loads((run_dir / "report.json").read_text())
    assert report["model"] == MODEL and report["temperature"] == 0
    (res,) = report["items"]
    assert res["final_fields"] is not None and res["pass"] is True
    assert [c["name"] for c in res["tool_calls"]] == list(TOOL_NAMES)

    assert len(transport.calls) == 5
    assert all(c["body"]["temperature"] == 0 and c["body"]["model"] == MODEL for c in transport.calls)
    assert all(c["url"] == OFFICIAL_URL for c in transport.calls)
    last = transport.calls[-1]["body"]["messages"]
    tool_msgs = [m for m in last if m["role"] == "tool"]
    calls = [m["tool_calls"][0] for m in last if m.get("tool_calls")]
    assert len(tool_msgs) == len(calls) == 4
    assert [m["tool_call_id"] for m in tool_msgs] == [c["id"] for c in calls]
    assert [c["function"]["name"] for c in calls] == list(TOOL_NAMES)

    assert KEY not in out + err + _all_run_text(tmp_path)


def test_key_redacted_when_transport_error_contains_it(tmp_path, monkeypatch):
    boom = RuntimeError(f"connect failed; headers={{'Authorization': 'Bearer {KEY}'}} key={KEY}")
    rc, out, err, transport, _ = _run(tmp_path, monkeypatch, ENV, FakeTransport([boom]))
    assert rc == 3 and "runner error" in err and "RuntimeError" in err
    assert KEY not in out + err + _all_run_text(tmp_path)
    assert not (tmp_path / "runs" / "LATEST").exists()
    (run_dir,) = (tmp_path / "runs").iterdir()
    assert json.loads((run_dir / "report.json").read_text())["complete"] is False


def test_escaped_invalid_final_does_not_corrupt_report(tmp_path, monkeypatch):
    invalid = r'{"type":"final","fields":{"radius_km":"3","diameter_km":"\ud800"}}'
    t = FakeTransport([text_resp(invalid), *script_as_native(GOOD_SCRIPT)])
    rc, _, err, *_ = _run(tmp_path, monkeypatch, ENV, t)
    assert rc == 0, err
    assert len(t.calls) == 6 and t.calls[1]["body"]["messages"][-1]["content"] == PARSE_ERROR_MESSAGE
    report, = (tmp_path / "runs").glob("*/report.json")
    assert json.loads(report.read_bytes())["items"][0]["final_fields"] == GOOD_SCRIPT[-1]["fields"]


def test_broken_outer_message_is_an_adapter_error_before_next_request(tmp_path, monkeypatch):
    t = FakeTransport([tool_resp("\ud800", {})])
    rc, _, err, *_ = _run(tmp_path, monkeypatch, ENV, t)
    assert rc == 3 and len(t.calls) == 1 and "response" in err
    assert "UnicodeEncodeError" not in err and not (tmp_path / "runs" / "LATEST").exists()


def test_key_redacted_from_http_error_body(tmp_path, monkeypatch):
    body = {"error": {"message": f"Incorrect API key provided: {KEY}. Authorization: Bearer {KEY}"}}
    rc, out, err, *_ = _run(tmp_path, monkeypatch, ENV, FakeTransport([(401, body)]))
    assert rc == 3 and "HTTP 401" in err and "[REDACTED]" in err
    assert KEY not in out + err + _all_run_text(tmp_path)


@pytest.mark.parametrize("echo", ["final", "escaped_final", "native_tool"])
def test_successful_response_echoing_key_never_reaches_the_agent(tmp_path, monkeypatch, echo):
    if echo == "native_tool":
        replies = [tool_resp("calculate", {"expression": KEY})]
    else:
        value = KEY if echo == "final" else KEY.replace("s", r"\u0073")
        final = json.dumps(GOOD_SCRIPT[-1]).replace(GOOD_SCRIPT[-1]["fields"]["radius_km"], value)
        replies = script_as_native(GOOD_SCRIPT[:-1]) + [text_resp(final)]
    rc, out, err, transport, _ = _run(tmp_path, monkeypatch, ENV, FakeTransport(replies))
    assert rc == 3 and "credential" in err and len(transport.calls) == len(replies)
    assert KEY not in out + err + _all_run_text(tmp_path)
    assert all(KEY not in str(c["body"]) for c in transport.calls)
    (run_dir,) = (tmp_path / "runs").iterdir()
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["complete"] is report["official"] is False and report["items"] == []


@pytest.mark.parametrize("before_cut", [12, 20, len(KEY) - 1])
def test_key_straddling_error_detail_cut_leaves_no_prefix(tmp_path, monkeypatch, before_cut):
    # The key starts ``before_cut`` characters before the 300-character detail cut, so
    # truncating before redacting would leave a key prefix that ``replace`` cannot match.
    lead = "Incorrect API key provided: "
    start = openai_chat._ERROR_DETAIL_CHARS - before_cut
    message = lead + "x" * (start - len(lead)) + KEY + " end"
    assert message.index(KEY) == start
    body = {"error": {"message": message}}
    leaks = (KEY, KEY[:12])

    with pytest.raises(AdapterError) as e:
        adapter(FakeTransport([(401, body)])).complete(task_messages())
    text = "".join(traceback.format_exception(e.value))
    assert "HTTP 401" in text and "[REDACTED]" in text
    assert not any(leak in text for leak in leaks)

    rc, out, err, *_ = _run(tmp_path, monkeypatch, ENV, FakeTransport([(401, body)]))
    assert rc == 3 and "HTTP 401" in err and "[REDACTED]" in err
    seen = out + err + _all_run_text(tmp_path)
    assert not any(leak in seen for leak in leaks)


def test_adapter_exception_text_and_repr_have_no_key():
    a = adapter(FakeTransport([ValueError(f"oops {KEY}")]))
    assert KEY not in repr(a) and KEY not in str(vars(a).get("model"))
    with pytest.raises(AdapterError) as e:
        a.complete(task_messages())
    assert e.value.__cause__ is None and e.value.__suppress_context__
    assert KEY not in "".join(traceback.format_exception(e.value))
    assert KEY not in default_adapter(MODEL, ENV).__repr__()


# --------------------------------------------------------------------------
# The standard-library transport (opener or socket replaced: no network)
# --------------------------------------------------------------------------


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def test_urllib_transport_posts_and_returns_http_errors(monkeypatch):
    seen = []

    def fake_open(req, timeout):
        seen.append((req, timeout))
        if len(seen) == 2:
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error": "no"}'))
        return _Resp(b'{"ok": 1}')

    monkeypatch.setattr(openai_chat, "_open", fake_open)
    headers = {"Authorization": "Bearer k", "Content-Type": "application/json", "User-Agent": USER_AGENT}
    assert urllib_transport(OFFICIAL_URL, headers, b"{}", 7) == (200, b'{"ok": 1}')
    assert urllib_transport(OFFICIAL_URL, headers, b"{}", 7) == (401, b'{"error": "no"}')
    req, timeout = seen[0]
    assert req.get_method() == "POST" and req.full_url == OFFICIAL_URL and req.data == b"{}" and timeout == 7
    assert req.get_header("Authorization") == "Bearer k"
    # urllib.request.Request stores header names via str.capitalize().
    assert req.get_header("User-agent") == USER_AGENT


@pytest.mark.parametrize("target", ["https://other.example.test/", "http://api.openai.com/"])
def test_model_credential_stays_on_the_configured_request(monkeypatch, target):
    def fake_open(req, timeout):
        assert req.get_header("Authorization") == f"Bearer {KEY}"
        redirect = urllib.request.HTTPRedirectHandler().redirect_request(req, None, 302, "Found", {}, target)
        assert not redirect.has_header("Authorization")
        return _Resp(b"{}")

    monkeypatch.setattr(openai_chat, "_open", fake_open)
    urllib_transport(OFFICIAL_URL, {"Authorization": f"Bearer {KEY}"}, b"{}", 7)


def test_adapter_through_urllib_transport_sends_browser_user_agent(monkeypatch):
    """The real ``urllib_transport`` (its opener call faked): the ``Request`` built
    for the adapter carries ``USER_AGENT``, so urllib's opener never adds its
    default ``Python-urllib/3.x`` (it only fills in a missing User-agent)."""
    seen = []

    def fake_open(req, timeout):
        seen.append(req)
        return _Resp(json.dumps(text_resp("{}")[1]).encode())

    monkeypatch.setattr(openai_chat, "_open", fake_open)
    a = adapter_from_env(MODEL, ENV)
    assert a._transport is None  # the official default transport is used
    a.complete(task_messages())
    (req,) = seen
    assert req.has_header("User-agent") and req.get_header("User-agent") == USER_AGENT
    assert req.get_header("User-Agent") is None  # urllib's own key spelling, asserted as is

    # What urllib's opener would put on the wire: no default UA is added.
    opener = urllib.request.build_opener()
    assert any(k == "User-agent" and v.startswith("Python-urllib") for k, v in opener.addheaders)
    handler = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler))
    handler.do_request_(req)
    agents = [v for k, v in req.header_items() if k.lower() == "user-agent"]
    assert agents == [USER_AGENT]


def test_default_transport_is_urllib():
    assert openai_chat.default_transport is urllib_transport
    assert OpenAIChatAdapter(MODEL, KEY).url == OFFICIAL_URL
