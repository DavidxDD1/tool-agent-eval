"""Transient retries and overload wait of the production adapter
(REQUIREMENTS §4, §5.2, §5.4, §7.1, §7.3).

Offline: requests go to a scripted fake transport, or through the real
``urllib_transport`` with the socket layer faked. The monotonic clock, the
backoff ``sleep`` and the attempt timestamps are injected; nothing sleeps for
real (the 2 + 5 + 15 + ... + 300 s backoffs only move a fake clock).
"""

from __future__ import annotations

import http.client
import io
import json
import socket
import ssl
import traceback
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from tool_agent_eval import openai_chat, runner
from tool_agent_eval.agent import (
    MODEL_ENV,
    AdapterError,
    AdapterReadTimeout,
    OverloadCapExceeded,
    agent_task,
    build_messages,
    run_agent,
)
from tool_agent_eval.grader import grade
from tool_agent_eval.openai_chat import (
    API_KEY_ENV,
    REQUEST_TIMEOUT_S,
    RETRY_BACKOFF_S,
    RETRY_STATUSES,
    OpenAIChatAdapter,
    TransientConnectionError,
    backoff_s,
    urllib_transport,
)
from tool_agent_eval.tools import LIMITS, ItemTools

from agent_fakes import GOOD_SCRIPT, FakePrefetch, frozen_items, item, write_frozen_suite, write_suite

KEY = "sk-test-SECRET-0123456789abcdef"
MODEL = "gpt-test-model"
ENV = {MODEL_ENV: MODEL, API_KEY_ENV: KEY}
URL = "https://api.openai.com/v1/chat/completions"
STEP_CAP = LIMITS["adapter_retry_wait_step_s"]
RUN_CAP = LIMITS["adapter_retry_wait_run_s"]
EPOCH = datetime(2026, 12, 3, tzinfo=timezone.utc)
# Backoffs of the first 11 failures of a step: 2+5+15+30+60+120 + 5*300 = 1732.
ELEVEN_BACKOFFS = [2, 5, 15, 30, 60, 120, 300, 300, 300, 300, 300]


def text_resp(text):
    return 200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}}]}


def tool_resp(name, arguments):
    call = {"id": "n1", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
    return 200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]}}]}


def native(script):
    return [tool_resp(r["name"], r["arguments"]) if r["type"] == "tool" else text_resp(json.dumps(r)) for r in script]


class Clock:
    """Fake monotonic clock; ``sleep`` advances it and records the wait;
    ``now`` is the matching UTC wall time for attempt timestamps."""

    def __init__(self, t=500.0):
        self.t = t
        self.sleeps: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s

    def now(self):
        return EPOCH + timedelta(seconds=self.t)


