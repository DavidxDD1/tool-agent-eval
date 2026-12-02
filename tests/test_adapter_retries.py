"""Bounded transient retries of the production adapter (REQUIREMENTS §5.2, §7.1).

Offline: requests go to a scripted fake transport, or through the real
``urllib_transport`` with the socket layer faked. Backoff waits and the wall
clock are injected; nothing sleeps for real.
"""

from __future__ import annotations

import http.client
import io
import json
import socket
import traceback
import urllib.error

import pytest

from tool_agent_eval import openai_chat, runner
from tool_agent_eval.agent import (
    MODEL_ENV,
    AdapterError,
    AdapterTimeout,
    agent_task,
    build_messages,
    run_agent,
)
from tool_agent_eval.openai_chat import (
    API_KEY_ENV,
    RETRY_BACKOFF_S,
    RETRY_STATUSES,
    OpenAIChatAdapter,
    TransientConnectionError,
    urllib_transport,
)
from tool_agent_eval.tools import LIMITS, ItemTools

from agent_fakes import GOOD_SCRIPT, FakePrefetch, frozen_items, item, write_frozen_suite, write_suite

KEY = "sk-test-SECRET-0123456789abcdef"
MODEL = "gpt-test-model"
ENV = {MODEL_ENV: MODEL, API_KEY_ENV: KEY}
URL = "https://api.openai.com/v1/chat/completions"
BUDGET = LIMITS["item_timeout_s"]


def text_resp(text):
    return 200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}}]}


def tool_resp(name, arguments):
    call = {"id": "n1", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
    return 200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]}}]}


def native(script):
    return [tool_resp(r["name"], r["arguments"]) if r["type"] == "tool" else text_resp(json.dumps(r)) for r in script]


class Clock:
    """Fake monotonic clock; ``sleep`` advances it and records the wait."""

    def __init__(self, t=500.0):
        self.t = t
        self.sleeps: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class Transport:
    """Scripted replies. An entry is (status, body), an exception, or a callable
    returning either. ``cost`` seconds of fake clock pass per request."""

    def __init__(self, responses, clock=None, cost=0.0):
        self.responses = list(responses)
        self.clock = clock
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "raw": body, "timeout": timeout})
        if len(self.calls) > len(self.responses):
            raise AssertionError("transport called more often than scripted")
        if self.clock is not None:
            self.clock.t += self.cost
        r = self.responses[len(self.calls) - 1]
        if callable(r) and not isinstance(r, type):
            r = r()
        if isinstance(r, BaseException):
            raise r
        status, data = r
        return status, data if isinstance(data, bytes) else json.dumps(data).encode()

    @property
    def bodies(self):
        return [c["raw"] for c in self.calls]


def make_adapter(transport, clock=None):
    clock = clock or Clock()
    return OpenAIChatAdapter(MODEL, KEY, transport=transport, clock=clock, sleep=clock.sleep), clock


def messages():
    return build_messages(agent_task(item()))


def call(adapter, budget=BUDGET):
    records: list[dict] = []
    try:
        return adapter.complete_within(messages(), budget, records.append), records
    finally:
        call.records = records


