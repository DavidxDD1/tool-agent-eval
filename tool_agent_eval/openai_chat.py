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
500, 502, 503 and 504; a connection timeout or connection reset; and a 2xx
whose body is an error object saying the server or upstream is overloaded.
After the first failure at most 3 more attempts follow, after fixed backoffs
of 2, 5 and 15 seconds (``Retry-After`` is not used). Every attempt sends the
same request bytes. Nothing else is retried: other 4xx, other 5xx, a read
timeout and other 2xx error objects fail at once. Retries stay inside the
item's ``item_timeout_s`` wall clock; when the next backoff would reach its
end, the adapter raises :class:`~tool_agent_eval.agent.AdapterTimeout` and the
item is a timeout, not a runner error. Retries exhausted is an adapter error.
An :class:`~tool_agent_eval.agent.AdapterError` raised after the adapter made
requests carries the step's per-attempt record (``attempts``: attempt, status,
redacted-then-cut error), earlier retryable failures included.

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

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from .agent import TEMPERATURE, AdapterError, AdapterTimeout, ConfigError, Message, parse_reply
from .tools import LIMITS, TOOL_NAMES

API_KEY_ENV = "OPENAI_API_KEY"
BASE_URL_ENV = "OPENAI_BASE_URL"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
COMPLETIONS_PATH = "/chat/completions"
REQUEST_TIMEOUT_S = LIMITS["item_timeout_s"]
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
# Waits before retry 1, 2 and 3. Fixed: Retry-After is ignored.
RETRY_BACKOFF_S = (2, 5, 15)
_OVERLOADED = re.compile(r"(?i)overload|过载")

# (url, headers, body, timeout_s) -> (http status, response body).
# A transport raises TransientConnectionError for a connection timeout or a
# connection reset; anything else it raises is not retried.
Transport = Callable[[str, Mapping[str, str], bytes, float], tuple[int, bytes]]


