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

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from .agent import TEMPERATURE, AdapterError, ConfigError, Message, parse_reply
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

# (url, headers, body, timeout_s) -> (http status, response body)
Transport = Callable[[str, Mapping[str, str], bytes, float], tuple[int, bytes]]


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


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """POST ``body``; an HTTP error status is returned, not raised."""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        finally:
            e.close()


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
    ):
        self.model = model
        self.url = completions_url(base_url)
        self.timeout_s = timeout_s
        self._api_key = api_key
        self._transport = transport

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
        try:
            return self._complete(messages)
        except AdapterError as e:
            raise AdapterError(redact(str(e), self._api_key)) from None
        except Exception as e:  # anything else: report the type and redacted text only
            raise AdapterError(redact(f"chat completions request failed: {e!r}", self._api_key)) from None

    def _complete(self, messages: Sequence[Message]) -> str:
        payload = json.dumps(self.request_body(messages), ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        transport = self._transport or default_transport
        status, raw = transport(self.url, headers, payload, self.timeout_s)
        data = _json_or_none(raw)
        if not 200 <= status < 300:
            raise AdapterError(f"chat completions request failed: HTTP {status}{_error_detail(data, raw, self._api_key)}")
        if not isinstance(data, dict):
            raise AdapterError("chat completions response is not a JSON object")
        if isinstance(data.get("error"), dict):
            raise AdapterError(f"chat completions request failed{_error_detail(data, raw, self._api_key)}")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AdapterError("chat completions response has no choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise AdapterError("chat completions response has no message")
        return reply_text(message)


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
    text = " ".join(redact(text, secret).split())[:_ERROR_DETAIL_CHARS]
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
