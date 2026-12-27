"""The agent loop and the chat adapter seam (REQUIREMENTS §5.1, §5.2).

The loop only sees :class:`AgentTask`, the four agent-visible parts of a
suite item (``question``, ``source_urls``, ``allowed_tools`` and
``answer_fields``). It never reads ``id``, ``gold``, ``scoring``,
``require_tools``, ``min_citations``, ``notes`` or ``example``. Tool calls go
through an executor (:class:`tool_agent_eval.tools.ItemTools`) that the runner
builds; ``fetch_url`` there only reads the runner's prefetch record.

One step is one model round trip. The loop stops at a structurally valid
``final``, after ``max_steps`` steps, or when the counted ``item_timeout_s``
clock runs out. That clock is the item's wall clock minus prefetch (done
before the loop) and minus overload wait (REQUIREMENTS §4, §5.2): the time of
each failed, retryable adapter attempt and the backoff after it. Successful
adapter calls count. An adapter's transient retries happen inside one call:
they are not steps, add nothing to the conversation, and are recorded as
``adapter_retry`` events.

An adapter call that is in flight is never cut off at the counted deadline
(§5.2): the loop waits for it to return, then decides. A reply that arrives
after the counted deadline is discarded and the item is a timeout.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from ._json import decode_json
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
    """The adapter failed to produce a reply (runner exit code 3).

    ``attempts`` is the step's per-attempt record when the adapter made
    requests before failing (an overload-wait cap exceeded, or a failure it
    does not retry): one record per attempt, every attempt of the step
    included, ``error`` already redacted and then cut (see
    :meth:`RetryingChatAdapter.complete_step` for the keys). The run stops
    without a report entry for that item, so the runner prints these records
    with its error (REQUIREMENTS §5.2). ``step_wait_s`` and ``run_wait_s`` are
    the step's and the run's cumulative overload wait when the error was
    raised, and ``cap`` names the ``limits`` key of the cap that was exceeded,
    if that is why it stopped.
    """

    def __init__(
        self,
        message: str = "",
        *,
        attempts: Sequence[Mapping[str, Any]] = (),
        step_wait_s: float | None = None,
        run_wait_s: float | None = None,
        cap: str | None = None,
    ):
        super().__init__(message)
        self.attempts: tuple[dict[str, Any], ...] = tuple(dict(a) for a in attempts)
        self.step_wait_s = step_wait_s
        self.run_wait_s = run_wait_s
        self.cap = cap


class OverloadCapExceeded(AdapterError):
    """Retryable failures did not recover within an overload-wait cap
    (``adapter_retry_wait_step_s`` or ``adapter_retry_wait_run_s``, §5.2).

    A runner error (exit code 3), not an item timeout and not a scored
    ``no_answer``.
    """


class AdapterReadTimeout(AdapterError):
    """A timeout after the connection was up, waiting for or reading the
    response. Never retried (§5.2).

    The loop decides what it is: if the counted ``item_timeout_s`` had run
    out when it returned, the item is a timeout and the run continues;
    otherwise it is a runner error (exit code 3).
    """


class RetryingChatAdapter(ChatAdapter, Protocol):
    """Optional extension of :class:`ChatAdapter` for adapters that retry.

    ``complete_step`` is ``complete`` for one step (one model round trip with
    all its retries). It passes one record per attempt to ``on_attempt``,
    except a lone successful first attempt: ``attempt`` (1-based), ``status``
    (HTTP status or ``None``), ``error`` (redacted, then cut; ``None`` on
    success), ``outcome`` (``retry``, ``cap_exceeded``, ``ok``,
    ``read_timeout`` or ``error``), ``backoff_s`` (the wait after it, or
    ``None``), ``timestamp`` (UTC, when the request was sent),
    ``duration_s``, and ``step_wait_s`` / ``run_wait_s``: the step's and the
    run's cumulative overload wait after this attempt and its backoff. The
    loop uses ``step_wait_s`` to keep overload wait off the item's counted
    clock. Raises :class:`AdapterError` (or a subclass) on failure.
    Adapters without it are called through ``complete``.
    """

    def complete_step(
        self,
        messages: Sequence[Message],
        on_attempt: Callable[[dict[str, Any]], None],
    ) -> str: ...


def model_from_env(environ: Mapping[str, str]) -> str:
    model = (environ.get(MODEL_ENV) or "").strip()
    if not model:
        raise ConfigError(f"{MODEL_ENV} is not set; live and replay runs both need a model")
    return model


def default_adapter(model: str, environ: Mapping[str, str]) -> ChatAdapter:
    """The v1 production adapter: OpenAI-compatible Chat Completions (§5.2).

    Raises :class:`ConfigError` when ``OPENAI_API_KEY`` is missing, empty or
    blank, so the runner exits 3 before it creates a run directory or
    prefetches. See :mod:`tool_agent_eval.openai_chat`.
    """
    from .openai_chat import adapter_from_env  # imports this module

    return adapter_from_env(model, environ)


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
        obj = decode_json(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _with_item_wait(record: Mapping[str, Any], item_wait_before_s: float) -> dict[str, Any]:
    """``record`` with the item's cumulative overload wait after that attempt."""
    return {**record, "item_wait_s": round(item_wait_before_s + float(record.get("step_wait_s") or 0.0), 6)}