OVERLOADED_BODIES = [
    {"error": {"message": "The servers are currently overloaded, please try again later."}},
    {"error": {"message": "Upstream overloaded", "type": "server_error"}},
    {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    {"error": {"message": "try later", "code": "server_overloaded"}},
    {"error": {"message": "上游服务过载，请稍后再试"}},
]


# --------------------------------------------------------------------------
# What is retried
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(RETRY_STATUSES))
def test_retryable_status_then_success(status):
    assert RETRY_STATUSES == {429, 500, 502, 503, 504}
    t = Transport([(status, {"error": {"message": "busy"}}), text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and len(t.calls) == 2 and clock.sleeps == [2]
    assert records == [
        {"attempt": 1, "status": status, "error": f"HTTP {status}: busy", "outcome": "retry", "backoff_s": 2}
    ]


@pytest.mark.parametrize("kind", ["connect_timeout", "connection_reset"])
def test_connection_timeout_or_reset_then_success(kind):
    t = Transport([TransientConnectionError(kind, "boom"), text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [2]
    assert records[0]["status"] is None and records[0]["error"].startswith(kind)


@pytest.mark.parametrize("body", OVERLOADED_BODIES)
def test_2xx_overloaded_error_object_then_success(body):
    t = Transport([(200, body), text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [2]
    assert records[0]["status"] == 200 and records[0]["error"].startswith("HTTP 200 error object")


def test_every_attempt_sends_identical_bytes_with_temperature_0():
    t = Transport([(503, b""), (429, b""), TransientConnectionError("connection_reset"), text_resp("ok")])
    a, clock = make_adapter(t)
    assert call(a)[0] == "ok"
    assert len(t.calls) == 4 and clock.sleeps == list(RETRY_BACKOFF_S) == [2, 5, 15]
    assert len(set(t.bodies)) == 1
    body = json.loads(t.bodies[0])
    assert body["temperature"] == 0 and type(body["temperature"]) is int
    assert body["model"] == MODEL and body["messages"] and body["tools"]
    assert all(c["headers"] == t.calls[0]["headers"] for c in t.calls)


def test_retries_exhausted_is_adapter_error_after_three_retries():
    t = Transport([(503, {"error": {"message": "unavailable"}})] * 4)
    a, clock = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert len(t.calls) == 4 and clock.sleeps == [2, 5, 15]
    assert "after 4 attempts" in str(e.value) and "3 retries exhausted" in str(e.value) and "HTTP 503" in str(e.value)
    assert [r["outcome"] for r in call.records] == ["retry", "retry", "retry", "exhausted"]
    assert [r["attempt"] for r in call.records] == [1, 2, 3, 4]
    assert [r["backoff_s"] for r in call.records] == [2, 5, 15, None]
    assert e.value.attempts == tuple(
        {"attempt": n, "status": 503, "error": "HTTP 503: unavailable"} for n in (1, 2, 3, 4)
    )


def test_retry_after_header_is_ignored(monkeypatch):
    """A 429 with ``Retry-After: 60`` through the real urllib transport still waits 2 s."""
    seen = []

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def fake_open(req, timeout):
        seen.append(req.data)
        if len(seen) == 1:
            hdrs = http.client.HTTPMessage()
            hdrs["Retry-After"] = "60"
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"{}"))
        return _Resp(json.dumps(text_resp("ok")[1]).encode())

    monkeypatch.setattr(openai_chat, "_open", fake_open)
    clock = Clock()
    a = OpenAIChatAdapter(MODEL, KEY, clock=clock, sleep=clock.sleep)
    assert call(a)[0] == "ok"
    assert clock.sleeps == [2] and seen[0] == seen[1]


# --------------------------------------------------------------------------
# What is not retried
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "resp",
    [
        (400, {"error": {"message": "Unsupported value: 'temperature' does not support 0 with this model."}}),
        (401, {"error": {"message": "Incorrect API key provided"}}),
        (403, {"error": {"message": "forbidden"}}),
        (404, {"error": {"message": "The model `gpt-x` does not exist", "code": "model_not_found"}}),
        (408, b""),
        (409, b""),
        (422, b""),
        (501, b""),
        (505, b""),
        (520, b""),
        (521, b""),
        (522, b""),
        (523, b""),
        (524, b""),
        (200, {"error": {"message": "Rate limit reached", "type": "requests"}}),
        (200, {"error": {"message": "invalid_request_error"}}),
        (200, b"not json"),
        (200, {"choices": []}),
    ],
)
def test_not_retried_fails_at_once(resp):
    t = Transport([resp, text_resp("never sent")])
    a, clock = make_adapter(t)
    with pytest.raises(AdapterError):
        call(a)
    assert len(t.calls) == 1 and clock.sleeps == [] and call.records == []


def test_temperature_rejection_is_not_retried_and_temperature_is_never_dropped():
    body = {"error": {"message": "Unsupported value: 'temperature' does not support 0 with this model."}}
    t = Transport([(400, body)])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert "HTTP 400" in str(e.value) and len(t.calls) == 1
    assert json.loads(t.bodies[0])["temperature"] == 0


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out after connecting"),  # read timeout before the item deadline
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        ConnectionRefusedError("refused"),
        urllib.error.URLError(OSError("Name or service not known")),
    ],
)
def test_other_transport_failures_are_not_retried(exc):
    t = Transport([exc, text_resp("never sent")])
    a = OpenAIChatAdapter(MODEL, KEY, transport=t, timeout_s=30, clock=Clock(), sleep=Clock().sleep)
    with pytest.raises(AdapterError):
        call(a)
    assert len(t.calls) == 1


def test_non_retryable_after_a_retry_stops_at_once():
    t = Transport([(502, b""), (401, {"error": {"message": "bad key"}}), text_resp("never")])
    a, clock = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert len(t.calls) == 2 and clock.sleeps == [2]
    assert "HTTP 401" in str(e.value) and "attempt 2" in str(e.value)
    # The earlier retryable 502 travels with the error, not only the final 401.
    assert e.value.attempts == (
        {"attempt": 1, "status": 502, "error": "HTTP 502"},
        {"attempt": 2, "status": 401, "error": "chat completions request failed: HTTP 401: bad key"},
    )


@pytest.mark.parametrize(
    "last, status",
    [
        (TimeoutError("timed out after connecting"), None),
        (urllib.error.URLError(OSError("Name or service not known")), None),
        ((200, {"choices": []}), 200),
    ],
)
def test_any_non_retryable_after_a_retry_carries_every_attempt(last, status):
    t = Transport([(503, b""), last, text_resp("never")])
    a = OpenAIChatAdapter(MODEL, KEY, transport=t, timeout_s=30, clock=Clock(), sleep=Clock().sleep)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert [(r["attempt"], r["status"]) for r in e.value.attempts] == [(1, 503), (2, status)]
    assert e.value.attempts[0]["error"] == "HTTP 503" and e.value.attempts[1]["error"]


def test_first_attempt_failure_carries_its_one_attempt():
    t = Transport([(401, {"error": {"message": "bad key"}})])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert e.value.attempts == ({"attempt": 1, "status": 401, "error": "chat completions request failed: HTTP 401: bad key"},)


# --------------------------------------------------------------------------
# The item's wall clock
# --------------------------------------------------------------------------


def test_per_attempt_timeout_is_the_time_left_on_the_item():
    clock = Clock()
    t = Transport([(503, b""), text_resp("ok")], clock=clock, cost=30)
    a, _ = make_adapter(t, clock)
    call(a, budget=100)
    assert [c["timeout"] for c in t.calls] == [100, 100 - 30 - 2]


def test_backoff_reaching_the_deadline_stops_as_timeout_not_exhaustion():
    clock = Clock()
    # Attempt 1 fails at +60 s, waits 2 s; attempt 2 fails at +122 s: no room for the 5 s backoff.
    t = Transport([(503, b""), (503, b""), text_resp("never")], clock=clock, cost=60)
    a, _ = make_adapter(t, clock)
    with pytest.raises(AdapterTimeout) as e:
        call(a, budget=120)
    assert not isinstance(e.value, AdapterError)
    assert len(t.calls) == 2 and clock.sleeps == [2]
    assert [r["outcome"] for r in call.records] == ["retry", "timeout"]


def test_backoff_ending_exactly_at_the_deadline_also_stops():
    clock = Clock()
    t = Transport([(503, b""), text_resp("never")], clock=clock, cost=118)
    a, _ = make_adapter(t, clock)
    with pytest.raises(AdapterTimeout):
        call(a, budget=120)  # 118 + 2 == 120: the next attempt would have no time
    assert len(t.calls) == 1 and clock.sleeps == []


def test_read_timeout_at_the_deadline_is_a_timeout():
    clock = Clock()

    def hang():
        clock.t += 120
        return TimeoutError("timed out")

    t = Transport([hang])
    a, _ = make_adapter(t, clock)
    with pytest.raises(AdapterTimeout):
        call(a, budget=120)
    assert len(t.calls) == 1


def test_no_budget_left_makes_no_request():
    t = Transport([])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterTimeout):
        call(a, budget=0)
    assert t.calls == []


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------


