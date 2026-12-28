"""The v1 production chat adapter: OpenAI-compatible Chat Completions with
tool / function calling (REQUIREMENTS §5.2).

Configuration comes only from environment variables:

- ``OPENAI_API_KEY``: the key, sent as a bearer token and nowhere else.
- ``OPENAI_BASE_URL``: the endpoint; unset, empty or blank means the official
  OpenAI address ``https://api.openai.com/v1``.
- ``TOOL_AGENT_EVAL_MODEL``: the request ``model`` and the identifier written
  to reports (read by :func:`tool_agent_eval.agent.model_from_env`).

Every request carries ``temperature`` 0. An endpoint that rejects it is an
adapter error (runner exit code 3); the parameter is never dropped to retry.

Transient failures of one request are retried (REQUIREMENTS §5.2): HTTP 429,
500, 502, 503 and 504; a connection-class failure; and a 2xx whose body is an
error object saying the server or upstream is overloaded. Every attempt sends
the same request bytes (temperature 0 included). Nothing else is retried:
other 4xx, other 5xx, a read timeout and other 2xx error objects fail at once.

Connection-class failures are split by whether the request has finished being
sent (see :func:`_transient`): a timeout while connecting (TCP, proxy tunnel,
TLS handshake); a peer reset or abort at any stage, response body included;
and a peer close or interrupt before the request was fully sent (TLS EOF or
close_notify, a broken pipe, a proxy that closes the tunnel without a
response). The official urllib transport tracks that boundary with a phase
flag on its connection. A close after the request was sent (no response, or a
truncated one), a refused connection, DNS failure, a deterministic TLS error
and a proxy that refuses the tunnel are not retried. They share the one
backoff sequence and the two overload-wait caps below with the HTTP failures.

After a retryable failure the adapter waits a fixed backoff: 2, 5, 15, 30, 60
and 120 seconds, then 300 seconds every time after that (``Retry-After`` is
never read). There is no cap on the number of attempts. Instead, overload
wait (the wall clock of each failed retryable attempt, from sending to its
return, plus the backoff after it) has two cumulative caps from ``LIMITS``:
``adapter_retry_wait_step_s`` for one step (one :meth:`complete_step` call
with all its retries) and ``adapter_retry_wait_run_s`` for the whole run (this
adapter instance, i.e. every item and step of the process). After a failed
attempt returns its time is added; if either total is then strictly greater
than its cap, or would be after the next backoff, the adapter neither waits
nor tries again and raises :class:`~tool_agent_eval.agent.OverloadCapExceeded`
(runner exit code 3). Equal to a cap is still allowed.

Overload wait does not count toward the item's ``item_timeout_s``: the agent
loop subtracts the ``step_wait_s`` this adapter reports. The adapter itself
knows nothing of the item's clock and never cuts an attempt short for it;
each attempt has the same fixed transport timeout. A timeout after the
connection is up raises :class:`~tool_agent_eval.agent.AdapterReadTimeout`
and the loop decides whether that is an item timeout or a runner error.
An :class:`~tool_agent_eval.agent.AdapterError` raised after the adapter made
requests carries the step's per-attempt records (``attempts``), earlier
retryable failures included, and the step and run totals.

The loop's contract stays "message list in, one text out". Inside, this
adapter maps between the loop's §5.2 messages and native function calling:

- Outgoing: an assistant §5.2 ``{"type": "tool", ...}`` reply that the loop
  answered with a ``role: tool`` message becomes an assistant message with one
  ``tool_calls`` entry, and that tool message gets the matching
  ``tool_call_id``. Every other message (including the loop's ``role: user``
  corrections) is sent with its role and text unchanged.
- Incoming: a native ``tool_calls`` reply becomes the §5.2 tool JSON text for
  the first call only (one JSON object per step); a plain ``content`` reply is
  returned as is.

The key never appears in a message, trace, report, error text or ``repr``.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

from ._json import decode_json
from .agent import (
    MODEL_ENV,
    TEMPERATURE,
    AdapterError,
    AdapterReadTimeout,
    ConfigError,
    Message,
    OverloadCapExceeded,
    parse_reply,
)
from .tools import LIMITS, TOOL_NAMES

API_KEY_ENV = "OPENAI_API_KEY"
BASE_URL_ENV = "OPENAI_BASE_URL"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
COMPLETIONS_PATH = "/chat/completions"
# Socket timeout of every attempt (connect, and each wait for response bytes).
# Fixed: never the time left on the item's clock, so an attempt in flight is
# not cut off at the item's counted deadline (§5.2).
REQUEST_TIMEOUT_S = 120
_ERROR_DETAIL_CHARS = 300
# Sent on every request. Without it the official urllib transport sends
# urllib's default "Python-urllib/3.x", which some reverse proxies in front of
# compatible endpoints reject with 403 (e.g. Cloudflare error 1010). A fixed,
# common desktop-browser value; never generated per request.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Transient failures (REQUIREMENTS §5.2). Anything not listed is not retried.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Waits after failure 1..6; every later failure waits RETRY_BACKOFF_TAIL_S.
# Fixed: Retry-After is ignored.
RETRY_BACKOFF_S = (2, 5, 15, 30, 60, 120)
RETRY_BACKOFF_TAIL_S = 300
STEP_WAIT_CAP = "adapter_retry_wait_step_s"
RUN_WAIT_CAP = "adapter_retry_wait_run_s"
_OVERLOADED = re.compile(r"(?i)overload|过载")

# (url, headers, body, timeout_s) -> (http status, response body).
# A transport raises TransientConnectionError for a connection-class failure
# (§5.2); anything else it raises is not retried.
Transport = Callable[[str, Mapping[str, str], bytes, float], tuple[int, bytes]]


def backoff_s(failure: int) -> int:
    """The wait after the ``failure``-th failed attempt of a step (1-based)."""
    return RETRY_BACKOFF_S[failure - 1] if failure <= len(RETRY_BACKOFF_S) else RETRY_BACKOFF_TAIL_S


def _utc_ms(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class TransientConnectionError(OSError):
    """A connection-class failure (§5.2): retried by the adapter.

    ``kind`` is ``"connect_timeout"`` (while connecting: TCP, proxy tunnel or
    TLS handshake), ``"connection_reset"`` (a peer reset or abort, at any
    stage) or ``"pre_send_close"`` (the peer closed or interrupted the
    connection before the request was fully sent). A timeout after the
    connection is up (sending, or waiting for or reading the response) is not
    one of these.
    """

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


# --------------------------------------------------------------------------
# Tool schemas (the four repository tools, §4; no others)
# --------------------------------------------------------------------------

_FIELD_TYPE = {"type": "string", "enum": ["string", "integer", "number"]}

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "fetch_url": {
        "description": "Return the page prefetched for this task. url must be one of source_urls, character for character.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    "extract_fields": {
        "description": "Record 1 to 8 field values, each with evidence copied from the fetched text of source_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string"},
                "fields": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "type": _FIELD_TYPE,
                            "value": {"type": "string"},
                            "evidence": {"type": "string"},
                        },
                        "required": ["name", "type", "value", "evidence"],
                    },
                },
            },
            "required": ["source_id", "fields"],
        },
    },
    "calculate": {
        "description": "Evaluate an arithmetic expression (digits, decimal point, + - * / parentheses, spaces).",
        "parameters": {
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
        },
    },
    "cite": {
        "description": "Record one citation for an answer field, with evidence copied from a fetched page.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "evidence": {"type": "string"},
                "field": {"type": "string"},
            },
            "required": ["url", "evidence", "field"],
        },
    },
}
assert tuple(TOOL_SCHEMAS) == TOOL_NAMES


def tool_definitions(allowed: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """Function definitions for the repository tools, in ``TOOL_NAMES`` order,
    limited to ``allowed`` when given. Unknown names are ignored."""
    names = [n for n in TOOL_NAMES if allowed is None or n in allowed]
    return [{"type": "function", "function": {"name": n, **TOOL_SCHEMAS[n]}} for n in names]


def _allowed_tools(messages: Sequence[Message]) -> list[str] | None:
    """``allowed_tools`` from the first user message (the §5.1 task), if readable."""
    for m in messages:
        if m.get("role") == "user":
            task = parse_reply(m.get("content", ""))
            allowed = task.get("allowed_tools") if task else None
            if isinstance(allowed, list) and all(isinstance(a, str) for a in allowed):
                return allowed
            return None
    return None


# --------------------------------------------------------------------------
# Message mapping
# --------------------------------------------------------------------------


def _arguments_text(arguments: Any) -> str:
    # A string is what an unparseable native ``arguments`` was kept as; send it back unchanged.
    return arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)


def _tool_name_text(name: Any) -> str:
    return name if isinstance(name, str) else json.dumps(name, ensure_ascii=False)


def to_chat_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    """The loop's messages as Chat Completions messages.

    An assistant reply directly followed by a ``role: tool`` message was a
    §5.2 tool call (the loop only appends a tool message after one); it is sent
    as a native ``tool_calls`` entry paired with that message's
    ``tool_call_id``. Everything else keeps its role and text.
    """
    out: list[dict[str, Any]] = []
    n = 0
    for i, m in enumerate(messages):
        role, content = m["role"], m["content"]
        nxt = messages[i + 1]["role"] if i + 1 < len(messages) else None
        obj = parse_reply(content) if role == "assistant" and nxt == "tool" else None
        if obj is not None and obj.get("type") == "tool":
            n += 1
            out.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{n}",
                            "type": "function",
                            "function": {
                                "name": _tool_name_text(obj.get("name")),
                                "arguments": _arguments_text(obj.get("arguments")),
                            },
                        }
                    ],
                }
            )
        elif role == "tool":
            prev = out[-1] if out else {}
            if not prev.get("tool_calls"):
                raise AdapterError("a tool message does not follow a tool call; cannot map it to tool_call_id")
            out.append({"role": "tool", "tool_call_id": prev["tool_calls"][0]["id"], "content": content})
        else:
            out.append({"role": role, "content": content})
    return out


def reply_text(message: Mapping[str, Any]) -> str:
    """A Chat Completions assistant message as the one text the loop expects."""
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        fn = calls[0].get("function") if isinstance(calls[0], dict) else None
        if not isinstance(fn, dict):
            raise AdapterError("malformed tool_calls in the chat completions response")
        raw = fn.get("arguments")
        arguments: Any = raw
        if isinstance(raw, str):
            try:
                arguments = decode_json(raw)
            except ValueError:
                arguments = raw  # left for the tool to reject as invalid_arguments
        return json.dumps(
            {"type": "tool", "name": fn.get("name"), "arguments": arguments}, ensure_ascii=False
        )
    content = message.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    raise AdapterError(f"unexpected content type {type(content).__name__} in the chat completions response")


# --------------------------------------------------------------------------
# Transport and redaction
# --------------------------------------------------------------------------


# Phases of one urllib request on its connection. The §5.2 boundary is
# whether the request has finished being sent: ``_SENT`` is set only after
# the request line, headers and body were all written without error.
_IDLE = "idle"  # nothing attempted yet
_CONNECTING = "connecting"  # TCP connect, then the TLS handshake
_TUNNELING = "tunneling"  # proxy CONNECT sent / its reply awaited
_SENDING = "sending"  # connected; writing the request line, headers and body
_SENT = "sent"  # request fully sent; waiting for or reading the response
_PRE_SEND = frozenset({_CONNECTING, _TUNNELING, _SENDING})


def _transient(e: BaseException, phase: str) -> TransientConnectionError | None:
    """``e`` as a §5.2 connection-class failure in ``phase``, else ``None``.

    1. A timeout while connecting (TCP, proxy tunnel, TLS handshake). Later
       timeouts are read timeouts.
    2. A peer reset or abort in any phase (``ConnectionResetError`` other than
       ``RemoteDisconnected``, ``ConnectionAbortedError``).
    3. Before the request was fully sent: a TLS EOF (``SSLEOFError``), a TLS
       close (``SSLZeroReturnError``), a broken pipe, or a proxy closing the
       tunnel without a response (``RemoteDisconnected`` while tunneling).

    The type alone never decides 1 and 3: the same exception after the
    request was sent (e.g. ``RemoteDisconnected``, ``SSLEOFError``) is not
    retried. Anything else, a refused tunnel (``OSError("Tunnel connection
    failed: ...")``), certificate and other TLS errors and ``IncompleteRead``
    included, is not one either.
    """
    if isinstance(e, TransientConnectionError):
        return e
    kind = None
    if isinstance(e, TimeoutError):
        if phase in (_CONNECTING, _TUNNELING):
            kind = "connect_timeout"
    elif isinstance(e, http.client.RemoteDisconnected):
        if phase == _TUNNELING:
            kind = "pre_send_close"
    elif isinstance(e, (ConnectionResetError, ConnectionAbortedError)):
        kind = "connection_reset"
    elif isinstance(e, (ssl.SSLEOFError, ssl.SSLZeroReturnError, BrokenPipeError)):
        if phase in _PRE_SEND:
            kind = "pre_send_close"
    return None if kind is None else TransientConnectionError(kind, repr(e))


@contextlib.contextmanager
def _marking(phase: Callable[[], str]) -> Iterator[None]:
    """Re-raise a connection-class failure as :class:`TransientConnectionError`,
    classified by the phase current when it was raised; anything else as is."""
    try:
        yield
    except Exception as e:
        t = _transient(e, phase())
        if t is None or t is e:
            raise
        raise t from e


class _MarkingResponse(http.client.HTTPResponse):
    """A response whose body read marks a reset or abort. A response only
    exists once the request was sent, so its phase is always ``_SENT``."""

    def read(self, amt: int | None = None) -> bytes:
        with _marking(lambda: _SENT):
            return super().read(amt)


def _marking_connection(base: type[http.client.HTTPConnection]) -> type[http.client.HTTPConnection]:
    """``base`` that tracks the phase of its request in ``phase`` and reports
    connection-class failures as :class:`TransientConnectionError`."""

    class Conn(base):  # type: ignore[valid-type, misc]
        response_class = _MarkingResponse
        phase = _IDLE

        def connect(self) -> None:
            # TCP, then the proxy tunnel (see _tunnel), then the TLS handshake.
            self.phase = _CONNECTING
            with _marking(lambda: self.phase):
                super().connect()
            self.phase = _SENDING

        def _tunnel(self) -> None:
            self.phase = _TUNNELING
            super()._tunnel()  # type: ignore[misc]
            self.phase = _CONNECTING

        def request(self, *args: Any, **kwargs: Any) -> None:
            # Connects on the first send (auto_open) unless already connected.
            self.phase = _SENDING if self.sock is not None else _IDLE
            with _marking(lambda: self.phase):
                super().request(*args, **kwargs)
            self.phase = _SENT  # request line, headers and body all written

        def getresponse(self) -> http.client.HTTPResponse:
            with _marking(lambda: self.phase):
                return super().getresponse()

    Conn.__name__ = Conn.__qualname__ = f"PhaseMarking{base.__name__}"
    return Conn


_HTTPConnection = _marking_connection(http.client.HTTPConnection)
_HTTPSConnection = _marking_connection(http.client.HTTPSConnection)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPSConnection, req, context=self._context)  # type: ignore[attr-defined]


def _open(req: urllib.request.Request, timeout: float) -> Any:
    """``urlopen`` with the default handlers (proxies from the environment
    included), except that connections mark connection-class failures."""
    return urllib.request.build_opener(_HTTPHandler, _HTTPSHandler).open(req, timeout=timeout)


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """POST ``body``; an HTTP error status is returned, not raised.

    Raises :class:`TransientConnectionError` for a §5.2 connection-class
    failure (classified by the connection's phase, see :func:`_transient`),
    including a reset while reading an error status's body. A timeout after
    connecting is raised as :class:`TimeoutError`; other failures
    (``RemoteDisconnected`` after sending, ``IncompleteRead``, a refused
    connection or tunnel, DNS and TLS errors, ...) propagate unchanged.
    """
    req = urllib.request.Request(url, data=body, method="POST")
    for name, value in headers.items():
        if name.lower() == "authorization":
            req.add_unredirected_header(name, value)
        else:
            req.add_header(name, value)
    try:
        with _open(req, timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        finally:
            e.close()
    except urllib.error.URLError as e:
        # urllib wraps failures before the response (connect, send) in URLError;
        # the connection already marked the connection-class ones.
        reason = e.reason
        if isinstance(reason, TransientConnectionError):
            raise reason from None
        if isinstance(reason, TimeoutError):
            raise TimeoutError(f"timed out after connecting: {reason!r}") from None
        raise


default_transport: Transport = urllib_transport

_BEARER = re.compile(r"(?i)\bbearer\s+[^\s'\",]+")


def redact(text: str, secret: str) -> str:
    """``text`` with the key and any bearer token replaced."""
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return _BEARER.sub("Bearer [REDACTED]", text)


def completions_url(base_url: str) -> str:
    parts = urlsplit(base_url.strip())
    path = parts.path.rstrip("/")
    if not path.endswith(COMPLETIONS_PATH):
        path += COMPLETIONS_PATH
    return parts._replace(path=path).geturl()


# --------------------------------------------------------------------------
# The adapter
# --------------------------------------------------------------------------


class OpenAIChatAdapter:
    """Chat Completions adapter. ``complete(messages) -> str``; temperature 0.

    ``run_wait_s`` is the run's cumulative overload wait: one adapter
    instance serves one run, so it carries across items and steps.
    """

    temperature = TEMPERATURE

    def __init__(
        self,
        model: str,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        transport: Transport | None = None,
        timeout_s: float = REQUEST_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        step_wait_cap_s: float = LIMITS[STEP_WAIT_CAP],
        run_wait_cap_s: float = LIMITS[RUN_WAIT_CAP],
    ):
        self.model = model
        self.url = completions_url(base_url)
        self.timeout_s = timeout_s
        self.step_wait_cap_s = step_wait_cap_s
        self.run_wait_cap_s = run_wait_cap_s
        self.run_wait_s = 0.0
        self._api_key = api_key
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._now = now

    def __repr__(self) -> str:
        return f"OpenAIChatAdapter(model={self.model!r})"

    def request_body(self, messages: Sequence[Message]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": to_chat_messages(messages),
            "temperature": TEMPERATURE,
        }
        # Flash otherwise defaults to thinking mode, which ignores temperature.
        if self.model == "deepseek-flash":
            body["thinking"] = {"type": "disabled"}
        tools = tool_definitions(_allowed_tools(messages))
        if tools:
            body["tools"] = tools
        return body

    def complete(self, messages: Sequence[Message]) -> str:
        """One reply, with transient failures retried (see :meth:`complete_step`)."""
        return self.complete_step(messages, lambda record: None)

    def complete_step(self, messages: Sequence[Message], on_attempt: Callable[[dict[str, Any]], None]) -> str:
        """One reply for one step, with transient failures retried under the
        backoff sequence and the two overload-wait caps.

        ``on_attempt`` gets one record per attempt, except a lone successful
        first attempt (see :class:`~tool_agent_eval.agent.RetryingChatAdapter`
        for the keys). Raises :class:`OverloadCapExceeded` when a cap stops
        the retries, :class:`AdapterReadTimeout` for a read timeout, and
        :class:`AdapterError` for anything else that fails. Each carries every
        attempt of this step in ``attempts``, plus ``step_wait_s`` and
        ``run_wait_s``.
        """
        try:
            return self._complete(messages, on_attempt)
        except AdapterError as e:
            cls = next((c for c in (OverloadCapExceeded, AdapterReadTimeout) if isinstance(e, c)), AdapterError)
            raise cls(
                redact(str(e), self._api_key),
                attempts=e.attempts,
                step_wait_s=e.step_wait_s,
                run_wait_s=e.run_wait_s,
                cap=e.cap,
            ) from None
        except Exception as e:  # anything else: report the type and redacted text only
            raise AdapterError(redact(f"chat completions request failed: {e!r}", self._api_key)) from None

    def _cap_hit(self, step_wait: float, run_wait: float) -> str | None:
        """The ``limits`` key of a cap the totals exceed (strictly), if any."""
        if step_wait > self.step_wait_cap_s:
            return STEP_WAIT_CAP
        if run_wait > self.run_wait_cap_s:
            return RUN_WAIT_CAP
        return None

    def _complete(self, messages: Sequence[Message], on_attempt: Callable[[dict[str, Any]], None]) -> str:
        # Built once: every attempt sends exactly these bytes (temperature 0 included).
        payload = json.dumps(self.request_body(messages), ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        transport = self._transport or default_transport
        attempts: list[dict[str, Any]] = []  # every attempt so far; carried by the AdapterError
        step_wait = 0.0
        attempt = 0

        def record(status: int | None, error: str | None, outcome: str, backoff: int | None,
                   stamp: str, duration: float) -> dict[str, Any]:
            rec = {
                "attempt": attempt,
                "status": status,
                "error": None if error is None else _clip(redact(error, self._api_key)),
                "outcome": outcome,
                "backoff_s": backoff,
                "timestamp": stamp,
                "duration_s": round(duration, 6),
                "step_wait_s": round(step_wait, 6),
                "run_wait_s": round(self.run_wait_s, 6),
            }
            attempts.append(rec)
            on_attempt(dict(rec))
            return rec

        def failed(cls: type[AdapterError], message: str, cap: str | None = None) -> AdapterError:
            return cls(
                redact(message, self._api_key),
                attempts=attempts,
                step_wait_s=round(step_wait, 6),
                run_wait_s=round(self.run_wait_s, 6),
                cap=cap,
            )

        while True:
            attempt += 1
            stamp = _utc_ms(self._now())
            sent = self._clock()
            try:
                status, text = self._attempt(transport, headers, payload, self.timeout_s)
            except _Transient as t:
                failure = t
            except _NotRetried as e:
                record(e.status, str(e), "error", None, stamp, self._clock() - sent)
                message = str(e) if attempt == 1 else f"{e} (attempt {attempt}, not retryable)"
                raise failed(AdapterError, message) from None
            except TimeoutError as e:  # after connecting: never retried
                record(None, f"read timeout: {e!r}", "read_timeout", None, stamp, self._clock() - sent)
                raise failed(
                    AdapterReadTimeout, f"chat completions request timed out (attempt {attempt}): {e!r}"
                ) from None
            except Exception as e:  # any other transport failure: not retried
                message = f"chat completions request failed: {e!r}"
                record(None, message, "error", None, stamp, self._clock() - sent)
                raise failed(AdapterError, message) from None
            else:
                if attempt > 1:  # a lone first-attempt success is not a retry record
                    record(status, None, "ok", None, stamp, self._clock() - sent)
                return text

            # A failed, retryable attempt: its whole duration is overload wait.
            duration = self._clock() - sent
            step_wait += duration
            self.run_wait_s += duration
            backoff = backoff_s(attempt)
            cap = self._cap_hit(step_wait, self.run_wait_s)
            why = "exceeds"
            if cap is None:
                cap = self._cap_hit(step_wait + backoff, self.run_wait_s + backoff)
                why = f"would exceed with the next {backoff} s backoff"
            applied_backoff = None
            if cap is None:
                waited_from = self._clock()
                self._sleep(backoff)
                waited = self._clock() - waited_from
                step_wait += waited
                self.run_wait_s += waited
                # Actual sleep may exceed the requested backoff. Check the
                # wall clock again before issuing another billable request.
                applied_backoff = backoff
                cap = self._cap_hit(step_wait, self.run_wait_s)
                why = "exceeds after backoff"
            if cap is not None:
                record(failure.status, failure.detail, "cap_exceeded", applied_backoff, stamp, duration)
                limit = self.step_wait_cap_s if cap == STEP_WAIT_CAP else self.run_wait_cap_s
                raise failed(
                    OverloadCapExceeded,
                    f"chat completions request failed after {attempt} attempts: overload wait {why} "
                    f"{cap} ({limit:g} s) (step {step_wait:.3f} s, run {self.run_wait_s:.3f} s); "
                    f"last failure: {failure.detail}",
                    cap,
                ) from None
            record(failure.status, failure.detail, "retry", backoff, stamp, duration)

    def _attempt(
        self, transport: Transport, headers: Mapping[str, str], payload: bytes, timeout: float
    ) -> tuple[int, str]:
        """One request: ``(status, reply text)``. Raises :class:`_Transient` for
        a retryable failure and :class:`_NotRetried` for a response that is not
        retried."""
        try:
            status, raw = transport(self.url, headers, payload, timeout)
        except TransientConnectionError as e:
            raise _Transient(None, _clip(redact(str(e), self._api_key))) from None
        try:
            return status, self._reply(status, raw)
        except AdapterError as e:
            raise _NotRetried(status, str(e)) from None

    def _reply(self, status: int, raw: bytes) -> str:
        data = _json_or_none(raw)
        if not 200 <= status < 300:
            detail = f"HTTP {status}{_error_detail(data, raw, self._api_key)}"
            if status in RETRY_STATUSES:
                raise _Transient(status, detail)
            raise AdapterError(f"chat completions request failed: {detail}")
        if not isinstance(data, dict):
            raise AdapterError("chat completions response is not a JSON object")
        if isinstance(data.get("error"), dict):
            detail = _error_detail(data, raw, self._api_key)
            if _is_overloaded(data["error"]):
                raise _Transient(status, f"HTTP {status} error object{detail}")
            raise AdapterError(f"chat completions request failed{detail}")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AdapterError("chat completions response has no choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise AdapterError("chat completions response has no message")
        text = reply_text(message)
        # A gateway can echo credentials even on HTTP 200. Block the reply
        # before a later request or a final field can persist it. Check the
        # decoded object too when JSON escapes could conceal the literal key.
        if self._api_key and (
            self._api_key in text or ("\\" in text and self._api_key in str(parse_reply(text)))
        ):
            raise AdapterError("chat completions response contains the configured credential")
        return text


class _Transient(Exception):
    """A failed attempt that §5.2 allows to retry; ``detail`` is already redacted."""

    def __init__(self, status: int | None, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _NotRetried(AdapterError):
    """A response that §5.2 does not retry, with its HTTP ``status``."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _is_overloaded(err: Mapping[str, Any]) -> bool:
    """A 2xx error object that says the server or upstream is overloaded."""
    return any(isinstance(err.get(k), str) and _OVERLOADED.search(err[k]) for k in ("message", "type", "code"))


def _clip(text: str) -> str:
    return " ".join(text.split())[:_ERROR_DETAIL_CHARS]


def _json_or_none(raw: bytes) -> Any:
    try:
        return decode_json(raw.decode("utf-8"))
    except ValueError:
        return None


def _error_detail(data: Any, raw: bytes, secret: str) -> str:
    """Redact first, then cut: a key straddling the cut must not leave its prefix behind."""
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict) and isinstance(err.get("message"), str):
        text = err["message"]
    elif isinstance(err, str):
        text = err
    else:
        text = raw.decode("utf-8", "replace")
    text = _clip(redact(text, secret))
    return f": {text}" if text else ""


def adapter_from_env(model: str, environ: Mapping[str, str]) -> OpenAIChatAdapter:
    """The production adapter, or :class:`ConfigError` before any run state exists."""
    api_key = (environ.get(API_KEY_ENV) or "").strip()
    if not api_key:
        raise ConfigError(f"{API_KEY_ENV} is not set; the production chat adapter needs it")
    if not all("!" <= c <= "~" for c in api_key):
        raise ConfigError(f"{API_KEY_ENV} must be a single ASCII bearer token")
    base_url = (environ.get(BASE_URL_ENV) or "").strip() or DEFAULT_BASE_URL
    if api_key in model:
        raise ConfigError(f"{MODEL_ENV} must not contain the configured credential")
    try:
        parts = urlsplit(base_url)
        valid = (
            parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
            and parts.username is None and "#" not in base_url and not re.search(r"[\x00-\x20\x7f]", base_url)
        )
    except ValueError:  # malformed IPv6 or port; never print the supplied URL
        valid = False
    if not valid:
        raise ConfigError(f"{BASE_URL_ENV} must be an http(s) URL without userinfo, whitespace or fragments")
    if api_key in base_url:
        raise ConfigError(f"{BASE_URL_ENV} must not contain the configured credential")
    return OpenAIChatAdapter(model, api_key, base_url)
