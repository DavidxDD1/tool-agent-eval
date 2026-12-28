"""Deterministic text generation for fetched bytes (REQUIREMENTS §4.1).

Live and replay share :func:`render_text` / :func:`model_text`. The only
inputs are the saved response bytes and the raw ``Content-Type`` header value
(``None`` when the header was absent), so the same bytes and the same manifest
record always give the same ``text``.
"""

from __future__ import annotations

import codecs
import re
import unicodedata
from email.message import Message

import html5lib

MODEL_TEXT_CHARS = 32000

# §4.1 step 4 whitespace set; §4.2 reuses it for evidence normalisation.
WHITESPACE = "".join(map(chr, (0x09, 0x0A, 0x0C, 0x0D, 0x20, 0xA0)))
_WS_RUN = re.compile("[" + WHITESPACE + "]+")

_REMOVED_SUBTREES = frozenset(
    {"script", "style", "noscript", "template", "svg", "math", "iframe", "head"}
)
_SPACED_ELEMENTS = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "caption", "dd",
        "div", "dl", "dt", "figcaption", "figure", "footer", "h1", "h2", "h3",
        "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
        "pre", "section", "table", "tbody", "thead", "tfoot", "tr", "td",
        "th", "ul",
    }
)

_BOMS = (
    (b"\xef\xbb\xbf", "utf-8"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)
_ASCII_WS_BYTES = b"\t\n\x0c\r "


def normalize_ws(s: str) -> str:
    """NFKC, collapse runs of the §4.1 whitespace set to U+0020, strip."""
    s = unicodedata.normalize("NFKC", s)
    s = _WS_RUN.sub(" ", s)
    return s.strip(WHITESPACE)


def media_type(content_type: str | None) -> str | None:
    """Lower-cased type before the first ``;``; ``None`` when the header is absent."""
    if content_type is None:
        return None
    return content_type.split(";", 1)[0].strip().lower()


def _codec(label: str | None) -> str | None:
    """Return a usable text codec name for a charset label, or None if unknown."""
    if not label:
        return None
    label = label.strip().strip("\"'").strip().lower()
    if not label:
        return None
    if label in ("utf-16", "utf16"):
        label = "utf-16-le"
    try:
        info = codecs.lookup(label)
    except (LookupError, ValueError):
        return None
    if not getattr(info, "_is_text_encoding", True):  # e.g. base64, zlib
        return None
    # These Python transformations are registered as text codecs but are
    # not HTTP character sets. Some cannot even decode with errors="replace".
    if info.name in {"idna", "punycode", "undefined", "unicode-escape", "raw-unicode-escape"}:
        return None
    return info.name


def _charset_param(content_type: str | None) -> str | None:
    if content_type is None or ";" not in content_type:
        return None
    header = Message()
    header["Content-Type"] = content_type
    label = header.get_param("charset")
    return label if isinstance(label, str) else None


def _prescan_meta_charset(body: bytes) -> str | None:
    """ASCII prescan of the first 1024 bytes for a meta-declared charset."""
    head = body[:1024]
    if b"<meta" not in head.lower():
        return None
    # The prefix can include comments, attribute values or scripts containing
    # strings that look like a tag. Inspect elements, not those strings.
    root = html5lib.parse(head.decode("ascii", "replace"), treebuilder="etree", namespaceHTMLElements=False)
    for tag in root.iter("meta"):
        label = tag.get("charset")
        if label is None and tag.get("http-equiv", "").strip().lower() == "content-type":
            label = _charset_param(tag.get("content"))
        codec = _codec(label)
        if codec:
            return codec
    return None


def decode_body(body: bytes, content_type: str | None) -> tuple[str, bool]:
    """Decode bytes per §4.1 and decide HTML vs plain text.

    Returns ``(decoded_string, is_html)``.
    """
    encoding: str | None = None
    payload = body
    for bom, enc in _BOMS:
        if body.startswith(bom):
            encoding, payload = enc, body[len(bom):]
            break
    if encoding is None:
        encoding = _codec(_charset_param(content_type))

    mtype = media_type(content_type)
    if mtype is not None:
        is_html = "html" in mtype
    elif encoding is not None:
        decoded_probe = payload.decode(encoding, errors="replace")
        is_html = decoded_probe.lstrip(WHITESPACE[:5]).startswith("<")
    else:
        is_html = payload.lstrip(_ASCII_WS_BYTES).startswith(b"<")

    if encoding is None and is_html:
        encoding = _prescan_meta_charset(payload)
    if encoding is None:
        encoding = "utf-8"
    decoded = payload.decode(encoding, errors="replace")
    # UTF-7 can yield isolated surrogates even with replacement enabled.
    return re.sub(r"[\ud800-\udfff]", "\ufffd", decoded), is_html


def _local(tag: object) -> str | None:
    if not isinstance(tag, str):
        return None  # comments / processing instructions
    return tag.rsplit("}", 1)[-1].lower() if tag.startswith("{") else tag.lower()


def html_to_text(markup: str) -> str:
    """HTML5 parse, drop subtrees, space block boundaries, normalise (§4.1 steps 1–4)."""
    root = html5lib.parse(markup, treebuilder="etree", namespaceHTMLElements=False)
    out: list[str] = []

    def emit(s: str | None) -> None:
        if s:
            out.append(s)

    def space() -> None:
        if out and out[-1][-1] not in WHITESPACE:
            out.append(" ")

    # Enter and leave elements explicitly so page depth cannot exhaust the
    # Python call stack. A removed subtree still contributes its outside tail.
    pending = [(root, False)]
    while pending:
        el, leaving = pending.pop()
        name = _local(el.tag)
        if name in _SPACED_ELEMENTS:
            space()
        if leaving or name is None or name in _REMOVED_SUBTREES:
            emit(el.tail)
            continue
        if name not in ("br", "hr"):
            emit(el.text)
        pending.append((el, True))
        pending.extend((child, False) for child in reversed(el))
    return normalize_ws("".join(out))


def render_text(body: bytes, content_type: str | None) -> str:
    """Full §4.1 text (before the ``model_text_chars`` cut)."""
    decoded, is_html = decode_body(body, content_type)
    return html_to_text(decoded) if is_html else decoded


def model_text(
    body: bytes, content_type: str | None, limit: int = MODEL_TEXT_CHARS
) -> tuple[str, bool]:
    """The ``text`` sent to the model and ``text_truncated``."""
    full = render_text(body, content_type)
    if len(full) > limit:
        return full[:limit], True
    return full, False