def test_key_never_in_retry_records_or_exhaustion_error():
    leak = {"error": {"message": f"overloaded; Authorization: Bearer {KEY} key={KEY}"}}
    t = Transport([(200, leak), (429, leak), TransientConnectionError("connection_reset", f"key={KEY}"), (503, leak)])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    text = "".join(traceback.format_exception(e.value)) + json.dumps(call.records) + json.dumps(e.value.attempts)
    assert KEY not in text and KEY[:12] not in text and "[REDACTED]" in text
    assert KEY not in repr(a)
    assert len(e.value.attempts) == 4 and all("[REDACTED]" in r["error"] for r in e.value.attempts)


@pytest.mark.parametrize("pad", [280, 290, 295, 299])
def test_attempt_records_redact_before_cut(pad):
    """A key straddling the cut leaves no prefix in any attempt record."""
    straddle = {"error": {"message": "x" * pad + KEY}}
    t = Transport([(502, straddle), (401, straddle)])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    text = str(e.value) + json.dumps(e.value.attempts)
    assert [r["status"] for r in e.value.attempts] == [502, 401]
    assert KEY not in text and KEY[:8] not in text and KEY[:4] not in text


# --------------------------------------------------------------------------
# The agent loop: retries are inside one step
# --------------------------------------------------------------------------


