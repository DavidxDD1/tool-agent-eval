"""Suite loading and the EVAL_SPEC §1–§4 rejection rules.

Only two kinds of suite path exist (EVAL_SPEC §1):

- frozen: ``eval/frozen/v<version>.yaml``
- dev: ``eval/dev/*.yaml`` (at most 5 files and 5 items in total)

Any other path is rejected, so the runner can never load ``docs/EVAL_SPEC.md``
or its ``example: true`` items. Files are parsed as YAML 1.2 (a JSON document
is valid YAML 1.2, so JSON content is accepted too). Every rule here runs
before any network access or model call; a failure raises :class:`SuiteError`,
which the runner turns into exit code 2.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from ruamel.yaml import YAML
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.error import YAMLError

from .decimals import exact, parse_decimal
from .tools import TOOL_NAMES

DEV_MAX_FILES = 5
DEV_MAX_ITEMS = 5
FROZEN_MIN_ITEMS = 12
FROZEN_MAX_ITEMS = 20
FROZEN_SUITE_ID = "frozen-v1"

ITEM_ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DEV_SUITE_ID_RE = re.compile(r"^[a-z0-9-]{1,64}$")
FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
CHECK_ID_RE = FIELD_NAME_RE
# semver.org 2.0.0
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$",
    re.ASCII,
)
FROZEN_NAME_RE = re.compile(r"^v(.+)\.yaml$")
INTEGER_RE = re.compile(r"^-?(0|[1-9][0-9]*)$")
NUMBER_RE = re.compile(r"^-?(0|[1-9][0-9]*)(\.[0-9]*[1-9])?$")
TOLERANCE_RE = re.compile(r"^(0|[1-9][0-9]*)(\.[0-9]+)?$")

FIELD_TYPES = ("string", "integer", "number")
METHODS = ("exact_match", "field_set", "numeric_tolerance", "rubric_checklist")
CHECK_OPS = ("eq", "numeric_tolerance")
MANDATORY_TOOLS = ("fetch_url", "extract_fields", "cite")
# Grouping separators ignored in numeric leak checks.
_LEAK_NUM_STRIP = re.compile("[ ," + chr(0xA0) + chr(0x202F) + "]")


class SuiteError(Exception):
    """The suite failed validation (runner exit code 2)."""


@dataclass
class Suite:
    """A validated suite. ``items`` are the parsed item mappings, unchanged."""

    kind: str  # "frozen" or "dev"
    paths: list[Path]
    id: str
    version: str
    frozen: bool
    items: list[dict[str, Any]]
    sha256: str  # of the single file's bytes; for a dev directory, of all files in order
    files: list[dict[str, Any]] = field(default_factory=list)


# --------------------------------------------------------------------------
# Path classification and parsing
# --------------------------------------------------------------------------


def suite_kind(path: Path) -> str:
    """``"frozen"`` or ``"dev"`` from the path alone; anything else is rejected."""
    parts = path.resolve().parts
    if path.suffix == ".yaml" and len(parts) >= 3 and parts[-3] == "eval":
        if parts[-2] == "frozen":
            return "frozen"
        if parts[-2] == "dev":
            return "dev"
    raise SuiteError(
        f"{path}: suite path must be eval/frozen/v<version>.yaml or eval/dev/<name>.yaml"
    )


class _SuiteConstructor(SafeConstructor):
    def construct_scalar(self, node: Any) -> Any:
        value = super().construct_scalar(node)
        # The pure YAML scanner leaves JSON's escaped UTF-16 pairs as two
        # surrogates. Combine valid pairs and reject lone halves before any
        # length checks, network activity or UTF-8 serialization.
        if isinstance(value, str) and re.search(r"[\ud800-\udfff]", value):
            return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
        return value


def _parse(path: Path) -> tuple[Any, bytes]:
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise SuiteError(f"{path}: cannot read suite file: {e}") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SuiteError(f"{path}: suite file is not UTF-8") from None
    yaml = YAML(typ="safe", pure=True)
    yaml.Constructor = _SuiteConstructor
    yaml.version = (1, 2)
    try:
        return yaml.load(text), raw
    except (YAMLError, ValueError, LookupError, OverflowError, RecursionError) as e:
        # Invalid explicit tags and Unicode escapes can raise built-in
        # exceptions in the YAML constructor, before schema validation.
        raise SuiteError(f"{path}: cannot parse YAML/JSON: {e}") from None


# --------------------------------------------------------------------------
# Small checks
# --------------------------------------------------------------------------


def _fail(where: str, msg: str) -> None:
    raise SuiteError(f"{where}: {msg}")


def _require(obj: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in obj:
        _fail(where, f"missing required field {key!r}")
    return obj[key]


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _string(v: Any, where: str, lo: int, hi: int) -> str:
    if not isinstance(v, str) or not lo <= len(v) <= hi:
        _fail(where, f"must be a string of length {lo}-{hi}")
    return v


def _bool(v: Any, where: str) -> bool:
    if not isinstance(v, bool):
        _fail(where, "must be a boolean")
    return v


def _str_list(v: Any, where: str, lo: int, hi: int) -> list[str]:
    if not isinstance(v, list) or not lo <= len(v) <= hi:
        _fail(where, f"must be a list of {lo}-{hi} entries")
    if not all(isinstance(x, str) for x in v):
        _fail(where, "entries must be strings")
    if len(set(v)) != len(v):
        _fail(where, "entries must be unique")
    return v


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:  # shorthand IPv4 forms such as "127.1"
        socket.inet_aton(host)
        return True
    except (OSError, ValueError):
        return False


def check_source_url(url: Any, where: str) -> None:
    """EVAL_SPEC §2 ``source_urls`` rules."""
    if not isinstance(url, str) or not 1 <= len(url) <= 500:
        _fail(where, "URL must be a string of at most 500 characters")
    if "#" in url:
        _fail(where, "URL must not contain a fragment")
    if re.search(r"[\x00-\x20\x7f]", url):
        _fail(where, "URL must not contain raw whitespace or control characters")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        _fail(where, "URL cannot be parsed")
    if parts.scheme != "https":
        _fail(where, "URL scheme must be https")
    if "@" in parts.netloc:
        _fail(where, "URL must not contain user info")
    if not host:
        _fail(where, "URL must be absolute with a host")
    if host.startswith("[") or _is_ip_literal(host.strip("[]")):
        _fail(where, "URL host must not be an IP literal")


def _gold_value_ok(ftype: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if ftype == "string":
        return 1 <= len(value) <= 400 and value.strip() != ""
    if ftype == "integer":
        return bool(INTEGER_RE.fullmatch(value))
    return bool(NUMBER_RE.fullmatch(value))


def _typed_equal(ftype: str, a: str, b: str) -> bool:
    if ftype == "string":
        return a == b
    da, db = parse_decimal(a), parse_decimal(b)
    return da is not None and db is not None and exact(da) == exact(db)


def _leak_form(value: str, numeric: bool) -> str:
    v = unicodedata.normalize("NFKC", value).strip()
    if numeric:
        v = _LEAK_NUM_STRIP.sub("", v)
    return v


# --------------------------------------------------------------------------
# Item validation
# --------------------------------------------------------------------------


def validate_item(item: Any, kind: str, where: str) -> None:
    """EVAL_SPEC §2–§4 rules for one item (suite-level rules are separate)."""
    if not isinstance(item, dict):
        _fail(where, "item must be a mapping")

    item_id = _require(item, "id", where)
    if not isinstance(item_id, str) or not 1 <= len(item_id) <= 64 or not ITEM_ID_RE.fullmatch(item_id):
        _fail(where, "id must match ^[a-z0-9]+(-[a-z0-9]+)*$ with length 1-64")
    where = f"{where} ({item_id})"
    if kind == "frozen" and item_id.startswith("ex-"):
        _fail(where, "frozen suite rejects ids starting with 'ex-'")

    if "example" in item:
        if _bool(item["example"], f"{where}.example"):
            _fail(where, "example: true is rejected in frozen and dev suites")

    question = _string(_require(item, "question", where), f"{where}.question", 1, 2000)

    urls = _str_list(_require(item, "source_urls", where), f"{where}.source_urls", 1, 4)
    for i, url in enumerate(urls):
        check_source_url(url, f"{where}.source_urls[{i}]")

    allowed = _str_list(_require(item, "allowed_tools", where), f"{where}.allowed_tools", 1, 4)
    if not set(allowed) <= set(TOOL_NAMES):
        _fail(where, f"allowed_tools must be a subset of {list(TOOL_NAMES)}")
    if not set(MANDATORY_TOOLS) <= set(allowed):
        _fail(where, "allowed_tools must include fetch_url, extract_fields and cite")

    fields = _require(item, "answer_fields", where)
    if not isinstance(fields, list) or not 1 <= len(fields) <= 8:
        _fail(where, "answer_fields must be a list of 1-8 fields")
    ftypes: dict[str, str] = {}
    computed: set[str] = set()
    descriptions: list[str] = []
    for i, f in enumerate(fields):
        fw = f"{where}.answer_fields[{i}]"
        if not isinstance(f, dict):
            _fail(fw, "must be a mapping")
        name = _require(f, "name", fw)
        if not isinstance(name, str) or not FIELD_NAME_RE.fullmatch(name):
            _fail(fw, "name must match ^[a-z][a-z0-9_]{0,63}$")
        if name in ftypes:
            _fail(fw, f"duplicate field name {name!r}")
        ftype = _require(f, "type", fw)
        if ftype not in FIELD_TYPES:
            _fail(fw, f"type must be one of {list(FIELD_TYPES)}")
        if "computed" in f and _bool(f["computed"], f"{fw}.computed"):
            computed.add(name)
        descriptions.append(_string(_require(f, "description", fw), f"{fw}.description", 1, 200))
        ftypes[name] = ftype

    require = _str_list(_require(item, "require_tools", where), f"{where}.require_tools", 1, 4)
    if not set(require) <= set(allowed):
        _fail(where, "require_tools must be a subset of allowed_tools")
    if not set(MANDATORY_TOOLS) <= set(require):
        _fail(where, "require_tools must include fetch_url, extract_fields and cite")
    if computed and ("calculate" not in require or "calculate" not in allowed):
        _fail(where, "a computed field needs calculate in both require_tools and allowed_tools")
    if "calculate" in require and not computed:
        _fail(where, "require_tools has calculate but no answer field is computed: true")

    if "min_citations" in item:
        mc = item["min_citations"]
        if not _is_int(mc) or not 1 <= mc <= 8:
            _fail(where, "min_citations must be an integer 1-8")
    if "notes" in item:
        _string(item["notes"], f"{where}.notes", 0, 2000)

    # gold
    gold = _require(item, "gold", where)
    if not isinstance(gold, dict):
        _fail(where, "gold must be a mapping")
    answer = _require(gold, "answer", f"{where}.gold")
    if not isinstance(answer, dict) or set(answer) != set(ftypes):
        _fail(where, "gold.answer keys must equal the answer_fields names")
    for name, value in answer.items():
        if not _gold_value_ok(ftypes[name], value):
            _fail(where, f"gold.answer.{name} does not fit field type {ftypes[name]!r}")

    extracted = gold.get("extracted")
    if "calculate" in require:
        if not isinstance(extracted, dict) or not extracted:
            _fail(where, "require_tools has calculate: gold.extracted must be a non-empty mapping")
    elif "extracted" in gold:
        _fail(where, "gold.extracted is only allowed when require_tools has calculate")
    for key, value in (extracted or {}).items():
        if not isinstance(key, str) or not FIELD_NAME_RE.fullmatch(key):
            _fail(where, f"gold.extracted key {key!r} must be a lower-case field name")
        if not isinstance(value, str) or not value.strip():
            _fail(where, f"gold.extracted.{key} must be a non-empty string")
        if key in computed:
            _fail(where, f"computed field {key!r} must not appear in gold.extracted")
        if key in answer and not _typed_equal(ftypes[key], value, answer[key]):
            _fail(where, f"gold.extracted.{key} and gold.answer.{key} differ")

    _validate_scoring(item, kind, where, ftypes)

    # Answer leak check (EVAL_SPEC §2).
    # Compare like forms on both sides. Keep each visible field separate
    # and preserve the original strings for the agent.
    visible = {
        numeric: [_leak_form(text, numeric) for text in (question, *descriptions)]
        for numeric in (False, True)
    }
    leak_values: list[tuple[str, bool]] = [
        (v, ftypes[k] in ("integer", "number")) for k, v in answer.items()
    ]
    for v in (extracted or {}).values():
        # gold.extracted is untyped: a value is numeric if it is a decimal once
        # the leak-check separators are removed.
        leak_values.append((v, parse_decimal(_leak_form(v, numeric=True)) is not None))
    for value, numeric in leak_values:
        probe = _leak_form(value, numeric)
        if probe and any(probe in text for text in visible[numeric]):
            _fail(where, "answer leak: a gold value appears in the question or a field description")


def _validate_scoring(item: Mapping[str, Any], kind: str, where: str, ftypes: Mapping[str, str]) -> None:
    sw = f"{where}.scoring"
    scoring = _require(item, "scoring", where)
    if not isinstance(scoring, dict):
        _fail(sw, "must be a mapping")
    method = _require(scoring, "method", sw)
    if method not in METHODS:
        _fail(sw, f"method must be one of {list(METHODS)}")
    threshold = _require(scoring, "pass_threshold", sw)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
        _fail(sw, "pass_threshold must be a number in [0, 1]")
    if kind == "frozen" and threshold != 1:
        _fail(sw, "frozen suite requires pass_threshold 1")
    if "case_sensitive" in scoring:
        _bool(scoring["case_sensitive"], f"{sw}.case_sensitive")

    has_tol = "absolute" in scoring or "relative" in scoring
    if method != "numeric_tolerance" and has_tol:
        _fail(sw, "absolute/relative are only allowed with method numeric_tolerance")
    if method != "rubric_checklist" and "checks" in scoring:
        _fail(sw, "checks are only allowed with method rubric_checklist")

    if method == "numeric_tolerance":
        _tolerances(scoring, sw)
        if any(t not in ("integer", "number") for t in ftypes.values()):
            _fail(sw, "numeric_tolerance needs every answer field to be integer or number")

    if method == "rubric_checklist":
        checks = _require(scoring, "checks", sw)
        if not isinstance(checks, list) or not 1 <= len(checks) <= 8:
            _fail(sw, "checks must be a list of 1-8 entries")
        ids: set[str] = set()
        covered: list[str] = []
        for i, c in enumerate(checks):
            cw = f"{sw}.checks[{i}]"
            if not isinstance(c, dict):
                _fail(cw, "must be a mapping")
            cid = _require(c, "id", cw)
            if not isinstance(cid, str) or not CHECK_ID_RE.fullmatch(cid) or cid in ids:
                _fail(cw, "id must be unique and match ^[a-z][a-z0-9_]{0,63}$")
            ids.add(cid)
            fname = _require(c, "field", cw)
            if not isinstance(fname, str) or fname not in ftypes:
                _fail(cw, "field must be an answer field name")
            op = _require(c, "op", cw)
            if op not in CHECK_OPS:
                _fail(cw, f"op must be one of {list(CHECK_OPS)}")
            if op == "numeric_tolerance":
                if ftypes[fname] not in ("integer", "number"):
                    _fail(cw, "numeric_tolerance needs an integer or number field")
                _tolerances(c, cw)
            elif "absolute" in c or "relative" in c:
                _fail(cw, "absolute/relative are only allowed with op numeric_tolerance")
            covered.append(fname)
        if len(set(covered)) != len(covered):
            _fail(sw, "a field appears in more than one check")
        if set(covered) != set(ftypes):
            _fail(sw, "checks must cover every answer field")


def _tolerances(obj: Mapping[str, Any], where: str) -> None:
    for key in ("absolute", "relative"):
        if key in obj:
            v = obj[key]
            if not isinstance(v, str) or not TOLERANCE_RE.fullmatch(v):
                _fail(where, f"{key} must be a non-negative decimal string")


# --------------------------------------------------------------------------
# Suite files
# --------------------------------------------------------------------------


def _validate_file(path: Path, kind: str) -> tuple[dict[str, Any], bytes]:
    where = str(path)
    data, raw = _parse(path)
    if not isinstance(data, dict):
        _fail(where, "suite must be a mapping")
    suite_id = _require(data, "id", where)
    version = _require(data, "version", where)
    frozen = _require(data, "frozen", where)
    items = _require(data, "items", where)

    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        _fail(where, "version must be a semantic version string")
    _bool(frozen, f"{where}.frozen")
    if not isinstance(items, list):
        _fail(where, "items must be a list")

    if kind == "frozen":
        if suite_id != FROZEN_SUITE_ID:
            _fail(where, f"frozen suite id must be {FROZEN_SUITE_ID!r}")
        m = FROZEN_NAME_RE.fullmatch(path.name)
        if not m or m.group(1) != version:
            _fail(where, "frozen suite version must match the file name v<version>.yaml")
        if frozen is not True:
            _fail(where, "frozen suite must have frozen: true")
        if not FROZEN_MIN_ITEMS <= len(items) <= FROZEN_MAX_ITEMS:
            _fail(where, f"frozen suite must have {FROZEN_MIN_ITEMS}-{FROZEN_MAX_ITEMS} items")
    else:
        if not isinstance(suite_id, str) or not DEV_SUITE_ID_RE.fullmatch(suite_id):
            _fail(where, "dev suite id must be lower-case letters, digits and hyphens, length 1-64")
        if frozen is not False:
            _fail(where, "dev suite must have frozen: false")

    for i, item in enumerate(items):
        validate_item(item, kind, f"{where}: items[{i}]")
    return data, raw


def _check_unique_ids(items: list[dict[str, Any]], where: str) -> None:
    seen: set[str] = set()
    for item in items:
        if item["id"] in seen:
            _fail(where, f"duplicate item id {item['id']!r}")
        seen.add(item["id"])


def load_dev_set(directory: str | Path) -> list[Suite]:
    """Validate the whole dev set ``eval/dev/*.yaml`` and return one suite per file."""
    d = Path(directory)
    files = sorted(d.glob("*.yaml"))
    if not files:
        _fail(str(d), "dev set has no *.yaml files")
    if len(files) > DEV_MAX_FILES:
        _fail(str(d), f"dev set has more than {DEV_MAX_FILES} files")
    suites = []
    for p in files:
        suite_kind(p)  # must still be eval/dev/*.yaml
        data, raw = _validate_file(p, "dev")
        suites.append(
            Suite("dev", [p], data["id"], data["version"], False, list(data["items"]), _sha(raw))
        )
    all_items = [it for s in suites for it in s.items]
    if not 1 <= len(all_items) <= DEV_MAX_ITEMS:
        _fail(str(d), f"dev set must have 1-{DEV_MAX_ITEMS} items in total")
    _check_unique_ids(all_items, str(d))
    return suites


def load_suite(path: str | Path) -> Suite:
    """Load and validate a suite file.

    For a dev file the whole ``eval/dev/`` set is validated (file and item
    limits, unique ids), then the requested file is returned. Raises
    :class:`SuiteError` on any rule violation.
    """
    p = Path(path)
    kind = suite_kind(p)
    if kind == "dev":
        for s in load_dev_set(p.parent):
            if s.paths[0].resolve() == p.resolve():
                return s
        _fail(str(p), "suite file not found")
    data, raw = _validate_file(p, "frozen")
    items = list(data["items"])
    _check_unique_ids(items, str(p))
    return Suite("frozen", [p], data["id"], data["version"], True, items, _sha(raw))


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()
