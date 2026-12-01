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
    except LookupError:
        return None
    if not getattr(info, "_is_text_encoding", True):  # e.g. base64, zlib
        return None
    return info.name


_CT_CHARSET = re.compile(r"""charset\s*=\s*("([^"]*)"|'([^']*)'|([^\s;"']+))""", re.I)


def _charset_param(content_type: str | None) -> str | None:
    if content_type is None or ";" not in content_type:
        return None
    params = content_type.split(";", 1)[1]
    m = _CT_CHARSET.search(params)
    if not m:
        return None
    return m.group(2) or m.group(3) or m.group(4)


_META_TAG = re.compile(rb"<meta(?=[\s/>])[^>]*>", re.I)
_ATTR = re.compile(rb"""([^\s=/>]+)(?:\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+)))?""")


def _prescan_meta_charset(body: bytes) -> str | None:
    """ASCII prescan of the first 1024 bytes for a meta-declared charset."""
    head = body[:1024]
    for tag in _META_TAG.finditer(head):
        attrs: dict[bytes, bytes] = {}
        for a in _ATTR.finditer(tag.group(0)[5:]):
            name = a.group(1).lower()
            if name not in attrs:
                attrs[name] = a.group(3) or a.group(4) or a.group(5) or b""
        label: str | None = None
        if b"charset" in attrs:
            label = attrs[b"charset"].decode("ascii", "replace")
        elif attrs.get(b"http-equiv", b"").strip().lower() == b"content-type":
            m = _CT_CHARSET.search(attrs.get(b"content", b"").decode("ascii", "replace"))
            if m:
                label = m.group(2) or m.group(3) or m.group(4)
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
    return payload.decode(encoding, errors="replace"), is_html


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

    def walk(el) -> None:
        name = _local(el.tag)
        if name is None:  # comment: contributes nothing, its tail is handled by parent
            return
        spaced = name in _SPACED_ELEMENTS
        if spaced:
            space()
        if name not in ("br", "hr"):
            emit(el.text)
        for child in list(el):
            if _local(child.tag) in _REMOVED_SUBTREES:
                emit(child.tail)
                continue
            walk(child)
            emit(child.tail)
        if spaced:
            space()

    if _local(root.tag) not in _REMOVED_SUBTREES:
        walk(root)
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