def test_loop_retry_is_not_a_step_and_not_in_the_conversation():
    replies = native(GOOD_SCRIPT)
    t = Transport([(503, b""), replies[0], TransientConnectionError("connect_timeout"), *replies[1:]])
    a, clock = make_adapter(t)
    it = item()
    tools = ItemTools(it, _live(it))
    res = run_agent(agent_task(it), tools, a)
    assert res.final_fields is not None and res.timeout is False
    assert res.steps == len(GOOD_SCRIPT) == 5 and len(t.calls) == 7 and clock.sleeps == [2, 2]
    retries = [e for e in res.events if e["kind"] == "adapter_retry"]
    assert [(e["step"], e["attempt"], e["status"], e["outcome"]) for e in retries] == [
        (1, 1, 503, "retry"),
        (2, 1, None, "retry"),
    ]
    # The retried attempt of each step sent the same bytes as the failed one.
    assert t.bodies[0] == t.bodies[1] and t.bodies[2] == t.bodies[3]
    # Failed attempts added nothing: step 2 sees system, user, one assistant tool call, one tool result.
    sent = json.loads(t.bodies[3])["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool"]


def test_loop_wall_clock_stop_is_a_timeout_not_an_error():
    clock = Clock()
    t = Transport([(503, b""), (503, b"")], clock=clock, cost=60)
    a, _ = make_adapter(t, clock)
    it = item()
    res = run_agent(agent_task(it), ItemTools(it, _live(it)), a)
    assert res.timeout is True and res.final_fields is None and res.steps == 0
    assert [e["outcome"] for e in res.events if e["kind"] == "adapter_retry"] == ["retry", "timeout"]


def test_loop_exhaustion_raises_adapter_error():
    t = Transport([(429, b"")] * 4)
    a, _ = make_adapter(t)
    it = item()
    with pytest.raises(AdapterError):
        run_agent(agent_task(it), ItemTools(it, _live(it)), a)
    assert len(t.calls) == 4


def _live(it):
    from tool_agent_eval.runner import LiveSnapshots

    from agent_fakes import ok_prefetch

    return LiveSnapshots([tuple(ok_prefetch(it["id"], u)) for u in it["source_urls"]])


# --------------------------------------------------------------------------
# Through the runner
# --------------------------------------------------------------------------


def _run(tmp_path, suite, transport, clock=None):
    clock = clock or Clock()

    def make(model, env):
        return OpenAIChatAdapter(model, env[API_KEY_ENV], transport=transport, clock=clock, sleep=clock.sleep)

    out, err = io.StringIO(), io.StringIO()
    rc = runner.main(
        ["--suite", str(suite)],
        environ=ENV,
        adapter_factory=make,
        prefetch_fn=FakePrefetch(),
        runs_dir=tmp_path / "runs",
        out=out,
        err=err,
    )
    runs = [d for d in (tmp_path / "runs").iterdir() if d.is_dir()] if (tmp_path / "runs").exists() else []
    report = json.loads((runs[0] / "report.json").read_text()) if runs else None
    return rc, report, out.getvalue(), err.getvalue()


def _all_run_text(tmp_path):
    return "".join(p.read_text(errors="replace") for p in (tmp_path / "runs").rglob("*") if p.is_file())


