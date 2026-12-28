"""Section 4.1 deterministic text generation. No network, no model."""

from __future__ import annotations

import re
import socket

import pytest

from tool_agent_eval.text import MODEL_TEXT_CHARS, model_text, normalize_ws, render_text

NBSP = chr(0xA0)
NNBSP = chr(0x202F)
EM_SPACE = chr(0x2003)
BOM = chr(0xFEFF)
REPL = chr(0xFFFD)
E_ACUTE = chr(0xE9)
EURO = chr(0x20AC)
FULLWIDTH_A = chr(0xFF21)

TABLE_HTML = b"<table><tr><td>6378.137</td><td>6356.752</td></tr></table>"


def test_html_table_cells_are_separated():
    """M1 fixture (REQUIREMENTS 4.1 / 11): adjacent cells must not glue together."""
    text, truncated = model_text(TABLE_HTML, "text/html")
    assert not truncated
    assert "6378.1376356.752" not in text
    assert re.search(r"(?:^|\s)6378\.137\s+6356\.752(?:\s|$)", text)
    assert text == "6378.137 6356.752"


def test_html_table_without_content_type_is_sniffed_as_html():
    assert render_text(TABLE_HTML, None) == "6378.137 6356.752"


def test_network_guard_is_active():
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.create_connection(("example.invalid", 443))


# -- media type -------------------------------------------------------------


@pytest.mark.parametrize(
    "ctype",
    ["text/html", "TEXT/HTML; charset=utf-8", "application/xhtml+xml"],
)
def test_media_type_containing_html_is_html(ctype):
    assert render_text(b"<p>a</p><p>b</p>", ctype) == "a b"


@pytest.mark.parametrize(
    "ctype",
    [
        "application/json",
        "application/xml",
        "text/plain",
        "application/octet-stream",
        "application/pdf",
        "text/csv; charset=utf-8",
    ],
)
def test_other_media_types_are_plain_text(ctype):
    body = b'<p>a</p>  {"k": "v"}\n'
    assert render_text(body, ctype) == body.decode()


def test_missing_type_with_leading_lt_after_bom_and_ws_is_html():
    assert render_text(b"\xef\xbb\xbf \n <p>x</p><p>y</p>", None) == "x y"


def test_missing_type_without_leading_lt_is_plain_text():
    body = b'{"html": "<b>x</b>"}'
    assert render_text(body, None) == body.decode()


def test_plain_text_is_not_whitespace_normalised():
    s = "a" + NBSP + NBSP + "b\n\n c "
    assert render_text(s.encode(), "text/plain") == s


# -- charset order ----------------------------------------------------------


def test_bom_wins_over_content_type_charset():
    body = (BOM + E_ACUTE).encode("utf-16-le")
    assert render_text(body, "text/plain; charset=iso-8859-1") == E_ACUTE


def test_utf16be_bom():
    assert render_text((BOM + "x").encode("utf-16-be"), "text/plain") == "x"


def test_content_type_charset_wins_over_meta():
    body = ('<meta charset="utf-8"><p>' + E_ACUTE + "</p>").encode("iso-8859-1")
    assert render_text(body, 'text/html; charset="ISO-8859-1"') == E_ACUTE


def test_meta_charset_prescan_for_html():
    body = ('<html><head><meta charset="windows-1252"></head><p>' + EURO + "</p>").encode("cp1252")
    assert render_text(body, "text/html") == EURO


def test_meta_http_equiv_prescan_for_html():
    body = (
        '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"><p>'
        + E_ACUTE
        + "</p>"
    ).encode("iso-8859-1")
    assert render_text(body, "text/html") == E_ACUTE


def test_meta_beyond_1024_bytes_is_ignored():
    body = b"<p>" + b"x" * 1100 + b'</p><meta charset="iso-8859-1"><p>\xe9</p>'
    assert render_text(body, "text/html").endswith(REPL)


def test_meta_prescan_not_used_for_plain_text():
    body = ('<meta charset="iso-8859-1">' + E_ACUTE).encode("iso-8859-1")
    assert render_text(body, "text/plain") == '<meta charset="iso-8859-1">' + REPL