def stamp(t):
    return (EPOCH + timedelta(seconds=t)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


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


def after(clock, seconds, response):
    """A transport entry that is in flight for ``seconds`` of fake clock, then returns or raises."""

    def f():
        clock.t += seconds
        return response

    return f


def make_adapter(transport, clock=None, **kw):
    clock = clock or Clock()
    return OpenAIChatAdapter(MODEL, KEY, transport=transport, clock=clock, sleep=clock.sleep, now=clock.now, **kw), clock


def messages():
    return build_messages(agent_task(item()))


def call(adapter):
    records: list[dict] = []
    try:
        return adapter.complete_step(messages(), records.append), records
    finally:
        call.records = records


def outcomes(records):
    return [r["outcome"] for r in records]


OVERLOADED_BODIES = [
    {"error": {"message": "The servers are currently overloaded, please try again later."}},
    {"error": {"message": "Upstream overloaded", "type": "server_error"}},
    {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    {"error": {"message": "try later", "code": "server_overloaded"}},
    {"error": {"message": "上游服务过载，请稍后再试"}},
]


# --------------------------------------------------------------------------
# What is retried, and the records
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(RETRY_STATUSES))
def test_retryable_status_then_success(status):
    assert RETRY_STATUSES == {429, 500, 502, 503, 504}
    t = Transport([(status, {"error": {"message": "busy"}}), text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and len(t.calls) == 2 and clock.sleeps == [2]
    assert records == [
        {"attempt": 1, "status": status, "error": f"HTTP {status}: busy", "outcome": "retry", "backoff_s": 2,
         "timestamp": stamp(500), "duration_s": 0.0, "step_wait_s": 2.0, "run_wait_s": 2.0},
        {"attempt": 2, "status": 200, "error": None, "outcome": "ok", "backoff_s": None,
         "timestamp": stamp(502), "duration_s": 0.0, "step_wait_s": 2.0, "run_wait_s": 2.0},
    ]


def test_lone_first_attempt_success_has_no_record():
    t = Transport([text_resp("ok")])
    a, _ = make_adapter(t)
    assert call(a) == ("ok", [])


@pytest.mark.parametrize("kind", ["connect_timeout", "connection_reset"])
def test_connection_timeout_or_reset_then_success(kind):
    t = Transport([TransientConnectionError(kind, "boom"), text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [2]
    assert records[0]["status"] is None and records[0]["error"].startswith(kind)
    assert outcomes(records) == ["retry", "ok"]


@pytest.mark.parametrize("body", OVERLOADED_BODIES)
def test_2xx_overloaded_error_object_then_success(body):
    t = Transport([(200, body), text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [2]
    assert records[0]["status"] == 200 and records[0]["error"].startswith("HTTP 200 error object")


def test_every_attempt_sends_identical_bytes_with_temperature_0():
    t = Transport([
        (503, b""), (429, b""), TransientConnectionError("connection_reset"), (500, b""),
        (200, OVERLOADED_BODIES[0]), (502, b""), TransientConnectionError("connect_timeout"), (504, b""),
        text_resp("ok"),
    ])
    a, clock = make_adapter(t)
    assert call(a)[0] == "ok"
    assert len(t.calls) == 9 and clock.sleeps == [2, 5, 15, 30, 60, 120, 300, 300]
    assert len(set(t.bodies)) == 1
    body = json.loads(t.bodies[0])
    assert body["temperature"] == 0 and type(body["temperature"]) is int
    assert body["model"] == MODEL and body["messages"] and body["tools"]
    assert all(c["headers"] == t.calls[0]["headers"] for c in t.calls)


def test_backoff_sequence_then_300_s_every_time_with_no_attempt_cap():
    assert RETRY_BACKOFF_S == (2, 5, 15, 30, 60, 120)
    assert [backoff_s(n) for n in range(1, 8)] == [2, 5, 15, 30, 60, 120, 300]
    assert all(backoff_s(n) == 300 for n in range(7, 200))
    # 11 failures in a row are well past the old 3-retry cap; the 12th attempt succeeds.
    t = Transport([(503, b"")] * 11 + [text_resp("ok")])
    a, clock = make_adapter(t)
    text, records = call(a)
    assert text == "ok" and len(t.calls) == 12
    assert clock.sleeps == ELEVEN_BACKOFFS and sum(ELEVEN_BACKOFFS) == 1732
    assert [r["backoff_s"] for r in records] == [*ELEVEN_BACKOFFS, None]
    assert [r["attempt"] for r in records] == list(range(1, 13))
    assert outcomes(records) == ["retry"] * 11 + ["ok"]
    assert records[-1]["step_wait_s"] == 1732.0


def test_retry_after_header_is_ignored(monkeypatch):
    """429s with ``Retry-After`` through the real urllib transport still follow 2, 5, 15 s."""
    seen = []

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def fake_open(req, timeout):
        seen.append(req.data)
        if len(seen) <= 3:
            hdrs = http.client.HTTPMessage()
            hdrs["Retry-After"] = ["60", "1", "3600"][len(seen) - 1]
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"{}"))
        return _Resp(json.dumps(text_resp("ok")[1]).encode())

    monkeypatch.setattr(openai_chat, "_open", fake_open)
    clock = Clock()
    a = OpenAIChatAdapter(MODEL, KEY, clock=clock, sleep=clock.sleep, now=clock.now)
    assert call(a)[0] == "ok"
    assert clock.sleeps == [2, 5, 15] and len(set(seen)) == 1


def test_transport_timeout_is_fixed_not_the_time_left_on_the_item():
    clock = Clock()
    t = Transport([after(clock, 100, (503, b"")), after(clock, 100, text_resp("ok"))])
    a, _ = make_adapter(t, clock)
    call(a)
    assert REQUEST_TIMEOUT_S == 120
    assert [c["timeout"] for c in t.calls] == [120, 120]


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
    with pytest.raises(AdapterError) as e:
        call(a)
    assert not isinstance(e.value, (OverloadCapExceeded, AdapterReadTimeout))
    assert len(t.calls) == 1 and clock.sleeps == []
    assert outcomes(call.records) == ["error"] and e.value.step_wait_s == 0.0


def test_temperature_rejection_is_not_retried_and_temperature_is_never_dropped():
    body = {"error": {"message": "Unsupported value: 'temperature' does not support 0 with this model."}}
    t = Transport([(400, body)])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert "HTTP 400" in str(e.value) and len(t.calls) == 1
    assert json.loads(t.bodies[0])["temperature"] == 0


@pytest.mark.parametrize(
    "exc, kind",
    [
        (TimeoutError("timed out after connecting"), AdapterReadTimeout),  # read timeout
        (http.client.RemoteDisconnected("Remote end closed connection without response"), AdapterError),
        (ConnectionRefusedError("refused"), AdapterError),
        (urllib.error.URLError(OSError("Name or service not known")), AdapterError),
    ],
)
def test_other_transport_failures_are_not_retried(exc, kind):
    t = Transport([exc, text_resp("never sent")])
    a, clock = make_adapter(t)
    with pytest.raises(kind) as e:
        call(a)
    assert type(e.value) is kind
    assert len(t.calls) == 1 and clock.sleeps == []


def test_non_retryable_after_a_retry_stops_at_once():
    t = Transport([(502, b""), (401, {"error": {"message": "bad key"}}), text_resp("never")])
    a, clock = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert len(t.calls) == 2 and clock.sleeps == [2]
    assert "HTTP 401" in str(e.value) and "attempt 2" in str(e.value)
    # The earlier retryable 502 travels with the error, not only the final 401.
    assert [(r["attempt"], r["status"], r["error"], r["outcome"]) for r in e.value.attempts] == [
        (1, 502, "HTTP 502", "retry"),
        (2, 401, "chat completions request failed: HTTP 401: bad key", "error"),
    ]
    assert e.value.attempts[1]["step_wait_s"] == 2.0 and e.value.cap is None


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
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert [(r["attempt"], r["status"]) for r in e.value.attempts] == [(1, 503), (2, status)]
    assert e.value.attempts[0]["error"] == "HTTP 503" and e.value.attempts[1]["error"]


def test_first_attempt_failure_carries_its_one_attempt():
    t = Transport([(401, {"error": {"message": "bad key"}})])
    a, _ = make_adapter(t)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert e.value.attempts == ({
        "attempt": 1, "status": 401, "error": "chat completions request failed: HTTP 401: bad key",
        "outcome": "error", "backoff_s": None, "timestamp": stamp(500), "duration_s": 0.0,
        "step_wait_s": 0.0, "run_wait_s": 0.0,
    },)


# --------------------------------------------------------------------------
# Overload-wait caps (strictly greater)
# --------------------------------------------------------------------------


def test_step_cap_next_backoff_would_exceed_stops_without_waiting_or_trying():
    assert STEP_CAP == 1800 and RUN_CAP == 14400
    t = Transport([(503, b"")] * 12 + [text_resp("never")])
    a, clock = make_adapter(t)
    with pytest.raises(OverloadCapExceeded) as e:
        call(a)
    # After 12 failures: 1732 s waited, and 1732 + 300 > 1800 -> no 12th backoff, no 13th attempt.
    assert len(t.calls) == 12 and clock.sleeps == ELEVEN_BACKOFFS
    assert e.value.cap == "adapter_retry_wait_step_s"
    assert e.value.step_wait_s == 1732.0 and e.value.run_wait_s == 1732.0
    assert outcomes(e.value.attempts) == ["retry"] * 11 + ["cap_exceeded"]
    assert e.value.attempts[-1]["backoff_s"] is None
    assert "would exceed with the next 300 s backoff adapter_retry_wait_step_s" in str(e.value)
    assert call.records == list(e.value.attempts)


def test_step_cap_reached_exactly_by_a_backoff_still_continues():
    clock = Clock()
    # Attempt 1 is in flight for 68 s: 68 + 1732 == 1800, equal to the cap.
    t = Transport([after(clock, 68, (503, b""))] + [(503, b"")] * 10 + [text_resp("ok")])
    a, _ = make_adapter(t, clock)
    text, records = call(a)
    assert text == "ok" and len(t.calls) == 12 and clock.sleeps == ELEVEN_BACKOFFS
    assert records[-2]["step_wait_s"] == 1800.0 == STEP_CAP
    assert outcomes(records) == ["retry"] * 11 + ["ok"]


@pytest.mark.parametrize("cap", ["step", "run"])
def test_backoff_oversleep_exceeds_cap_before_next_request(cap):
    clock = Clock()
    t = Transport([(503, b""), text_resp("never")])
    adapter = OpenAIChatAdapter(
        MODEL, KEY, transport=t, clock=clock, now=clock.now,
        sleep=lambda seconds: clock.sleep(seconds + 0.5), **{f"{cap}_wait_cap_s": 2},
    )
    with pytest.raises(OverloadCapExceeded) as e:
        call(adapter)
    assert len(t.calls) == 1 and e.value.cap == f"adapter_retry_wait_{cap}_s"
    assert e.value.step_wait_s == e.value.run_wait_s == 2.5
    assert outcomes(call.records) == ["cap_exceeded"]
    assert call.records[0]["backoff_s"] == 2


def test_step_cap_equal_then_another_failure_stops():
    clock = Clock()
    t = Transport([after(clock, 68, (503, b""))] + [(503, b"")] * 11 + [text_resp("never")])
    a, _ = make_adapter(t, clock)
    with pytest.raises(OverloadCapExceeded) as e:
        call(a)
    assert len(t.calls) == 12 and e.value.step_wait_s == 1800.0
    assert e.value.cap == "adapter_retry_wait_step_s"


@pytest.mark.parametrize("seconds, stops", [(1798, False), (1798.5, True), (1800, True), (1800.5, True)])
def test_step_cap_by_a_long_failed_attempt(seconds, stops):
    clock = Clock()
    t = Transport([after(clock, seconds, (503, b"")), text_resp("ok")])
    a, _ = make_adapter(t, clock)
    if not stops:  # 1798 + 2 == 1800: equal, waits and tries again
        assert call(a)[0] == "ok" and clock.sleeps == [2]
        return
    with pytest.raises(OverloadCapExceeded) as e:
        call(a)
    assert len(t.calls) == 1 and clock.sleeps == []
    assert e.value.cap == "adapter_retry_wait_step_s" and e.value.step_wait_s == seconds
    why = "exceeds" if seconds > STEP_CAP else "would exceed with the next 2 s backoff"
    assert why in str(e.value)


def _step_with_one_slow_failure(a, clock, t, seconds):
    t.responses += [after(clock, seconds, (503, b"")), text_resp("ok")]
    return call(a)


def test_run_cap_accumulates_across_steps_and_equal_continues():
    clock = Clock()
    t = Transport([])
    a, _ = make_adapter(t, clock)
    for _ in range(8):  # 8 steps of 1790 + 2 s: each under the step cap; run total 14336
        assert _step_with_one_slow_failure(a, clock, t, 1790)[0] == "ok"
    assert a.run_wait_s == 14336
    # 14336 + 62 + 2 == 14400: equal to the run cap, still waits and retries.
    text, records = _step_with_one_slow_failure(a, clock, t, 62)
    assert text == "ok" and records[0]["run_wait_s"] == 14400.0 == RUN_CAP
    assert records[0]["step_wait_s"] == 64.0
    # Any further failure: 14400 + 2 > 14400.
    n = len(t.calls)
    t.responses += [(503, b""), text_resp("never")]
    with pytest.raises(OverloadCapExceeded) as e:
        call(a)
    assert len(t.calls) == n + 1 and e.value.cap == "adapter_retry_wait_run_s"
    assert e.value.step_wait_s == 0.0 and e.value.run_wait_s == 14400.0


def test_run_cap_exceeded_by_a_failed_attempt_stops_at_once():
    clock = Clock()
    t = Transport([])
    a, _ = make_adapter(t, clock)
    for _ in range(8):
        _step_with_one_slow_failure(a, clock, t, 1790)
    sleeps = len(clock.sleeps)
    t.responses += [after(clock, 64.5, (503, b"")), text_resp("never")]
    with pytest.raises(OverloadCapExceeded) as e:
        call(a)
    assert e.value.cap == "adapter_retry_wait_run_s" and len(clock.sleeps) == sleeps
    assert e.value.run_wait_s == 14400.5 and "exceeds adapter_retry_wait_run_s" in str(e.value)


def test_success_and_non_retryable_durations_are_not_overload_wait():
    clock = Clock()
    t = Transport([after(clock, 50, (503, b"")), after(clock, 40, text_resp("ok"))])
    a, _ = make_adapter(t, clock)
    _, records = call(a)
    assert [r["duration_s"] for r in records] == [50.0, 40.0]
    assert records[-1]["step_wait_s"] == 52.0 and a.run_wait_s == 52.0
    t.responses += [after(clock, 30, (401, b""))]
    with pytest.raises(AdapterError):
        call(a)
    assert a.run_wait_s == 52.0


# --------------------------------------------------------------------------
# The agent loop: overload wait is off the item's counted clock
# --------------------------------------------------------------------------


def _live(it):
    from tool_agent_eval.runner import LiveSnapshots

    from agent_fakes import ok_prefetch

    return LiveSnapshots([tuple(ok_prefetch(it["id"], u)) for u in it["source_urls"]])


def _loop(transport, clock):
    a, _ = make_adapter(transport, clock)
    it = item()
    tools = ItemTools(it, _live(it))
    res = run_agent(agent_task(it), tools, a, clock=clock)
    return res, tools, it


def _retries(res):
    return [e for e in res.events if e["kind"] == "adapter_retry"]


def test_loop_retry_is_not_a_step_and_not_in_the_conversation():
    replies = native(GOOD_SCRIPT)
    clock = Clock()
    t = Transport([(503, b""), replies[0], TransientConnectionError("connect_timeout"), *replies[1:]])
    res, _, _ = _loop(t, clock)
    assert res.final_fields is not None and res.timeout is False
    assert res.steps == len(GOOD_SCRIPT) == 5 and len(t.calls) == 7 and clock.sleeps == [2, 2]
    assert [(e["step"], e["attempt"], e["status"], e["outcome"], e["item_wait_s"]) for e in _retries(res)] == [
        (1, 1, 503, "retry", 2.0),
        (1, 2, 200, "ok", 2.0),
        (2, 1, None, "retry", 4.0),  # the item's total carries across steps
        (2, 2, 200, "ok", 4.0),
    ]
    # The retried attempt of each step sent the same bytes as the failed one.
    assert t.bodies[0] == t.bodies[1] and t.bodies[2] == t.bodies[3]
    # Failed attempts added nothing: step 2 sees system, user, one assistant tool call, one tool result.
    sent = json.loads(t.bodies[3])["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool"]


def test_overload_wait_does_not_consume_the_item_timer():
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    # Before every step a 503 that is in flight for 100 s, then a 2 s backoff: 510 s of wall clock.
    t = Transport([r for reply in replies for r in (after(clock, 100, (503, b"")), reply)])
    res, tools, it = _loop(t, clock)
    assert clock.t - 500 == 510 > LIMITS["item_timeout_s"]
    assert res.timeout is False and res.steps == 5 and res.final_fields is not None
    assert grade(it, res.final_fields, tools.trace, timeout=res.timeout).passed
    assert _retries(res)[-1]["item_wait_s"] == 510.0


def test_successful_calls_still_consume_the_item_timer():
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    # Each step: 100 s of overload (not counted), then a reply that takes 30 s (counted).
    t = Transport([r for reply in replies for r in (after(clock, 100, (503, b"")), after(clock, 30, reply))])
    res, tools, it = _loop(t, clock)
    # Counted: 30, 60, 90, 120 (== the limit: kept), then no time for step 5.
    assert res.timeout is True and res.steps == 4 and res.final_fields is None and len(t.calls) == 8
    g = grade(it, res.final_fields, tools.trace, timeout=res.timeout)
    assert (g.failure_type, g.detail_code) == ("no_answer", "timeout")


def _one_slow_step(clock, seconds=110):
    return after(clock, seconds, native(GOOD_SCRIPT)[0])


def test_m1_in_flight_retryable_failure_past_the_deadline_is_overload_and_the_item_continues():
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    # Step 1 counts 110 s. Step 2's first attempt is in flight across the counted deadline (50 s), fails
    # with a 503: overload, not counted. The retry succeeds in 5 s: counted 115 s, the item goes on.
    t = Transport([_one_slow_step(clock), after(clock, 50, (503, b"")), after(clock, 5, replies[1]), *replies[2:]])
    res, tools, it = _loop(t, clock)
    assert res.timeout is False and res.steps == 5 and res.final_fields is not None
    assert grade(it, res.final_fields, tools.trace, timeout=res.timeout).passed
    assert [(e["step"], e["outcome"], e["duration_s"]) for e in _retries(res)] == [
        (2, "retry", 50.0), (2, "ok", 5.0)
    ]


def test_m1_success_after_the_deadline_is_counted_discarded_and_a_timeout():
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    t = Transport([_one_slow_step(clock), after(clock, 20, replies[1]), text_resp("never")])
    res, tools, it = _loop(t, clock)
    assert res.timeout is True and res.steps == 1 and len(t.calls) == 2
    assert [c["name"] for c in tools.trace] == ["fetch_url"]  # step 2's reply was not used
    g = grade(it, res.final_fields, tools.trace, timeout=res.timeout)
    assert (g.failure_type, g.detail_code) == ("no_answer", "timeout")


def test_m1_success_after_retries_past_the_deadline_is_a_timeout():
    clock = Clock()
    t = Transport([_one_slow_step(clock), after(clock, 50, (503, b"")), after(clock, 11, native(GOOD_SCRIPT)[1])])
    res, _, _ = _loop(t, clock)  # counted 110 + 11 = 121 > 120
    assert res.timeout is True and res.steps == 1 and outcomes(_retries(res)) == ["retry", "ok"]


def test_m1_read_timeout_after_the_deadline_is_an_item_timeout():
    clock = Clock()
    t = Transport([_one_slow_step(clock), after(clock, 20, TimeoutError("timed out")), text_resp("never")])
    res, _, _ = _loop(t, clock)
    assert res.timeout is True and res.steps == 1 and len(t.calls) == 2
    assert outcomes(_retries(res)) == ["read_timeout"]


def test_m1_read_timeout_before_the_deadline_is_exit_3_even_past_the_wall_clock():
    clock = Clock()
    # 300 s of overload, then a read timeout 10 s into the counted clock: wall 310 s, counted 10 s.
    t = Transport([after(clock, 300, (503, b"")), after(clock, 8, TimeoutError("timed out")), text_resp("never")])
    with pytest.raises(AdapterReadTimeout) as e:
        _loop(t, clock)
    assert [(a["outcome"], a["item_wait_s"]) for a in e.value.attempts] == [("retry", 302.0), ("read_timeout", 302.0)]


def test_loop_cap_exceeded_raises_with_item_wait_in_every_record():
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    t = Transport([(503, b""), replies[0]] + [(503, b"")] * 12)
    with pytest.raises(OverloadCapExceeded) as e:
        _loop(t, clock)
    assert len(e.value.attempts) == 12 and e.value.cap == "adapter_retry_wait_step_s"
    # Step 1 waited 2 s; step 2's records carry the item total.
    assert e.value.attempts[-1]["item_wait_s"] == 1734.0 and e.value.attempts[-1]["step_wait_s"] == 1732.0


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------


def test_key_never_in_retry_records_or_cap_error():
    leak = {"error": {"message": f"overloaded; Authorization: Bearer {KEY} key={KEY}"}}
    script = [(200, leak), (429, leak), TransientConnectionError("connection_reset", f"key={KEY}"), (503, leak)] * 3
    t = Transport(script)
    a, _ = make_adapter(t)
    with pytest.raises(OverloadCapExceeded) as e:
        call(a)
    text = "".join(traceback.format_exception(e.value)) + json.dumps(call.records) + json.dumps(e.value.attempts)
    assert KEY not in text and KEY[:12] not in text and KEY[:8] not in text and "[REDACTED]" in text
    assert KEY not in repr(a)
    assert len(e.value.attempts) == 12 and all("[REDACTED]" in r["error"] for r in e.value.attempts)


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
# Through the runner
# --------------------------------------------------------------------------


def _run(tmp_path, suite, transport, clock=None):
    clock = clock or Clock()
    adapters = []

    def make(model, env):
        a = OpenAIChatAdapter(
            model, env[API_KEY_ENV], transport=transport, clock=clock, sleep=clock.sleep, now=clock.now
        )
        adapters.append(a)
        return a

    out, err = io.StringIO(), io.StringIO()
    rc = runner.main(
        ["--suite", str(suite)],
        environ=ENV,
        adapter_factory=make,
        prefetch_fn=FakePrefetch(),
        runs_dir=tmp_path / "runs",
        clock=clock,  # the agent's counted clock and the adapter share the fake clock
        out=out,
        err=err,
    )
    runs = [d for d in (tmp_path / "runs").iterdir() if d.is_dir()] if (tmp_path / "runs").exists() else []
    report = json.loads((runs[0] / "report.json").read_text()) if runs else None
    _run.adapters = adapters
    return rc, report, out.getvalue(), err.getvalue()


def _all_run_text(tmp_path):
    return "".join(p.read_text(errors="replace") for p in (tmp_path / "runs").rglob("*") if p.is_file())


def _attempt_lines(err):
    return [line for line in err.splitlines() if line.startswith("runner error: item ") and " attempt " in line]


def _summary_line(err):
    (line,) = [ln for ln in err.splitlines() if ln.startswith("runner error: item ") and " overload wait " in ln]
    return line


def _with_previous_latest(tmp_path):
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runs" / "LATEST").write_text("previous-run-id\n")


def _latest(tmp_path):
    return (tmp_path / "runs" / "LATEST").read_text()


def test_runner_records_every_attempt_in_the_item_report(tmp_path):
    replies = native(GOOD_SCRIPT)
    leak = {"error": {"message": f"servers are currently overloaded; Bearer {KEY} key={KEY}"}}
    t = Transport([(200, leak), (502, b""), replies[0], *replies[1:]])
    rc, report, out, err = _run(tmp_path, write_suite(tmp_path, [item()]), t)
    assert rc == 0, err
    (it,) = report["items"]
    assert it["pass"] is True and report["complete"] is True
    common = {"step": 1, "duration_s": 0.0}
    assert it["adapter_retries"] == [
        {**common, "attempt": 1, "status": 200, "error": "HTTP 200 error object: servers are currently "
         "overloaded; Bearer [REDACTED] key=[REDACTED]", "outcome": "retry", "backoff_s": 2,
         "timestamp": stamp(500), "item_wait_s": 2.0, "step_wait_s": 2.0, "run_wait_s": 2.0},
        {**common, "attempt": 2, "status": 502, "error": "HTTP 502", "outcome": "retry", "backoff_s": 5,
         "timestamp": stamp(502), "item_wait_s": 7.0, "step_wait_s": 7.0, "run_wait_s": 7.0},
        {**common, "attempt": 3, "status": 200, "error": None, "outcome": "ok", "backoff_s": None,
         "timestamp": stamp(507), "item_wait_s": 7.0, "step_wait_s": 7.0, "run_wait_s": 7.0},
    ]
    assert [c["step"] for c in it["tool_calls"]] == [1, 2, 3, 4]
    assert report["limits"]["adapter_retry_wait_step_s"] == 1800
    assert report["limits"]["adapter_retry_wait_run_s"] == 14400
    assert KEY not in out + err + _all_run_text(tmp_path)


def test_runner_item_without_retries_has_empty_list(tmp_path):
    rc, report, _, err = _run(tmp_path, write_suite(tmp_path, [item()]), Transport(native(GOOD_SCRIPT)))
    assert rc == 0, err
    assert report["items"][0]["adapter_retries"] == []


def test_runner_long_overload_is_not_an_item_timeout(tmp_path):
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    slow_503 = after(clock, 60, (503, b""))
    t = Transport([slow_503, slow_503, slow_503, *replies, *replies])
    items = [item(id="a-first"), item(id="b-second")]
    rc, report, _, err = _run(tmp_path, write_suite(tmp_path, items), t, clock)
    assert rc == 0, err
    first, second = report["items"]
    assert first["pass"] is True and first["signals"]["timeout"] is False
    assert outcomes(first["adapter_retries"]) == ["retry", "retry", "retry", "ok"]
    assert first["adapter_retries"][-1]["item_wait_s"] == 202.0  # 3 * 60 + 2 + 5 + 15
    assert second["pass"] is True and second["adapter_retries"] == [] and report["complete"] is True


def test_runner_late_success_is_item_no_answer_and_the_run_continues(tmp_path):
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    t = Transport([after(clock, 110, replies[0]), after(clock, 20, replies[1]), *replies])
    items = [item(id="a-first"), item(id="b-second")]
    rc, report, _, err = _run(tmp_path, write_suite(tmp_path, items), t, clock)
    assert rc == 0, err
    first, second = report["items"]
    assert (first["failure_type"], first["detail_code"]) == ("no_answer", "timeout")
    assert first["final_fields"] is None and [c["step"] for c in first["tool_calls"]] == [1]  # step 2 discarded
    assert second["pass"] is True and report["complete"] is True


def test_runner_late_read_timeout_is_item_no_answer_and_the_run_continues(tmp_path):
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    t = Transport([after(clock, 110, replies[0]), after(clock, 20, TimeoutError("timed out")), *replies])
    items = [item(id="a-first"), item(id="b-second")]
    rc, report, _, err = _run(tmp_path, write_suite(tmp_path, items), t, clock)
    assert rc == 0, err
    first, second = report["items"]
    assert (first["failure_type"], first["detail_code"]) == ("no_answer", "timeout")
    assert outcomes(first["adapter_retries"]) == ["read_timeout"]
    assert second["pass"] is True


def test_runner_early_read_timeout_mid_official_run_exits_3(tmp_path):
    _with_previous_latest(tmp_path)
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    t = Transport([*replies, after(clock, 5, TimeoutError("timed out")), text_resp("never")])
    rc, report, _, err = _run(tmp_path, write_frozen_suite(tmp_path, frozen_items()), t, clock)
    assert rc == 3 and "timed out" in err
    assert report["complete"] is False and report["official"] is False
    assert [i["id"] for i in report["items"]] == ["item-00"]
    assert _latest(tmp_path) == "previous-run-id\n"
    assert [ln.split(" error ")[0] for ln in _attempt_lines(err)] == ["runner error: item item-01 attempt 1 status null"]


def test_runner_step_cap_mid_official_run_exits_3(tmp_path):
    _with_previous_latest(tmp_path)
    replies = native(GOOD_SCRIPT)
    down = [(s, {"error": {"message": f"down {KEY} " + "x" * 290 + KEY}}) for s in (503, 502, 429, 500)] * 3
    t = Transport([*replies, *down, text_resp("never")])
    clock = Clock()
    rc, report, out, err = _run(tmp_path, write_frozen_suite(tmp_path, frozen_items()), t, clock)
    assert rc == 3 and "runner error" in err and "adapter_retry_wait_step_s" in err
    # No 12th backoff and no 13th attempt.
    assert len(t.calls) == len(replies) + 12 and clock.sleeps == ELEVEN_BACKOFFS
    assert report["complete"] is False and report["official"] is False
    assert [i["id"] for i in report["items"]] == ["item-00"]  # the finished item is still reported
    assert _latest(tmp_path) == "previous-run-id\n"  # runs/LATEST not updated
    # The aborted item has no report entry; every attempt of its failing step is in the error output.
    lines = _attempt_lines(err)
    assert [ln.split(" error ")[0] for ln in lines] == [
        f"runner error: item item-01 attempt {n} status {s}" for n, s in enumerate([503, 502, 429, 500] * 3, 1)
    ]
    assert all('error "HTTP ' in ln and "[REDACTED]" in ln for ln in lines)
    assert lines[0].endswith(
        f'outcome "retry" backoff_s 2 timestamp "{stamp(500)}" duration_s 0.0 '
        "item_wait_s 2.0 step_wait_s 2.0 run_wait_s 2.0"
    )
    assert lines[-1].endswith(
        f'outcome "cap_exceeded" backoff_s null timestamp "{stamp(2232)}" duration_s 0.0 '
        "item_wait_s 1732.0 step_wait_s 1732.0 run_wait_s 1732.0"
    )
    assert _summary_line(err) == (
        'runner error: item item-01 overload wait step_wait_s 1732.0 run_wait_s 1732.0 '
        'cap "adapter_retry_wait_step_s" cap_s 1800'
    )
    text = out + err + _all_run_text(tmp_path)
    assert KEY not in text and KEY[:12] not in text and KEY[:8] not in text


def test_runner_run_cap_across_items_exits_3(tmp_path):
    _with_previous_latest(tmp_path)
    clock = Clock()
    replies = native(GOOD_SCRIPT)
    # Every item's first step: a 503 in flight for 1790 s (+2 s backoff), then the good script.
    per_item = [after(clock, 1790, (503, b"")), *replies]
    t = Transport(per_item * 8 + [after(clock, 1790, (503, b"")), text_resp("never")])
    rc, report, out, err = _run(tmp_path, write_frozen_suite(tmp_path, frozen_items()), t, clock)
    # 8 items * 1792 s = 14336 s; item 9's failure takes the run to 16126 s > 14400 s.
    assert rc == 3 and "adapter_retry_wait_run_s" in err
    assert [i["id"] for i in report["items"]] == [f"item-0{n}" for n in range(8)]
    assert all(i["pass"] for i in report["items"])
    assert report["items"][7]["adapter_retries"][0]["run_wait_s"] == 14336.0
    assert report["items"][7]["adapter_retries"][0]["item_wait_s"] == 1792.0
    assert report["complete"] is False and report["official"] is False
    assert _latest(tmp_path) == "previous-run-id\n"
    assert len(t.calls) == len(per_item) * 8 + 1
    (line,) = _attempt_lines(err)
    assert line.startswith("runner error: item item-08 attempt 1 status 503")
    assert 'outcome "cap_exceeded"' in line and "step_wait_s 1790.0 run_wait_s 16126.0" in line
    assert _summary_line(err) == (
        'runner error: item item-08 overload wait step_wait_s 1790.0 run_wait_s 16126.0 '
        'cap "adapter_retry_wait_run_s" cap_s 14400'
    )
    assert _run.adapters[0].run_wait_s == 16126.0


def test_runner_retryable_then_non_retryable_mid_run_exits_3_with_every_attempt(tmp_path):
    _with_previous_latest(tmp_path)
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
    assert _latest(tmp_path) == "previous-run-id\n"
    # The earlier 502 is recorded too, not only the final 401.
    assert _attempt_lines(err) == [
        'runner error: item item-01 attempt 1 status 502 error "HTTP 502: bad gateway Bearer [REDACTED]" '
        f'outcome "retry" backoff_s 2 timestamp "{stamp(500)}" duration_s 0.0 '
        "item_wait_s 2.0 step_wait_s 2.0 run_wait_s 2.0",
        'runner error: item item-01 attempt 2 status 401 '
        'error "chat completions request failed: HTTP 401: Incorrect API key provided: [REDACTED]" '
        f'outcome "error" backoff_s null timestamp "{stamp(502)}" duration_s 0.0 '
        "item_wait_s 2.0 step_wait_s 2.0 run_wait_s 2.0",
    ]
    assert _summary_line(err) == (
        "runner error: item item-01 overload wait step_wait_s 2.0 run_wait_s 2.0 cap null"
    )
    text = out + err + _all_run_text(tmp_path)
    assert KEY not in text and KEY[:12] not in text and KEY[:8] not in text


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_runner_other_4xx_mid_run_exits_3_without_retry(tmp_path, status):
    replies = native(GOOD_SCRIPT)
    t = Transport([*replies, (status, {"error": {"message": "nope"}}), text_resp("never")])
    suite = write_frozen_suite(tmp_path, frozen_items())
    clock = Clock()
    rc, report, _, err = _run(tmp_path, suite, t, clock)
    assert rc == 3 and f"HTTP {status}" in err and clock.sleeps == []
    assert [ln.split(" outcome ")[0] for ln in _attempt_lines(err)] == [
        f'runner error: item item-01 attempt 1 status {status} error "chat completions request failed: '
        f'HTTP {status}: nope"'
    ]
    assert len(t.calls) == len(replies) + 1
    assert report["complete"] is False and report["official"] is False
    assert not (tmp_path / "runs" / "LATEST").exists()


def test_runner_missing_key_creates_no_run_directory(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    rc = runner.main(
        ["--suite", str(write_frozen_suite(tmp_path, frozen_items()))],
        environ={MODEL_ENV: MODEL},
        prefetch_fn=FakePrefetch(),
        runs_dir=tmp_path / "runs",
        out=out,
        err=err,
    )
    assert rc == 3 and API_KEY_ENV in err.getvalue()
    assert not (tmp_path / "runs").exists()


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


def test_urllib_read_timeout_through_the_adapter_is_not_retried(monkeypatch, no_proxy):
    _connect_with(monkeypatch, _FakeSock(TimeoutError("timed out")))
    clock = Clock()
    a = OpenAIChatAdapter(MODEL, KEY, "http://chat.example.invalid/v1", clock=clock, sleep=clock.sleep, now=clock.now)
    with pytest.raises(AdapterReadTimeout):
        call(a)
    assert clock.sleeps == [] and outcomes(call.records) == ["read_timeout"]


# --------------------------------------------------------------------------
# urllib_transport: connection-class failures split by whether the request has
# finished being sent (§5.2). TCP, proxy tunnel, TLS handshake and the
# response are scripted; exceptions are the stdlib types urllib would raise.
# --------------------------------------------------------------------------

HTTP_URL = "http://chat.example.invalid/v1/chat/completions"
PROXY = "http://proxy.example.invalid:3128"
TLS_EOF = ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1029)")
TLS_CLOSED = ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed (EOF) (_ssl.c:1029)")
BROKEN_PIPE = BrokenPipeError(32, "Broken pipe")
CERT_FAILED = ssl.SSLCertVerificationError(
    1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate (_ssl.c:1029)"
)
PROTOCOL_ALERT = ssl.SSLError(1, "[SSL: TLSV1_ALERT_PROTOCOL_VERSION] tlsv1 alert protocol version (_ssl.c:1029)")
HANDSHAKE_ALERT = ssl.SSLError(1, "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure (_ssl.c:1029)")
TUNNEL_OK = [b"HTTP/1.1 200 Connection established\r\n", b"\r\n"]


def reset():
    return ConnectionResetError(104, "Connection reset by peer")


def aborted():
    return ConnectionAbortedError(103, "Software caused connection abort")


def head(status, length, reason=b"OK"):
    return [b"HTTP/1.1 %d %s\r\n" % (status, reason), b"Content-Type: application/json\r\n",
            b"Content-Length: %d\r\n" % length, b"\r\n"]


def ok_body(text="ok"):
    return json.dumps(text_resp(text)[1]).encode()


class _ScriptFile:
    """The read side of a :class:`_ScriptSock`; files of one socket share its script."""

    def __init__(self, sock):
        self.sock = sock

    def readline(self, *a):
        line = self.sock.lines.pop(0) if self.sock.lines else b""
        if isinstance(line, BaseException):
            raise line
        return line

    def read(self, amt=None):
        body = self.sock.body
        if isinstance(body, BaseException):
            raise body
        self.sock.body = b""
        return body if amt is None else body[:amt]

    def flush(self):
        pass

    def close(self):
        pass


class _ScriptSock:
    """A connected socket: ``send`` effects per ``sendall`` (None = written; the
    headers and the body are separate writes), then ``lines`` for ``readline``
    (status line and headers; an exception entry raises; past the end the peer
    has closed) and ``body`` for ``read`` (bytes or an exception)."""

    def __init__(self, lines=(), body=b"", send=()):
        self.lines = list(lines)
        self.body = body
        self.send = list(send)
        self.writes: list[bytes] = []

    def setsockopt(self, *a):
        pass

    def sendall(self, data):
        effect = self.send.pop(0) if self.send else None
        if effect is not None:
            raise effect
        self.writes.append(bytes(data))

    @property
    def sent(self):
        return b"".join(self.writes)

    def makefile(self, *a, **k):
        return _ScriptFile(self)

    def close(self):
        pass


def ok_sock(text="ok", status=200, **kw):
    body = ok_body(text) if status == 200 else json.dumps({"error": {"message": "busy"}}).encode()
    return _ScriptSock(head(status, len(body), b"OK" if status == 200 else b"Busy"), body, **kw)


class _Net:
    """``socket.create_connection`` hands out ``conns`` in order (an exception
    is raised: TCP connect failed); each TLS handshake pops ``tls`` (None or
    missing = handshake done, the socket is used as is; an exception is raised)."""

    def __init__(self, monkeypatch, conns, tls=()):
        self.conns, self.tls = list(conns), list(tls)
        self.addresses: list = []
        self.handshakes: list = []
        monkeypatch.setattr(socket, "create_connection", self.create_connection)
        net = self

        def wrap_socket(ctx, sock, *a, server_hostname=None, **k):
            net.handshakes.append(server_hostname)
            effect = net.tls.pop(0) if net.tls else None
            if effect is not None:
                raise effect
            return sock

        monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)

    def create_connection(self, address, *a, **k):
        self.addresses.append(address)
        conn = self.conns.pop(0)
        if isinstance(conn, BaseException):
            raise conn
        return conn


@pytest.fixture
def via_proxy(monkeypatch):
    """HTTPS through an HTTP proxy: urllib opens a CONNECT tunnel."""
    for k in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
              "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("https_proxy", PROXY)


def post(url=HTTP_URL):
    return urllib_transport(url, {"Content-Type": "application/json"}, b'{"temperature": 0}', 5)


def transport_error(url=HTTP_URL):
    with pytest.raises(Exception) as e:
        post(url)
    return e.value


def live_adapter(base_url=HTTP_URL):
    clock = Clock()
    return OpenAIChatAdapter(MODEL, KEY, base_url, clock=clock, sleep=clock.sleep, now=clock.now), clock


# Class 3: closed or interrupted before the request was fully sent ----------

PRE_SEND_CLOSES = {
    "tls_eof_in_handshake": (URL, lambda: _ScriptSock(), [TLS_EOF]),
    "tls_close_in_handshake": (URL, lambda: _ScriptSock(), [TLS_CLOSED]),
    "broken_pipe_sending_headers": (HTTP_URL, lambda: _ScriptSock(send=[BROKEN_PIPE]), []),
    "broken_pipe_sending_body": (HTTP_URL, lambda: _ScriptSock(send=[None, BROKEN_PIPE]), []),
    "tls_eof_sending_headers": (URL, lambda: _ScriptSock(send=[TLS_EOF]), [None]),
    "tls_close_sending_body": (URL, lambda: _ScriptSock(send=[None, TLS_CLOSED]), [None]),
}


@pytest.mark.parametrize("case", PRE_SEND_CLOSES)
def test_urllib_close_before_the_request_is_sent_is_transient(monkeypatch, no_proxy, case):
    url, sock, tls = PRE_SEND_CLOSES[case]
    _Net(monkeypatch, [sock()], tls)
    e = transport_error(url)
    assert isinstance(e, TransientConnectionError) and e.kind == "pre_send_close"


@pytest.mark.parametrize("case", PRE_SEND_CLOSES)
def test_close_before_the_request_is_sent_is_retried_with_the_shared_backoff(monkeypatch, no_proxy, case):
    url, sock, tls = PRE_SEND_CLOSES[case]
    _Net(monkeypatch, [sock(), ok_sock()], tls)
    a, clock = live_adapter(url)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [backoff_s(1)] == [2]
    assert outcomes(records) == ["retry", "ok"]
    assert records[0]["status"] is None and records[0]["error"].startswith("pre_send_close")


@pytest.mark.parametrize(
    "exc", [TLS_EOF, TLS_CLOSED, BROKEN_PIPE], ids=["tls_eof", "tls_close", "broken_pipe"]
)
@pytest.mark.parametrize("stage", ["waiting", "body"])
def test_urllib_same_closes_after_the_request_is_sent_are_not_transient(monkeypatch, no_proxy, exc, stage):
    if stage == "waiting":
        sock = _ScriptSock([exc])
    else:
        sock = _ScriptSock(head(200, 40), exc)
    _Net(monkeypatch, [sock])
    e = transport_error()
    assert e is exc and not isinstance(e, TransientConnectionError)
    assert sock.sent.endswith(b'{"temperature": 0}')  # the request was fully sent


@pytest.mark.parametrize("exc", [TLS_EOF, TLS_CLOSED, BROKEN_PIPE], ids=["tls_eof", "tls_close", "broken_pipe"])
def test_same_closes_after_the_request_is_sent_are_not_retried(monkeypatch, no_proxy, exc):
    _Net(monkeypatch, [_ScriptSock([exc]), ok_sock("never")])
    a, clock = live_adapter()
    with pytest.raises(AdapterError) as e:
        call(a)
    assert not isinstance(e.value, (OverloadCapExceeded, AdapterReadTimeout))
    assert clock.sleeps == [] and outcomes(call.records) == ["error"]


# Class 3 via the proxy tunnel, and a refused tunnel -------------------------


def test_urllib_proxy_closing_the_tunnel_without_a_response_is_transient(monkeypatch, via_proxy):
    sock = _ScriptSock([])  # the proxy reads CONNECT, then closes without a reply
    net = _Net(monkeypatch, [sock])
    e = transport_error(URL)
    assert isinstance(e, TransientConnectionError) and e.kind == "pre_send_close"
    assert "RemoteDisconnected" in str(e)
    assert net.addresses == [("proxy.example.invalid", 3128)] and net.handshakes == []
    # http.client uses HTTP/1.0 for CONNECT on 3.11 and HTTP/1.1 from 3.12.
    assert sock.sent.startswith((b"CONNECT api.openai.com:443 HTTP/1.0\r\n", b"CONNECT api.openai.com:443 HTTP/1.1\r\n"))
    assert b"POST" not in sock.sent  # the origin request was never sent


def test_urllib_timeout_in_the_proxy_tunnel_is_a_connect_timeout(monkeypatch, via_proxy):
    _Net(monkeypatch, [_ScriptSock([TimeoutError("timed out")])])
    e = transport_error(URL)
    assert isinstance(e, TransientConnectionError) and e.kind == "connect_timeout"


def test_urllib_timeout_in_the_tls_handshake_is_a_connect_timeout(monkeypatch, no_proxy):
    _Net(monkeypatch, [_ScriptSock()], [TimeoutError("_ssl.c:1000: The handshake operation timed out")])
    e = transport_error(URL)
    assert isinstance(e, TransientConnectionError) and e.kind == "connect_timeout"


def test_tunnel_close_is_retried_and_then_the_request_goes_through_the_tunnel(monkeypatch, via_proxy):
    body = ok_body()
    tunneled = _ScriptSock([*TUNNEL_OK, *head(200, len(body))], body)
    net = _Net(monkeypatch, [_ScriptSock([]), tunneled])
    a, clock = live_adapter(URL)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [2] and outcomes(records) == ["retry", "ok"]
    assert records[0]["error"].startswith("pre_send_close")
    assert net.handshakes == ["api.openai.com"]
    assert tunneled.sent.startswith(b"CONNECT api.openai.com:443") and b"POST /v1/chat/completions" in tunneled.sent


@pytest.mark.parametrize(
    "reply",
    [
        [b"HTTP/1.1 407 Proxy Authentication Required\r\n", b'Proxy-Authenticate: Basic realm="p"\r\n', b"\r\n"],
        [b"HTTP/1.1 502 Bad Gateway\r\n", b"Content-Length: 0\r\n", b"\r\n"],
        [b"HTTP/1.1 503 Service Unavailable\r\n", b"\r\n"],
    ],
    ids=["407", "502", "503"],
)
def test_urllib_proxy_refusing_the_tunnel_is_not_transient(monkeypatch, via_proxy, reply):
    _Net(monkeypatch, [_ScriptSock(reply)])
    e = transport_error(URL)
    assert type(e) is urllib.error.URLError and not isinstance(e, TransientConnectionError)
    # urllib's own wording, not a class-3 close, and not an HTTP 502/503 to retry.
    assert type(e.reason) is OSError and str(e.reason).startswith("Tunnel connection failed: ")
    assert reply[0].split(b" ", 1)[1].split(b"\r")[0].decode() in str(e.reason)


def test_proxy_refusing_the_tunnel_is_not_retried(monkeypatch, via_proxy):
    _Net(monkeypatch, [_ScriptSock([b"HTTP/1.1 502 Bad Gateway\r\n", b"\r\n"]), ok_sock("never")])
    a, clock = live_adapter(URL)
    with pytest.raises(AdapterError) as e:
        call(a)
    assert "Tunnel connection failed: 502" in str(e.value)
    assert clock.sleeps == [] and outcomes(call.records) == ["error"]


# Class 2: reset or abort at any stage, response body included --------------

STAGES = ["connect", "tls_handshake", "sending", "waiting", "body", "error_body"]


def _fail_at(stage, exc):
    """(url, conns, tls) failing with ``exc`` at ``stage``."""
    if stage == "connect":
        return HTTP_URL, [exc], []
    if stage == "tls_handshake":
        return URL, [_ScriptSock()], [exc]
    if stage == "sending":
        return HTTP_URL, [_ScriptSock(send=[None, exc])], []
    if stage == "waiting":
        return HTTP_URL, [_ScriptSock([exc])], []
    if stage == "body":
        return HTTP_URL, [_ScriptSock(head(200, 120), exc)], []
    return HTTP_URL, [_ScriptSock(head(503, 120, b"Service Unavailable"), exc)], []


@pytest.mark.parametrize("make", [reset, aborted], ids=["reset", "aborted"])
@pytest.mark.parametrize("stage", STAGES)
def test_urllib_reset_or_abort_at_any_stage_is_transient(monkeypatch, no_proxy, stage, make):
    url, conns, tls = _fail_at(stage, make())
    _Net(monkeypatch, conns, tls)
    e = transport_error(url)
    assert isinstance(e, TransientConnectionError) and e.kind == "connection_reset"
    assert type(make()).__name__ in str(e)


@pytest.mark.parametrize("make", [reset, aborted], ids=["reset", "aborted"])
@pytest.mark.parametrize("stage", ["connect", "waiting", "body"])
def test_reset_or_abort_is_retried_with_the_shared_backoff(monkeypatch, no_proxy, stage, make):
    url, conns, tls = _fail_at(stage, make())
    _Net(monkeypatch, [*conns, ok_sock()], tls)
    a, clock = live_adapter(url)
    text, records = call(a)
    assert text == "ok" and clock.sleeps == [2] and outcomes(records) == ["retry", "ok"]
    assert records[0]["error"].startswith("connection_reset")


def test_urllib_truncated_body_is_incomplete_read_not_transient(monkeypatch, no_proxy):
    body = ok_body()
    _Net(monkeypatch, [_ScriptSock(head(200, len(body)), body[:10])])  # peer closes, no reset
    e = transport_error()
    assert isinstance(e, http.client.IncompleteRead) and not isinstance(e, TransientConnectionError)


def test_truncated_body_is_not_retried(monkeypatch, no_proxy):
    body = ok_body()
    _Net(monkeypatch, [_ScriptSock(head(200, len(body)), body[:10]), ok_sock("never")])
    a, clock = live_adapter()
    with pytest.raises(AdapterError) as e:
        call(a)
    assert "IncompleteRead" in str(e.value) and not isinstance(e.value, AdapterReadTimeout)
    assert clock.sleeps == [] and outcomes(call.records) == ["error"]


# A close after the request was sent, before any response byte --------------


@pytest.mark.parametrize("url", [HTTP_URL, URL], ids=["http", "https_tls_truncation"])
def test_urllib_close_after_the_request_is_sent_is_not_transient(monkeypatch, no_proxy, url):
    # Over HTTPS a truncated TLS stream is read as an empty response.
    sock = _ScriptSock([b""])
    _Net(monkeypatch, [sock])
    e = transport_error(url)
    assert type(e) is http.client.RemoteDisconnected and not isinstance(e, TransientConnectionError)
    assert sock.sent.endswith(b'{"temperature": 0}')  # request line, headers and body were all sent


def test_close_after_the_request_is_sent_is_not_retried(monkeypatch, no_proxy):
    _Net(monkeypatch, [_ScriptSock([b""]), ok_sock("never")])
    a, clock = live_adapter()
    with pytest.raises(AdapterError) as e:
        call(a)
    assert "RemoteDisconnected" in str(e.value)
    assert clock.sleeps == [] and outcomes(call.records) == ["error"]


# Deterministic TLS errors -------------------------------------------------


@pytest.mark.parametrize("exc", [CERT_FAILED, PROTOCOL_ALERT, HANDSHAKE_ALERT], ids=["cert", "protocol", "alert"])
def test_urllib_deterministic_tls_errors_are_not_transient(monkeypatch, no_proxy, exc):
    _Net(monkeypatch, [_ScriptSock()], [exc])
    e = transport_error(URL)
    assert type(e) is urllib.error.URLError and e.reason is exc


@pytest.mark.parametrize("exc", [CERT_FAILED, PROTOCOL_ALERT], ids=["cert", "protocol"])
def test_deterministic_tls_errors_are_not_retried(monkeypatch, no_proxy, exc):
    _Net(monkeypatch, [_ScriptSock(), ok_sock("never")], [exc])
    a, clock = live_adapter(URL)
    with pytest.raises(AdapterError):
        call(a)
    assert clock.sleeps == [] and outcomes(call.records) == ["error"]


def test_urllib_dns_failure_is_not_transient(monkeypatch, no_proxy):
    _Net(monkeypatch, [socket.gaierror(-2, "Name or service not known")])
    e = transport_error()
    assert type(e) is urllib.error.URLError and isinstance(e.reason, socket.gaierror)


# One sequence and one counter for HTTP- and connection-class failures -----


def test_http_and_connection_failures_share_one_backoff_sequence_and_identical_bytes(monkeypatch, no_proxy):
    socks = [
        ok_sock(status=503),                                # HTTP 503
        _ScriptSock(send=[None, BROKEN_PIPE]),              # class 3 while sending the body
        aborted(),                                          # class 2 at connect
        _ScriptSock(head(200, 120), reset()),               # class 2 while reading the body
        ok_sock(status=502),                                # HTTP 502
        ok_sock(),
    ]
    _Net(monkeypatch, socks)
    a, clock = live_adapter()
    text, records = call(a)
    assert text == "ok"
    assert clock.sleeps == [2, 5, 15, 30, 60]  # not restarted when the failure kind changes
    assert [(r["status"], r["outcome"]) for r in records] == [
        (503, "retry"), (None, "retry"), (None, "retry"), (None, "retry"), (502, "retry"), (200, "ok")
    ]
    assert [r["error"].split(":")[0] for r in records[1:4]] == ["pre_send_close", "connection_reset", "connection_reset"]
    assert records[-1]["step_wait_s"] == sum(clock.sleeps)
    full = [s.sent for s in (socks[0], socks[3], socks[4], socks[5])]
    assert len(set(full)) == 1 and socks[1].writes == [full[0][: len(socks[1].writes[0])]]
    payload = full[0].split(b"\r\n\r\n", 1)[1]
    assert json.loads(payload)["temperature"] == 0
    assert KEY.encode() in full[0]  # sent as the bearer token...
    assert all(KEY not in json.dumps(r) for r in records)  # ...and never in a record