def test_runner_records_retries_in_the_item_report(tmp_path):
    replies = native(GOOD_SCRIPT)
    leak = {"error": {"message": f"servers are currently overloaded; Bearer {KEY} key={KEY}"}}
    t = Transport([(200, leak), (502, b""), replies[0], *replies[1:]])
    rc, report, out, err = _run(tmp_path, write_suite(tmp_path, [item()]), t)
    assert rc == 0, err
    (it,) = report["items"]
    assert it["pass"] is True and report["complete"] is True
    assert it["adapter_retries"] == [
        {"step": 1, "attempt": 1, "status": 200, "error": "HTTP 200 error object: servers are currently overloaded; "
         "Bearer [REDACTED] key=[REDACTED]", "outcome": "retry", "backoff_s": 2},
        {"step": 1, "attempt": 2, "status": 502, "error": "HTTP 502", "outcome": "retry", "backoff_s": 5},
    ]
    assert [c["step"] for c in it["tool_calls"]] == [1, 2, 3, 4]
    assert KEY not in out + err + _all_run_text(tmp_path)


def test_runner_item_without_retries_has_empty_list(tmp_path):
    rc, report, _, err = _run(tmp_path, write_suite(tmp_path, [item()]), Transport(native(GOOD_SCRIPT)))
    assert rc == 0, err
    assert report["items"][0]["adapter_retries"] == []


def test_runner_wall_clock_stop_is_item_no_answer_and_run_continues(tmp_path):
    clock = Clock()
    replies = native(GOOD_SCRIPT)

    def slow_503():
        clock.t += 60
        return 503, b""

    t = Transport([slow_503, slow_503, *replies])
    items = [item(id="a-first"), item(id="b-second")]
    rc, report, _, err = _run(tmp_path, write_suite(tmp_path, items), t, clock)
    assert rc == 0, err
    first, second = report["items"]
    assert first["failure_type"] == "no_answer" and first["detail_code"] == "timeout"
    assert [r["outcome"] for r in first["adapter_retries"]] == ["retry", "timeout"]
    assert second["pass"] is True and report["complete"] is True


def _attempt_lines(err):
    return [line for line in err.splitlines() if line.startswith("runner error: item ")]


def test_runner_retries_exhausted_mid_official_run_exits_3(tmp_path):
    replies = native(GOOD_SCRIPT)
    down = [(s, {"error": {"message": f"down {KEY} " + "x" * 290 + KEY}}) for s in (503, 502, 429, 500)]
    t = Transport([*replies, *down])
    suite = write_frozen_suite(tmp_path, frozen_items())
    rc, report, out, err = _run(tmp_path, suite, t)
    assert rc == 3 and "runner error" in err and "after 4 attempts" in err
    assert report["complete"] is False and report["official"] is False
    assert [i["id"] for i in report["items"]] == ["item-00"]  # the finished item is still reported
    assert not (tmp_path / "runs" / "LATEST").exists()
    # The aborted item has no report entry; every attempt of its failing step is in the error output.
    lines = _attempt_lines(err)
    assert [ln.split(" error ")[0] for ln in lines] == [
        "runner error: item item-01 attempt 1 status 503",
        "runner error: item item-01 attempt 2 status 502",
        "runner error: item item-01 attempt 3 status 429",
        "runner error: item item-01 attempt 4 status 500",
    ]
    assert all('error "HTTP ' in ln and "[REDACTED]" in ln for ln in lines)
    text = out + err + _all_run_text(tmp_path)
    assert KEY not in text and KEY[:12] not in text and KEY[:8] not in text


def test_runner_retryable_then_non_retryable_mid_run_exits_3_with_every_attempt(tmp_path):
    replies = native(GOOD_SCRIPT)
    t = Transport([
        *replies,
        (502, {"error": {"message": f"bad gateway Bearer {KEY}"}}),
        (401, {"error": {"message": f"Incorrect API key provided: {KEY}"}}),
        text_resp("never"),
    ])
    suite = write_frozen_suite(tmp_path, frozen_items())
    clock = Clock()
    rc, report, out, err = _run(tmp_path, suite, t, clock)
    assert rc == 3 and "HTTP 401" in err and clock.sleeps == [2]
    assert len(t.calls) == len(replies) + 2
    assert [i["id"] for i in report["items"]] == ["item-00"]
    assert report["complete"] is False and report["official"] is False
    assert not (tmp_path / "runs" / "LATEST").exists()
    # The earlier 502 is recorded too, not only the final 401.
    assert _attempt_lines(err) == [
        'runner error: item item-01 attempt 1 status 502 error "HTTP 502: bad gateway Bearer [REDACTED]"',
        'runner error: item item-01 attempt 2 status 401 '
        'error "chat completions request failed: HTTP 401: Incorrect API key provided: [REDACTED]"',
    ]
    text = out + err + _all_run_text(tmp_path)
    assert KEY not in text and KEY[:12] not in text and KEY[:8] not in text


