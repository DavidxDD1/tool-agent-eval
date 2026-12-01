"""System prompt and user message (REQUIREMENTS §5.1, §10 item 3).

Scans the prompt template and every built message for gold values of the dev
set and the frozen set (when present), and checks there is no branching on
item ids.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import unicodedata
from pathlib import Path

import pytest

from tool_agent_eval import agent
from tool_agent_eval.agent import (
    SYSTEM_PROMPT_PATH,
    agent_task,
    build_messages,
    build_user_message,
    system_prompt,
)
from tool_agent_eval.suite import load_dev_set, load_suite

from agent_fakes import item

REPO = Path(__file__).resolve().parents[1]
DEV_DIR = REPO / "eval" / "dev"
FROZEN_DIR = REPO / "eval" / "frozen"


def _suite_items() -> list[dict]:
    items = [it for s in load_dev_set(DEV_DIR) for it in s.items]
    for p in sorted(FROZEN_DIR.glob("v*.yaml")) if FROZEN_DIR.exists() else []:
        items.extend(load_suite(p).items)
    return items


ITEMS = _suite_items()


def _gold_values(it: dict) -> list[tuple[str, bool]]:
    types = {f["name"]: f["type"] for f in it["answer_fields"]}
    vals = [(v, types[k] != "string") for k, v in it["gold"]["answer"].items()]
    vals += [(v, bool(re.fullmatch(r"-?[0-9.]+", v))) for v in it["gold"].get("extracted", {}).values()]
    return vals


def _contains(text: str, value: str, numeric: bool) -> bool:
    text = unicodedata.normalize("NFKC", text)
    value = unicodedata.normalize("NFKC", value).strip()
    if numeric:
        # A number counts only as a whole number, not as digits inside a longer one.
        return re.search(rf"(?<![0-9.]){re.escape(value)}(?![0-9]|\.[0-9])", text) is not None
    return value in text


def test_dev_set_has_at_least_two_items():
    assert 2 <= len([it for s in load_dev_set(DEV_DIR) for it in s.items]) <= 5


@pytest.mark.parametrize("it", ITEMS, ids=[it["id"] for it in ITEMS])
def test_no_gold_value_in_system_prompt_or_user_message(it):
    prompt = system_prompt()
    message = build_user_message(agent_task(it))
    for value, numeric in _gold_values(it):
        assert not _contains(prompt, value, numeric), f"gold {value!r} in system prompt"
        assert not _contains(message, value, numeric), f"gold {value!r} in user message"


def test_no_gold_value_of_any_item_in_system_prompt():
    prompt = system_prompt()
    for it in ITEMS:
        for value, numeric in _gold_values(it):
            assert not _contains(prompt, value, numeric)


def test_system_prompt_has_no_item_ids_or_branching():
    prompt = system_prompt()
    for it in ITEMS:
        assert it["id"] not in prompt
    assert "ex-" not in prompt
    for marker in ("{%", "{{", "${", "if id", "item id", "task id"):
        assert marker not in prompt


def test_system_prompt_covers_tools_and_contract():
    prompt = system_prompt()
    for needle in ('"type": "tool"', '"type": "final"', "fetch_url", "extract_fields", "calculate", "cite",
                   "code fences", "fetched"):
        assert needle in prompt


@pytest.mark.parametrize("it", ITEMS, ids=[it["id"] for it in ITEMS])
def test_user_message_has_only_visible_keys(it):
    msg = json.loads(build_user_message(agent_task(it)))
    assert set(msg) == {"question", "source_urls", "allowed_tools", "answer_fields"}
    assert msg["question"] == it["question"]
    assert msg["source_urls"] == it["source_urls"]
    assert msg["allowed_tools"] == it["allowed_tools"]
    for got, f in zip(msg["answer_fields"], it["answer_fields"]):
        assert got == {
            "name": f["name"],
            "type": f["type"],
            "description": f["description"],
            "computed": f.get("computed", False),
        }
    assert it["id"] not in json.dumps(msg, ensure_ascii=False)


def test_omitted_computed_is_written_as_false():
    msg = json.loads(build_user_message(agent_task(item())))
    assert msg["answer_fields"][0]["computed"] is False
    assert msg["answer_fields"][1]["computed"] is True


def test_messages_do_not_depend_on_id_or_hidden_fields():
    base = build_messages(agent_task(item()))
    other = build_messages(
        agent_task(
            item(
                id="frozen-other-id",
                gold={"answer": {"radius_km": "1", "diameter_km": "2"}},
                scoring={"method": "field_set", "pass_threshold": 0.5},
                require_tools=["fetch_url"],
                min_citations=8,
                notes="different",
                example=True,
            )
        )
    )
    assert base == other


def test_system_prompt_is_one_file_in_the_package():
    assert SYSTEM_PROMPT_PATH.name == "system_prompt.txt"
    assert SYSTEM_PROMPT_PATH.parent == Path(agent.__file__).parent


FORBIDDEN_KEYS = {"id", "gold", "scoring", "require_tools", "min_citations", "notes", "example"}


def test_message_building_code_never_names_hidden_keys_or_docs():
    """Static scan: the prompt/message code has no string constant naming a
    hidden item key (so it cannot read or branch on it) and never opens docs/."""
    for fn in (agent.agent_task, agent.build_user_message, agent.build_messages, agent.system_prompt):
        src = inspect.getsource(fn)
        tree = ast.parse(src.lstrip())
        consts = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert not consts & FORBIDDEN_KEYS, (fn.__name__, consts & FORBIDDEN_KEYS)
        assert "docs" not in src
        assert not [n for n in ast.walk(tree) if isinstance(n, (ast.If, ast.IfExp, ast.Match))
                    and "id" in ast.unparse(n.test if not isinstance(n, ast.Match) else n.subject)]
    module_src = Path(agent.__file__).read_text(encoding="utf-8")
    assert "docs/" not in module_src.replace("docs/REQUIREMENTS.md", "")
