"""The agent loop and the chat adapter seam (REQUIREMENTS §5.1, §5.2).

The loop only sees :class:`AgentTask`, the four agent-visible parts of a
suite item (``question``, ``source_urls``, ``allowed_tools`` and
``answer_fields``). It never reads ``id``, ``gold``, ``scoring``,
``require_tools``, ``min_citations``, ``notes`` or ``example``. Tool calls go
through an executor (:class:`tool_agent_eval.tools.ItemTools`) that the runner
builds; ``fetch_url`` there only reads the runner's prefetch record.

One step is one model round trip. The loop stops at a structurally valid
``final``, after ``max_steps`` steps, or when the ``item_timeout_s`` wall
clock runs out (prefetch is not part of it).
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from .tools import LIMITS

SYSTEM_PROMPT_PATH = Path(__file__).with_name("system_prompt.txt")
MODEL_ENV = "TOOL_AGENT_EVAL_MODEL"
TEMPERATURE = 0

Message = dict[str, str]


def system_prompt() -> str:
    """The single, item-independent system prompt template."""
    return SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# What the agent may see
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentTask:
    question: str
    source_urls: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    answer_fields: tuple[Mapping[str, Any], ...]

    @property
    def field_names(self) -> list[str]:
        return [f["name"] for f in self.answer_fields]


def agent_task(item: Mapping[str, Any]) -> AgentTask:
    """Copy only the agent-visible parts of a suite item (EVAL_SPEC §2).

    An omitted ``computed`` becomes ``false``.
    """
    fields = tuple(
        {
            "name": f["name"],
            "type": f["type"],
            "description": f["description"],
            "computed": f.get("computed", False) is True,
        }
        for f in item["answer_fields"]
    )
    return AgentTask(
        question=item["question"],
        source_urls=tuple(item["source_urls"]),
        allowed_tools=tuple(item["allowed_tools"]),
        answer_fields=fields,
    )


def build_user_message(task: AgentTask) -> str:
    """The per-item user message: a JSON object with exactly the four visible keys."""
    return json.dumps(
        {
            "question": task.question,
            "source_urls": list(task.source_urls),
            "allowed_tools": list(task.allowed_tools),
            "answer_fields": [dict(f) for f in task.answer_fields],
        },
        ensure_ascii=False,
        indent=2,
    )


def build_messages(task: AgentTask) -> list[Message]:
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": build_user_message(task)},
    ]


# --------------------------------------------------------------------------
# Chat adapter seam
# --------------------------------------------------------------------------


class ChatAdapter(Protocol):
    """Given the message list, return one text reply. Temperature is always 0.

    ``model`` is the model identifier from ``TOOL_AGENT_EVAL_MODEL``. Keys,
    if any, come only from environment variables and never appear in
    messages, traces or reports.
    """

    model: str

    def complete(self, messages: Sequence[Message]) -> str: ...


class ConfigError(Exception):
    """Missing or unusable model configuration (runner exit code 3)."""


class AdapterError(Exception):
    """The adapter failed to produce a reply (runner exit code 3)."""


def model_from_env(environ: Mapping[str, str]) -> str:
    model = (environ.get(MODEL_ENV) or "").strip()
    if not model:
        raise ConfigError(f"{MODEL_ENV} is not set; live and replay runs both need a model")
    return model


def default_adapter(model: str, environ: Mapping[str, str]) -> ChatAdapter:
    """The production adapter.

    v1 wires exactly one adapter, but REQUIREMENTS §3/§5.2 do not name the
    provider, wire protocol or key variable, so none is wired yet (ROLES §5
    stop). Until the project manager records that decision in the
    requirements, a run with a real model is a configuration error.
    """
    raise ConfigError(
        "no production chat adapter is wired: docs/REQUIREMENTS.md §5.2 defines the adapter "
        "interface but not the provider, protocol or key variable (waiting on a decision, ROLES §5)"
    )


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------

PARSE_ERROR_MESSAGE = (
    "Your previous reply could not be parsed as a single JSON object. Reply with exactly one "
    "JSON object, with no Markdown code fences and no other text."
)
CONTRACT_ERROR_MESSAGE = (
    'Your previous reply was not a valid message: "type" must be "tool" (with "name" and '
    '"arguments") or "final" (with "fields"). Reply with exactly one JSON object.'
)


def _invalid_final_message(names: Sequence[str]) -> str:
    return (
        "Your final answer was not structurally valid: \"fields\" must be an object whose keys "
        f"are exactly {json.dumps(list(names))} and whose values are all JSON strings. "
        "Send a corrected final answer."
    )


class ToolExecutor(Protocol):
    def execute(self, name: Any, arguments: Any, step: int | None = None) -> dict[str, Any]: ...


@dataclass
class AgentResult:
    final_fields: dict[str, str] | None  # only a structurally valid final
    timeout: bool
    invalid_final_submitted: bool
    steps: int
    events: list[dict[str, Any]] = field(default_factory=list)


def final_is_valid(fields: Any, names: Sequence[str]) -> bool:
    return (
        isinstance(fields, dict)
        and set(fields) == set(names)
        and all(isinstance(v, str) for v in fields.values())
    )


def parse_reply(text: str) -> dict[str, Any] | None:
    """The reply as a JSON object, or ``None`` if it is not exactly one object."""
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


_NO_REPLY = object()


def _complete_within(adapter: ChatAdapter, messages: list[Message], seconds: float) -> Any:
    """Call the adapter, giving up after ``seconds`` of real time."""
    box: dict[str, Any] = {}
    snapshot = [dict(m) for m in messages]

    def run() -> None:
        try:
            box["text"] = adapter.complete(snapshot)
        except BaseException as e:  # handed to the caller below
            box["error"] = e

    worker = threading.Thread(target=run, name="agent-model-call", daemon=True)
    worker.start()
    worker.join(max(seconds, 0.0))
    if worker.is_alive():
        return _NO_REPLY
    if "error" in box:
        raise AdapterError(f"adapter call failed: {box['error']!r}") from box["error"]
    return box["text"]


def run_agent(
    task: AgentTask,
    tools: ToolExecutor,
    adapter: ChatAdapter,
    *,
    max_steps: int = LIMITS["max_steps"],
    item_timeout_s: float = LIMITS["item_timeout_s"],
    clock: Callable[[], float] = time.monotonic,
) -> AgentResult:
    """Run the §5.2 loop for one item."""
    names = task.field_names
    messages = build_messages(task)
    deadline = clock() + item_timeout_s
    result = AgentResult(final_fields=None, timeout=False, invalid_final_submitted=False, steps=0)

    while result.steps < max_steps:
        remaining = deadline - clock()
        if remaining <= 0:
            result.timeout = True
            break
        reply = _complete_within(adapter, messages, remaining)
        if reply is _NO_REPLY or clock() > deadline:
            result.timeout = True  # a reply after the deadline is not used
            break
        if not isinstance(reply, str):
            raise AdapterError(f"adapter returned {type(reply).__name__}, not text")
        result.steps += 1
        step = result.steps
        messages.append({"role": "assistant", "content": reply})

        obj = parse_reply(reply)
        if obj is None:
            result.events.append({"step": step, "kind": "parse_error"})
            messages.append({"role": "user", "content": PARSE_ERROR_MESSAGE})
            continue

        kind = obj.get("type")
        if kind == "tool":
            name = obj.get("name")
            out = tools.execute(name, obj.get("arguments"), step)
            result.events.append(
                {"step": step, "kind": "tool", "name": name, "ok": out.get("ok"), "error": out.get("error")}
            )
            messages.append({"role": "tool", "content": json.dumps(out, ensure_ascii=False)})
        elif kind == "final":
            fields = obj.get("fields")
            if final_is_valid(fields, names):
                result.final_fields = dict(fields)
                result.events.append({"step": step, "kind": "final", "valid": True})
                break
            result.invalid_final_submitted = True
            result.events.append({"step": step, "kind": "final", "valid": False})
            messages.append({"role": "user", "content": _invalid_final_message(names)})
        else:
            result.events.append({"step": step, "kind": "contract_error"})
            messages.append({"role": "user", "content": CONTRACT_ERROR_MESSAGE})

    return result