def test_runner_non_retryable_mid_run_exits_3_without_retry(tmp_path):
    replies = native(GOOD_SCRIPT)
    t = Transport([*replies, (404, {"error": {"message": "model not found"}}), text_resp("never")])
    suite = write_frozen_suite(tmp_path, frozen_items())
    clock = Clock()
    rc, report, _, err = _run(tmp_path, suite, t, clock)
    assert rc == 3 and "HTTP 404" in err and clock.sleeps == []
    assert _attempt_lines(err) == [
        'runner error: item item-01 attempt 1 status 404 error "chat completions request failed: HTTP 404: model not found"'
    ]
    assert len(t.calls) == len(replies) + 1
    assert report["complete"] is False and report["official"] is False
    assert not (tmp_path / "runs" / "LATEST").exists()


# --------------------------------------------------------------------------
# urllib_transport: connect timeout / reset vs read timeout (socket layer faked)
# --------------------------------------------------------------------------


@pytest.fixture
def no_proxy(monkeypatch):
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("no_proxy", "*")


class _FakeFile:
    def __init__(self, line_effect):
        self.line_effect = line_effect

    def readline(self, *a):
        if isinstance(self.line_effect, BaseException):
            raise self.line_effect
        return self.line_effect

    def flush(self):
        pass

    def close(self):
        pass


class _FakeSock:
    def __init__(self, line_effect):
        self.line_effect = line_effect
        self.sent = b""

    def setsockopt(self, *a):
        pass

    def sendall(self, data):
        self.sent += data

    def makefile(self, *a, **k):
        return _FakeFile(self.line_effect)

    def close(self):
        pass


def _connect_with(monkeypatch, effect):
    def create_connection(*a, **k):
        if isinstance(effect, BaseException):
            raise effect
        return effect

    monkeypatch.setattr(socket, "create_connection", create_connection)


@pytest.mark.parametrize("url", ["http://chat.example.invalid/v1/chat/completions", URL])
@pytest.mark.parametrize(
    "exc, kind",
    [(TimeoutError("timed out"), "connect_timeout"), (ConnectionResetError(104, "reset"), "connection_reset")],
)
def test_urllib_connect_timeout_or_reset_is_transient(monkeypatch, no_proxy, url, exc, kind):
    _connect_with(monkeypatch, exc)
    with pytest.raises(TransientConnectionError) as e:
        urllib_transport(url, {"Content-Type": "application/json"}, b"{}", 5)
    assert e.value.kind == kind


def test_urllib_read_timeout_is_not_transient(monkeypatch, no_proxy):
    _connect_with(monkeypatch, _FakeSock(TimeoutError("timed out")))
    with pytest.raises(TimeoutError) as e:
        urllib_transport("http://chat.example.invalid/v1", {}, b"{}", 5)
    assert not isinstance(e.value, TransientConnectionError)


def test_urllib_reset_while_waiting_for_response_is_transient(monkeypatch, no_proxy):
    _connect_with(monkeypatch, _FakeSock(ConnectionResetError(104, "reset")))
    with pytest.raises(TransientConnectionError) as e:
        urllib_transport("http://chat.example.invalid/v1", {}, b"{}", 5)
    assert e.value.kind == "connection_reset"


def test_urllib_close_without_response_is_not_transient(monkeypatch, no_proxy):
    _connect_with(monkeypatch, _FakeSock(b""))
    with pytest.raises(http.client.RemoteDisconnected) as e:
        urllib_transport("http://chat.example.invalid/v1", {}, b"{}", 5)
    assert not isinstance(e.value, TransientConnectionError)


def test_urllib_connection_refused_is_not_transient(monkeypatch, no_proxy):
    _connect_with(monkeypatch, ConnectionRefusedError(111, "refused"))
    with pytest.raises(urllib.error.URLError) as e:
        urllib_transport("http://chat.example.invalid/v1", {}, b"{}", 5)
    assert not isinstance(e.value, TransientConnectionError)
