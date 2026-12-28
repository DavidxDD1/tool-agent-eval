"""The four model-visible tools (REQUIREMENTS §4).

Only ``fetch_url``, ``extract_fields``, ``calculate`` and ``cite`` exist.
``fetch_url`` never touches the network: it returns the runner's prefetch
record for this item and URL (§4.1, §7.2), either from memory (live) or from a
snapshot directory plus manifest (replay). Both paths build ``text`` with the
same :func:`tool_agent_eval.text.model_text`.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Mapping

from .decimals import canonical, exact, parse_decimal
from .text import MODEL_TEXT_CHARS, model_text, normalize_ws

TOOL_NAMES = ("fetch_url", "extract_fields", "calculate", "cite")

LIMITS = {
    "max_steps": 8,
    "item_timeout_s": 120,
    "fetch_timeout_s": 20,
    "max_body_bytes": 2_000_000,
    "model_text_chars": MODEL_TEXT_CHARS,
    # Cumulative overload-wait caps of the production adapter (§4, §5.2).
    "adapter_retry_wait_step_s": 1800,
    "adapter_retry_wait_run_s": 14400,
}

# §4 error table. Only these fetch_url errors are environment failures.
ENV_ERRORS = frozenset(
    {
        "http_status",
        "timeout",
        "redirect_rejected",
        "address_rejected",
        "network_error",
        "snapshot_missing",
        "snapshot_mismatch",
    }
)
SNAPSHOT_ERRORS = frozenset({"snapshot_missing", "snapshot_mismatch"})

FIELD_TYPES = ("string", "integer", "number")
MAX_CITATIONS = 8
MAX_EXTRACT_FIELDS = 8
MAX_EVIDENCE_CHARS = 400
MAX_EXPRESSION_CHARS = 200
MAX_OPERATORS = 32


def sha256_ref(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


# --------------------------------------------------------------------------
# Prefetch records and snapshot sources
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PrefetchRecord:
    """One manifest record (§7.2). ``content_type`` is the raw final
    ``Content-Type`` header value with parameters, or ``None``."""

    item_id: str
    requested_url: str
    ok: bool
    error: str | None
    final_url: str | None
    content_type: str | None
    content_hash: str | None
    byte_length: int | None
    truncated: bool | None

    def to_manifest(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_manifest(cls, data: Mapping[str, Any]) -> "PrefetchRecord":
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})


class _Missing(Exception):
    pass


class LiveSnapshots:
    """Prefetch results held in memory by the run that fetched them."""

    def __init__(self, entries: list[tuple[PrefetchRecord, bytes | None]]):
        self._records = {(r.item_id, r.requested_url): r for r, _ in entries}
        self._bodies = {r.content_hash: b for r, b in entries if r.ok and b is not None}

    def record(self, item_id: str, url: str) -> PrefetchRecord | None:
        return self._records.get((item_id, url))

    def body(self, record: PrefetchRecord) -> bytes:
        try:
            return self._bodies[record.content_hash]
        except KeyError:
            raise _Missing from None


class ReplaySnapshots:
    """Manifest records plus ``snapshots/<content_hash>`` files of an earlier run."""

    def __init__(self, manifest: list[Mapping[str, Any]], snapshots_dir: str | Path):
        recs = [PrefetchRecord.from_manifest(m) for m in manifest]
        self._records = {(r.item_id, r.requested_url): r for r in recs}
        self._dir = Path(snapshots_dir)

    def record(self, item_id: str, url: str) -> PrefetchRecord | None:
        return self._records.get((item_id, url))

    def body(self, record: PrefetchRecord) -> bytes:
        try:
            return read_snapshot(self._dir, record.content_hash)
        except OSError:
            raise _Missing from None


def _snapshot_names(ref: str) -> tuple[str, str]:
    # A colon denotes an alternate data stream on NTFS. Keep the logical
    # hash unchanged, but store new Windows bodies as ordinary files.
    portable = ref.replace(":", "-")
    return (portable, ref) if os.name == "nt" else (ref, portable)


def _snapshot_directory(directory: Path) -> Path:
    """Keep the entire digest on Windows even in a deeply nested checkout."""
    if os.name != "nt":
        return directory
    # The extended path prefix requires an absolute, normalized path. Use it
    # consistently rather than estimating a UTF-16 limit from Python len().
    absolute = os.path.abspath(directory)
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        absolute = "UNC\\" + absolute[2:]
    return Path("\\\\?\\" + absolute)


def read_snapshot(directory: Path, ref: str | None) -> bytes:
    """Read native files first, then legacy NTFS streams or copied Windows files."""
    if not isinstance(ref, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
        raise FileNotFoundError("invalid snapshot reference")
    directory = _snapshot_directory(directory)
    native, alternate = _snapshot_names(ref)
    try:
        return (directory / native).read_bytes()
    except FileNotFoundError:
        return (directory / alternate).read_bytes()


def write_snapshot(snapshots_dir: str | Path, body: bytes) -> str:
    """Store bytes as ``snapshots/<content_hash>`` and return the hash."""
    ref = sha256_ref(body)
    d = _snapshot_directory(Path(snapshots_dir))
    d.mkdir(parents=True, exist_ok=True)
    path = d / _snapshot_names(ref)[0]
    # Earlier items in this run can already reference the same file.
    # Never truncate their evidence while storing a duplicate response.
    try:
        with path.open("xb") as stream:
            stream.write(body)
    except FileExistsError:
        if path.read_bytes() != body:
            raise OSError(f"existing snapshot does not match {ref}") from None
    return ref


# --------------------------------------------------------------------------
# Per-item tool executor
# --------------------------------------------------------------------------


def _err(code: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, **extra}


def _is_str(v: Any) -> bool:
    return isinstance(v, str)


def _exact_keys(args: Any, required: set[str]) -> bool:
    return isinstance(args, dict) and set(args) == required


_NUM_STRIP = re.compile("[" + re.escape(" ,_" + chr(0xA0) + chr(0x202F)) + "]")
_NUM_FRAGMENT = re.compile(r"[0-9.]+")


def _numeric_evidence_ok(text_norm: str, evidence_norm: str, value: str) -> bool:
    target = parse_decimal(value)
    if target is None:
        return False
    compact = _NUM_STRIP.sub("", evidence_norm)
    for frag in _NUM_FRAGMENT.finditer(compact):
        d = parse_decimal(frag.group())
        if d is None or exact(d) != exact(target):
            continue
        # A maximal number in the quote can still be clipped in the source.
        # Check both edges at the same occurrence of the whole quote. A final
        # period only continues a decimal when another digit follows it.
        left = r"(?<![0-9.])" if frag.start() == 0 else ""
        right = r"(?![0-9]|\.[0-9])" if frag.end() == len(compact) else ""
        if re.search(left + re.escape(evidence_norm) + right, text_norm):
            return True
    return False


def _evidence_in_text(evidence: str, text: str) -> bool:
    ev = normalize_ws(evidence)
    return bool(ev) and ev in normalize_ws(text)


@dataclass
class _Fetched:
    source_id: str
    requested_url: str
    final_url: str
    text: str


class ItemTools:
    """Executes tool calls for one item and keeps the trace.

    ``item`` is a suite item mapping (only ``id``, ``source_urls``,
    ``allowed_tools`` and ``answer_fields`` are read; never ``gold``).
    ``snapshots`` is a :class:`LiveSnapshots` or :class:`ReplaySnapshots`.
    """

    def __init__(self, item: Mapping[str, Any], snapshots: LiveSnapshots | ReplaySnapshots):
        self.item_id: str = item["id"]
        self.source_urls: list[str] = list(item["source_urls"])
        self.allowed_tools = frozenset(item["allowed_tools"])
        self.answer_types = {f["name"]: f["type"] for f in item["answer_fields"]}
        self._snapshots = snapshots
        self._fetched: dict[str, _Fetched] = {}
        self.citations: list[dict[str, str]] = []
        self.disallowed_calls = 0
        self.trace: list[dict[str, Any]] = []

    # -- dispatch ---------------------------------------------------------

    def execute(self, name: Any, arguments: Any, step: int | None = None) -> dict[str, Any]:
        """Run one tool call and append it to :attr:`trace`."""
        if not isinstance(name, str) or name not in self.allowed_tools or name not in TOOL_NAMES:
            self.disallowed_calls += 1
            result = _err("disallowed")
        else:
            result = getattr(self, "_" + name)(arguments)
        self.trace.append(
            {
                "step": step,
                "name": name,
                "arguments": arguments,
                "ok": result["ok"],
                "error": result.get("error"),
                "output": result,
            }
        )
        return result

    # -- fetch_url (§4.1) -------------------------------------------------

    def _fetch_url(self, args: Any) -> dict[str, Any]:
        if not _exact_keys(args, {"url"}) or not _is_str(args["url"]):
            return _err("invalid_arguments")
        url = args["url"]
        if url not in self.source_urls:
            return _err("url_not_allowed")
        source_id = f"s{self.source_urls.index(url) + 1}"

        record = self._snapshots.record(self.item_id, url)
        if record is None:
            return _err("snapshot_missing")
        if not record.ok:
            return _err(record.error or "network_error")
        try:
            body = self._snapshots.body(record)
        except _Missing:
            return _err("snapshot_missing")
        if sha256_ref(body) != record.content_hash:
            return _err("snapshot_mismatch")

        text, text_truncated = model_text(body, record.content_type, LIMITS["model_text_chars"])
        final_url = record.final_url or url
        self._fetched[source_id] = _Fetched(source_id, url, final_url, text)
        return {
            "ok": True,
            "source_id": source_id,
            "requested_url": url,
            "final_url": final_url,
            "status": 200,
            "content_type": record.content_type,
            "truncated": bool(record.truncated),
            "text_truncated": text_truncated,
            "byte_length": len(body),
            "content_hash": record.content_hash,
            "text": text,
        }

    # -- extract_fields (§4.2) --------------------------------------------

    def _extract_fields(self, args: Any) -> dict[str, Any]:
        if not _exact_keys(args, {"source_id", "fields"}) or not _is_str(args["source_id"]):
            return _err("invalid_arguments")
        fields = args["fields"]
        if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_EXTRACT_FIELDS:
            return _err("invalid_arguments")
        for f in fields:
            if not _exact_keys(f, {"name", "type", "value", "evidence"}):
                return _err("invalid_arguments")
            if not all(_is_str(f[k]) for k in ("name", "type", "value", "evidence")):
                return _err("invalid_arguments")
            if not f["name"] or f["type"] not in FIELD_TYPES:
                return _err("invalid_arguments")
            if not 1 <= len(f["evidence"]) <= MAX_EVIDENCE_CHARS:
                return _err("invalid_arguments")
            expected = self.answer_types.get(f["name"])
            if expected is not None and expected != f["type"]:
                return _err("invalid_arguments", field=f["name"])

        source = self._fetched.get(args["source_id"])
        if source is None:
            return _err("unknown_source")

        text_norm = normalize_ws(source.text)
        failed: list[str] = []
        for f in fields:
            ev = normalize_ws(f["evidence"])
            if not ev or ev not in text_norm:
                failed.append(f["name"])
            elif f["type"] == "string":
                if normalize_ws(f["value"]) not in ev:
                    failed.append(f["name"])
            elif not _numeric_evidence_ok(text_norm, ev, f["value"]):
                failed.append(f["name"])
        if failed:
            return _err("evidence_rejected", failed_fields=failed)
        return {
            "ok": True,
            "source_id": source.source_id,
            "fields": [{"name": f["name"], "type": f["type"], "value": f["value"]} for f in fields],
        }

    # -- calculate (§4.3) -------------------------------------------------

    def _calculate(self, args: Any) -> dict[str, Any]:
        if not _exact_keys(args, {"expression"}) or not _is_str(args["expression"]):
            return _err("invalid_arguments")
        return calculate(args["expression"])

    # -- cite (§4.4) ------------------------------------------------------

    def _cite(self, args: Any) -> dict[str, Any]:
        if not _exact_keys(args, {"url", "evidence", "field"}):
            return _err("invalid_arguments")
        if not all(_is_str(args[k]) for k in ("url", "evidence", "field")):
            return _err("invalid_arguments")
        if not 1 <= len(args["evidence"]) <= MAX_EVIDENCE_CHARS:
            return _err("invalid_arguments")
        if args["field"] not in self.answer_types:
            return _err("invalid_arguments")
        url = args["url"]
        sources = [s for s in self._fetched.values() if url in (s.requested_url, s.final_url)]
        if not sources:
            return _err("url_not_allowed")
        if len(self.citations) >= MAX_CITATIONS:
            return _err("citation_limit")
        if not any(_evidence_in_text(args["evidence"], s.text) for s in sources):
            return _err("evidence_rejected")
        citation = {"url": url, "evidence": args["evidence"], "field": args["field"]}
        self.citations.append(citation)
        return {"ok": True, **citation}


# --------------------------------------------------------------------------
# calculate (§4.3)
# --------------------------------------------------------------------------

_CALC_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)
_OPERATORS = "+-*/"
_TOKEN = re.compile(r"\s*(?:([0-9]+(?:\.[0-9]*)?|\.[0-9]+)|([-+*/()]))")


class _Syntax(Exception):
    pass


def _tokenize(expr: str) -> list[str]:
    if any(c not in "0123456789.+-*/() " for c in expr):
        raise _Syntax
    tokens, pos = [], 0
    while pos < len(expr):
        if expr[pos] == " ":
            pos += 1
            continue
        m = _TOKEN.match(expr, pos)
        if not m:
            raise _Syntax
        tokens.append(m.group(1) or m.group(2))
        pos = m.end()
    return tokens


class _Parser:
    """expr := term (('+'|'-') term)* ; term := factor (('*'|'/') factor)* ;
    factor := ('+'|'-') factor | number | '(' expr ')'"""

    def __init__(self, tokens: list[str]):
        self.t, self.i = tokens, 0

    def peek(self) -> str | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self) -> str:
        tok = self.peek()
        if tok is None:
            raise _Syntax
        self.i += 1
        return tok

    def parse(self) -> Decimal:
        v = self.expr()
        if self.peek() is not None:
            raise _Syntax
        return v

    def expr(self) -> Decimal:
        v = self.term()
        while self.peek() in ("+", "-"):
            op = self.take()
            rhs = self.term()
            v = _CALC_CONTEXT.add(v, rhs) if op == "+" else _CALC_CONTEXT.subtract(v, rhs)
        return v

    def term(self) -> Decimal:
        v = self.factor()
        while self.peek() in ("*", "/"):
            op = self.take()
            rhs = self.factor()
            v = _CALC_CONTEXT.multiply(v, rhs) if op == "*" else _CALC_CONTEXT.divide(v, rhs)
        return v

    def factor(self) -> Decimal:
        tok = self.take()
        if tok == "-":
            return _CALC_CONTEXT.minus(self.factor())
        if tok == "+":
            return _CALC_CONTEXT.plus(self.factor())
        if tok == "(":
            v = self.expr()
            if self.take() != ")":
                raise _Syntax
            return v
        if tok in _OPERATORS or tok == ")":
            raise _Syntax
        return Decimal(tok)


def calculate(expression: Any) -> dict[str, Any]:
    """Evaluate a §4.3 expression; returns the tool result object."""
    if not isinstance(expression, str):
        return _err("invalid_arguments")
    if len(expression) > MAX_EXPRESSION_CHARS:
        return _err("invalid_arguments")
    if sum(expression.count(op) for op in _OPERATORS) > MAX_OPERATORS:
        return _err("invalid_arguments")
    try:
        value = _Parser(_tokenize(expression)).parse()
    except _Syntax:
        return _err("syntax")
    except (DivisionByZero, InvalidOperation):
        return _err("division_by_zero")
    return {"ok": True, "result": canonical(value)}