class TransientConnectionError(OSError):
    """A connection timeout or connection reset: retried by the adapter.

    ``kind`` is ``"connect_timeout"`` or ``"connection_reset"``. A timeout
    after the connection is up (waiting for or reading the response) is not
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
                arguments = json.loads(raw)
            except (ValueError, RecursionError):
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


def _marking_connect(base: type[http.client.HTTPConnection]) -> type[http.client.HTTPConnection]:
    """``base`` whose ``connect`` (TCP, proxy tunnel, TLS handshake) reports a
    timeout or reset as :class:`TransientConnectionError`, so it can be told
    apart from a timeout while waiting for the response."""

    class Conn(base):  # type: ignore[valid-type, misc]
        def connect(self) -> None:
            try:
                super().connect()
            except TimeoutError as e:
                raise TransientConnectionError("connect_timeout", repr(e)) from e
            except ConnectionResetError as e:
                raise TransientConnectionError("connection_reset", repr(e)) from e

    Conn.__name__ = Conn.__qualname__ = f"ConnectMarking{base.__name__}"
    return Conn


_HTTPConnection = _marking_connect(http.client.HTTPConnection)
_HTTPSConnection = _marking_connect(http.client.HTTPSConnection)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPSConnection, req, context=self._context)  # type: ignore[attr-defined]


def _open(req: urllib.request.Request, timeout: float) -> Any:
    """``urlopen`` with the default handlers (proxies from the environment
    included), except that connect failures are marked."""
    return urllib.request.build_opener(_HTTPHandler, _HTTPSHandler).open(req, timeout=timeout)


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """POST ``body``; an HTTP error status is returned, not raised.

    Raises :class:`TransientConnectionError` for a connection timeout or a
    connection reset (``http.client.RemoteDisconnected``, a close without any
    response, is not counted as a reset). A timeout after connecting is raised
    as :class:`TimeoutError`; other failures propagate unchanged.
    """
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with _open(req, timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        finally:
            e.close()
    except urllib.error.URLError as e:
        # urllib wraps failures before the response (connect, send) in URLError.
        reason = e.reason
        if isinstance(reason, TransientConnectionError):
            raise reason from None
        if isinstance(reason, ConnectionResetError) and not isinstance(reason, http.client.RemoteDisconnected):
            raise TransientConnectionError("connection_reset", repr(reason)) from None
        if isinstance(reason, TimeoutError):
            raise TimeoutError(f"timed out after connecting: {reason!r}") from None
        raise
    except http.client.RemoteDisconnected:
        raise
    except ConnectionResetError as e:
        raise TransientConnectionError("connection_reset", repr(e)) from None


default_transport: Transport = urllib_transport

_BEARER = re.compile(r"(?i)\bbearer\s+[^\s'\",]+")


def redact(text: str, secret: str) -> str:
    """``text`` with the key and any bearer token replaced."""
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return _BEARER.sub("Bearer [REDACTED]", text)


def completions_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    return base if base.endswith(COMPLETIONS_PATH) else base + COMPLETIONS_PATH


# --------------------------------------------------------------------------
# The adapter
# --------------------------------------------------------------------------


class OpenAIChatAdapter:
    """Chat Completions adapter. ``complete(messages) -> str``; temperature 0."""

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
    ):
        self.model = model
        self.url = completions_url(base_url)
        self.timeout_s = timeout_s
        self._api_key = api_key
        self._transport = transport
        self._clock = clock
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"OpenAIChatAdapter(model={self.model!r}, url={self.url!r})"

    def request_body(self, messages: Sequence[Message]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": to_chat_messages(messages),
            "temperature": TEMPERATURE,
        }
        tools = tool_definitions(_allowed_tools(messages))
        if tools:
            body["tools"] = tools
        return body

    def complete(self, messages: Sequence[Message]) -> str:
        """One reply; retries are bounded by ``timeout_s`` from now."""
        return self.complete_within(messages, self.timeout_s, lambda record: None)

    def complete_within(
        self,
        messages: Sequence[Message],
        budget_s: float,
        on_retry: Callable[[dict[str, Any]], None],
    ) -> str:
        """One reply, with transient failures retried inside ``budget_s``
        seconds (the time left on the item's wall clock).

        ``on_retry`` gets one record per failed, retryable attempt:
        ``attempt`` (1-based), ``status`` (HTTP status or ``None``), ``error``
        (redacted, then cut like other error details), ``outcome`` (``retry``,
        ``timeout`` or ``exhausted``) and ``backoff_s``. Raises
        :class:`AdapterTimeout` when the budget leaves no room for another
        attempt, :class:`AdapterError` for anything else that fails. That
        error's ``attempts`` lists every attempt of this call (``attempt``,
        ``status``, ``error`` redacted, then cut), so a run that stops on it
        still has the record of each retry.
        """
        try:
            return self._complete(messages, budget_s, on_retry)
        except AdapterTimeout:
            raise
        except AdapterError as e:
            raise AdapterError(redact(str(e), self._api_key), attempts=e.attempts) from None
        except Exception as e:  # anything else: report the type and redacted text only
            raise AdapterError(redact(f"chat completions request failed: {e!r}", self._api_key)) from None

    def _complete(
        self, messages: Sequence[Message], budget_s: float, on_retry: Callable[[dict[str, Any]], None]
    ) -> str:
        deadline = self._clock() + budget_s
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
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise AdapterTimeout(f"item wall clock ran out before attempt {attempt}")
            try:
                return self._attempt(transport, headers, payload, min(self.timeout_s, remaining))
            except _Transient as t:
                failure = t
            except _NotRetried as e:
                message = str(e) if attempt == 1 else f"{e} (attempt {attempt}, not retryable)"
                raise self._failed(attempts, attempt, e.status, str(e), message) from None
            except TimeoutError as e:  # after connecting: never retried
                if self._clock() >= deadline:
                    raise AdapterTimeout(f"item wall clock ran out during attempt {attempt}") from None
                message = f"chat completions request timed out (attempt {attempt}): {e!r}"
                raise self._failed(attempts, attempt, None, message, message) from None
            except Exception as e:  # any other transport failure: not retried
                message = f"chat completions request failed: {e!r}"
                raise self._failed(attempts, attempt, None, message, message) from None

            record = {"attempt": attempt, "status": failure.status, "error": failure.detail}
            attempts.append(record)
            retries_done = attempt - 1
            if retries_done >= len(RETRY_BACKOFF_S):
                on_retry({**record, "outcome": "exhausted", "backoff_s": None})
                raise AdapterError(
                    f"chat completions request failed after {attempt} attempts "
                    f"({retries_done} retries exhausted): {failure.detail}",
                    attempts=attempts,
                )
            backoff = RETRY_BACKOFF_S[retries_done]
            if self._clock() + backoff >= deadline:
                on_retry({**record, "outcome": "timeout", "backoff_s": None})
                raise AdapterTimeout(
                    f"item wall clock leaves no room for retry {retries_done + 1} "
                    f"after a {backoff} s backoff; last failure: {failure.detail}"
                )
            on_retry({**record, "outcome": "retry", "backoff_s": backoff})
            self._sleep(backoff)

    def _failed(
        self, attempts: list[dict[str, Any]], attempt: int, status: int | None, error: str, message: str
    ) -> AdapterError:
        """Record the attempt that failed without a retry and return the error
        to raise, carrying every attempt of this call. Redact first, then cut."""
        attempts.append({"attempt": attempt, "status": status, "error": _clip(redact(error, self._api_key))})
        return AdapterError(redact(message, self._api_key), attempts=attempts)

    def _attempt(self, transport: Transport, headers: Mapping[str, str], payload: bytes, timeout: float) -> str:
        """One request. Raises :class:`_Transient` for a retryable failure and
        :class:`_NotRetried` for a response that is not retried."""
        try:
            status, raw = transport(self.url, headers, payload, timeout)
        except TransientConnectionError as e:
            raise _Transient(None, _clip(redact(str(e), self._api_key))) from None
        try:
            return self._reply(status, raw)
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
        return reply_text(message)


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
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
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
    base_url = (environ.get(BASE_URL_ENV) or "").strip() or DEFAULT_BASE_URL
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(f"{BASE_URL_ENV} must be an http(s) URL")
    return OpenAIChatAdapter(model, api_key, base_url)