def _call_adapter(
    adapter: ChatAdapter,
    messages: list[Message],
    on_attempt: Callable[[dict[str, Any]], None],
) -> Any:
    """One step: call the adapter and wait for it to return, however long the
    counted clock has left (§5.2: an in-flight call is not cut off).

    An adapter with ``complete_step`` reports each attempt to ``on_attempt``.
    Its retries stay inside this one call: they are not steps and add nothing
    to ``messages``.
    """
    snapshot = [dict(m) for m in messages]
    stepper = getattr(adapter, "complete_step", None)
    if callable(stepper):
        return stepper(snapshot, on_attempt)
    return adapter.complete(snapshot)


def _reraised(e: AdapterError, item_wait_before_s: float) -> AdapterError:
    """``e`` for the runner: same kind, its attempts with the item's cumulative wait."""
    cls = next((c for c in (OverloadCapExceeded, AdapterReadTimeout) if isinstance(e, c)), AdapterError)
    return cls(
        f"adapter call failed: {e!r}",
        attempts=[_with_item_wait(a, item_wait_before_s) for a in e.attempts],
        step_wait_s=e.step_wait_s,
        run_wait_s=e.run_wait_s,
        cap=e.cap,
    )


def run_agent(
    task: AgentTask,
    tools: ToolExecutor,
    adapter: ChatAdapter,
    *,
    max_steps: int = LIMITS["max_steps"],
    item_timeout_s: float = LIMITS["item_timeout_s"],
    clock: Callable[[], float] = time.monotonic,
) -> AgentResult:
    """Run the §5.2 loop for one item.

    ``item_timeout_s`` is counted on ``clock`` minus the overload wait the
    adapter reports (``step_wait_s`` of its attempt records).
    """
    names = task.field_names
    messages = build_messages(task)
    started = clock()
    overload_s = 0.0  # the item's cumulative overload wait (not counted)
    result = AgentResult(final_fields=None, timeout=False, invalid_final_submitted=False, steps=0)

    def counted() -> float:
        return clock() - started - overload_s

    while result.steps < max_steps:
        if counted() >= item_timeout_s:
            result.timeout = True
            break
        step_no = result.steps + 1
        wait_before = overload_s
        step_wait = 0.0
        records: list[dict[str, Any]] = []

        def on_attempt(record: dict[str, Any]) -> None:
            nonlocal step_wait
            step_wait = max(step_wait, float(record.get("step_wait_s") or 0.0))
            records.append(_with_item_wait(record, wait_before))

        try:
            reply = _call_adapter(adapter, messages, on_attempt)
        except AdapterError as e:
            overload_s = wait_before + max(step_wait, e.step_wait_s or 0.0)
            result.events.extend({"step": step_no, "kind": "adapter_retry", **r} for r in records)
            if isinstance(e, AdapterReadTimeout) and counted() >= item_timeout_s:
                result.timeout = True  # read timeout after the counted deadline: item timeout
                break
            raise _reraised(e, wait_before) from e
        except Exception as e:
            raise AdapterError(f"adapter call failed: {e!r}") from e
        overload_s = wait_before + step_wait
        result.events.extend({"step": step_no, "kind": "adapter_retry", **r} for r in records)
        if counted() > item_timeout_s:
            result.timeout = True  # a reply after the counted deadline is not used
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