def test_unknown_charset_falls_through_to_utf8():
    assert render_text(E_ACUTE.encode(), "text/plain; charset=bogus-xyz") == E_ACUTE


def test_non_text_codec_label_is_not_used():
    assert render_text(b"aGk=", "text/plain; charset=base64") == "aGk="


@pytest.mark.parametrize("label", [
    "idna", "punycode", "undefined", "unicode_escape", "raw-unicode-escape", "broken\0label",
])
def test_non_charset_codecs_cannot_transform_the_original_text(label):
    text = E_ACUTE + r" \u0041"
    assert render_text(text.encode(), "text/plain; charset=" + label) == text


@pytest.mark.parametrize("other", ["x-charset=cp1252", 'note="; charset=cp1252"'])
def test_only_the_charset_parameter_controls_decoding(other):
    assert render_text(E_ACUTE.encode(), f"text/plain; {other}; charset=utf-8") == E_ACUTE


@pytest.mark.parametrize("decoy", [
    b'<!-- <meta charset=cp1252> -->', b'<img alt="<meta charset=cp1252>">',
    b'<script>"<meta charset=cp1252>"</script>',
])
def test_only_actual_meta_tags_control_decoding(decoy):
    body = decoy + b'<meta charset=utf-8><p>' + E_ACUTE.encode() + b'</p>'
    assert render_text(body, "text/html") == E_ACUTE


def test_decoded_lone_surrogate_cannot_break_utf8_requests():
    assert render_text(b"+2AA-", "text/plain; charset=utf-7") == REPL


def test_invalid_utf8_is_replaced():
    assert render_text(b"a\xffb", "text/plain") == "a" + REPL + "b"


# -- HTML rules -------------------------------------------------------------


def test_removed_subtrees():
    html = (
        b"<html><head><title>T</title><style>s{}</style></head><body>"
        b"a<script>x()</script><noscript>n</noscript><template>t</template>"
        b"<svg><text>s</text></svg><math><mi>m</mi></math><iframe>i</iframe>b"
        b"</body></html>"
    )
    assert render_text(html, "text/html") == "ab"


def test_character_references_and_nbsp():
    html = b"<p>A&amp;B&nbsp;C&#160;D &lt;x&gt;</p>"
    assert render_text(html, "text/html") == "A&B C D <x>"


def test_inline_elements_do_not_add_space():
    assert render_text(b"<p>ab<span>cd</span><b>e</b></p>", "text/html") == "abcde"


def test_br_and_hr_separate_without_text():
    assert render_text(b"a<br>b<hr>c", "text/html") == "a b c"


def test_block_elements_from_the_list_separate():
    html = b"<ul><li>1</li><li>2</li></ul><h1>x</h1><div>y</div><dl><dt>k</dt><dd>v</dd></dl>"
    assert render_text(html, "text/html") == "1 2 x y k v"


def test_nfkc_and_whitespace_collapse():
    html = ("<p>" + FULLWIDTH_A + EM_SPACE + "\t\n x" + NBSP + " " + NBSP + "y </p>").encode()
    assert render_text(html, "text/html") == "A x y"


def test_comment_tail_is_kept():
    assert render_text(b"<p>a<!-- c -->b</p>", "text/html") == "ab"


def test_deep_html_keeps_inline_tails_and_block_spacing():
    middle = b"ab<!-- ignore -->c<script>ignore</script>d<br>e"
    body = b"<p>top</p>" + b"<div>" * 1200 + middle + b"</div>" * 1200 + b"end"
    assert render_text(body, "text/html") == "top abcd e end"


def test_model_text_truncates_to_32000_code_points():
    body = (E_ACUTE * (MODEL_TEXT_CHARS + 5)).encode()
    text, truncated = model_text(body, "text/plain")
    assert truncated is True
    assert len(text) == MODEL_TEXT_CHARS


def test_model_text_exact_limit_not_truncated():
    text, truncated = model_text(b"x" * MODEL_TEXT_CHARS, "text/plain")
    assert truncated is False and len(text) == MODEL_TEXT_CHARS


def test_normalize_ws():
    s = "  299" + NNBSP + "792" + NBSP + "458\r\n m/s "
    assert normalize_ws(s) == "299 792 458 m/s"
