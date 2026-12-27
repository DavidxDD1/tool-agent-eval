"""Runner prefetch network layer (REQUIREMENTS §4, §4.1, §7.2).

Every test injects a fake resolver and a fake transport (or, for
``HTTPSTransport``, a fake socket and TLS context). The autouse
``no_network`` fixture in ``conftest.py`` fails any real socket use, and no
model is involved.
"""

from __future__ import annotations

import hashlib
import io
import ssl

import pytest

from conftest import NetworkAccessError
from tool_agent_eval import prefetch as pf
from tool_agent_eval.prefetch import (
    MAX_REDIRECTS,
    NETWORK_ERRORS,
    USER_AGENT,
    HTTPSTransport,
    Request,
    ResolveError,
    Response,
    TransportError,
    TransportTimeout,
    prefetch,
)
from tool_agent_eval.tools import (
    ENV_ERRORS,
    LIMITS,
    ItemTools,
    LiveSnapshots,
    ReplaySnapshots,
    write_snapshot,
)

HOST = "data.example.org"
URL = f"https://{HOST}/page?x=1"
PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
HTML = b"<html><body><table><tr><td>6378.137</td><td>6356.752</td></tr></table></body></html>"
RAW_CT = "Text/HTML; charset=UTF-8"


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FakeResolver:
    def __init__(self, answers=None, default=(PUBLIC_V4,)):
        self.answers = answers or {}
        self.default = default
        self.calls = []

    def __call__(self, host, port, timeout):
        self.calls.append((host, port, timeout))
        ans = self.answers.get(host, self.default)
        if isinstance(ans, BaseException):
            raise ans
        return list(ans)


class FakeTransport:
    """Maps URL -> Response or exception; records every Request."""

    def __init__(self, routes=None, default=None):
        self.routes = routes or {}
        self.default = default
        self.requests: list[Request] = []

    def __call__(self, req):
        self.requests.append(req)
        out = self.routes.get(req.url, self.default)
        if out is None:
            raise AssertionError(f"unexpected request {req.url}")
        if isinstance(out, BaseException):
            raise out
        return out


def ok(body=HTML, content_type=RAW_CT, extra=()):
    headers = tuple(extra) + ((("Content-Type", content_type),) if content_type is not None else ())
    return Response(200, headers, body)


def redirect(location, status=302):
    return Response(status, (("Location", location), ("Content-Type", "text/html")))


def run(url=URL, routes=None, resolver=None, **kw):
    resolver = resolver or FakeResolver()
    transport = routes if isinstance(routes, FakeTransport) else FakeTransport(routes or {url: ok()})
    result = prefetch("t-item", url, resolver=resolver, transport=transport, **kw)
    return result, transport, resolver


def assert_failed(result, code):
    rec, body = result
    assert rec.ok is False and rec.error == code
    assert body is None
    assert rec.content_hash is None and rec.byte_length is None and rec.truncated is None
    assert rec.requested_url and rec.item_id == "t-item"


# --------------------------------------------------------------------------
# Success
# --------------------------------------------------------------------------


def test_success_get_record_and_raw_content_type():
    (rec, body), transport, resolver = run()
    assert rec.ok is True and rec.error is None
    assert rec.item_id == "t-item"
    assert rec.requested_url == URL and rec.final_url == URL
    assert rec.content_type == RAW_CT  # raw header value: params, case, spacing kept
    assert body == HTML
    assert rec.byte_length == len(HTML)
    assert rec.truncated is False
    assert rec.content_hash == "sha256:" + hashlib.sha256(HTML).hexdigest()
    assert set(rec.to_manifest()) == {
        "item_id", "requested_url", "ok", "error", "final_url",
        "content_type", "content_hash", "byte_length", "truncated",
    }

    (req,) = transport.requests
    assert req.method == "GET"
    assert req.headers == (("User-Agent", "tool-agent-eval/0.1"),)
    assert USER_AGENT == "tool-agent-eval/0.1"
    assert not any(k.lower() in ("cookie", "authorization", "content-length") for k, _ in req.headers)
    assert (req.host, req.port, req.target) == (HOST, 443, "/page?x=1")
    assert req.addresses == (PUBLIC_V4,)
    assert req.max_bytes == LIMITS["max_body_bytes"] + 1
    assert 0 < req.timeout <= LIMITS["fetch_timeout_s"] == 20
    assert resolver.calls[0][:2] == (HOST, 443)


@pytest.mark.parametrize(
    "raw",
    [
        "Text/HTML; charset=UTF-8",
        "text/html;charset=ISO-8859-1",
        "application/json ;  Charset=\"utf-8\"",
        "TEXT/PLAIN",
    ],
)
def test_content_type_is_stored_verbatim(raw):
    (rec, _), _, _ = run(routes={URL: ok(content_type=raw)})
    assert rec.content_type == raw


def test_header_name_lookup_is_case_insensitive_value_is_not():
    (rec, _), _, _ = run(routes={URL: Response(200, (("content-TYPE", "Text/Plain; A=B"),), b"x")})
    assert rec.content_type == "Text/Plain; A=B"


def test_missing_content_type_is_none():
    (rec, body), _, _ = run(routes={URL: ok(content_type=None)})
    assert rec.ok is True and rec.content_type is None and body == HTML


def test_result_feeds_live_and_replay_fetch_url(tmp_path):
    result, _, _ = run()
    item = {
        "id": "t-item",
        "source_urls": [URL],
        "allowed_tools": ["fetch_url", "extract_fields", "cite"],
        "answer_fields": [{"name": "r", "type": "number", "description": "r"}],
    }
    live = ItemTools(item, LiveSnapshots([result])).execute("fetch_url", {"url": URL})
    assert live["ok"] is True
    assert live["content_type"] == RAW_CT
    assert live["content_hash"] == result.record.content_hash
    assert "6378.137" in live["text"] and "6378.1376356.752" not in live["text"]

    assert write_snapshot(tmp_path, result.body) == result.record.content_hash
    manifest = [result.record.to_manifest()]
    replay = ItemTools(item, ReplaySnapshots(manifest, tmp_path)).execute("fetch_url", {"url": URL})
    assert replay == live


# --------------------------------------------------------------------------
# Truncation
# --------------------------------------------------------------------------


def test_body_over_limit_is_truncated_success_hash_of_prefix():
    limit = LIMITS["max_body_bytes"]
    assert limit == 2_000_000
    big = b"a" * limit + b"bcdef"
    (rec, body), _, _ = run(routes={URL: ok(body=big, content_type="text/plain")})
    assert rec.ok is True and rec.error is None
    assert rec.truncated is True
    assert body == big[:limit] and len(body) == limit
    assert rec.byte_length == limit
    assert rec.content_hash == "sha256:" + hashlib.sha256(big[:limit]).hexdigest()
    assert rec.content_hash != "sha256:" + hashlib.sha256(big).hexdigest()


def test_body_one_over_limit_is_truncated_exactly_at_limit_is_not():
    limit = LIMITS["max_body_bytes"]
    (rec, _), _, _ = run(routes={URL: ok(body=b"z" * (limit + 1))})
    assert rec.truncated is True and rec.byte_length == limit
    (rec, body), _, _ = run(routes={URL: ok(body=b"z" * limit)})
    assert rec.truncated is False and rec.byte_length == limit and len(body) == limit


def test_custom_body_limit():
    (rec, body), transport, _ = run(routes={URL: ok(body=b"0123456789")}, max_body_bytes=4)
    assert (body, rec.truncated, rec.byte_length) == (b"0123", True, 4)
    assert transport.requests[0].max_bytes == 5


# --------------------------------------------------------------------------
# Redirects
# --------------------------------------------------------------------------


def chain(n, final=None):
    """URL -> r1 -> ... -> rn (same host), last one answers ``final``."""
    urls = [URL] + [f"https://{HOST}/r{i}" for i in range(1, n + 1)]
    routes = {u: redirect(urls[i + 1]) for i, u in enumerate(urls[:-1])}
    routes[urls[-1]] = final or ok()
    return urls, routes


@pytest.mark.parametrize("n", [1, 2, 3])
def test_up_to_three_same_host_https_redirects_succeed(n):
    urls, routes = chain(n)
    (rec, body), transport, resolver = run(routes=FakeTransport(routes))
    assert rec.ok is True
    assert rec.requested_url == URL and rec.final_url == urls[-1]
    assert body == HTML and rec.content_type == RAW_CT
    assert [r.url for r in transport.requests] == urls
    assert all(r.host == HOST and r.method == "GET" for r in transport.requests)
    assert len(resolver.calls) == n + 1  # every hop is resolved and vetted


def test_fourth_redirect_is_rejected():
    urls, routes = chain(4)
    (rec, _), transport, _ = run(routes=FakeTransport(routes))
    assert_failed((rec, None), "redirect_rejected")
    assert MAX_REDIRECTS == 3
    assert len(transport.requests) == 4  # the 4th redirect is never followed
    assert rec.final_url == urls[3]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_statuses_are_followed(status):
    nxt = f"https://{HOST}/next"
    (rec, _), _, _ = run(routes={URL: redirect(nxt, status), nxt: ok()})
    assert rec.ok is True and rec.final_url == nxt


def test_relative_location_stays_on_host():
    (rec, _), transport, _ = run(routes={URL: redirect("/moved"), f"https://{HOST}/moved": ok()})
    assert rec.ok is True and rec.final_url == f"https://{HOST}/moved"
    assert transport.requests[1].target == "/moved"


@pytest.mark.parametrize(
    "location",
    [
        f"http://{HOST}/plain",  # leaves HTTPS
        "https://other.example.org/page",  # host change
        "https://sub.data.example.org/page",  # host change (subdomain)
        "https://example.org/page",  # host change (parent)
        f"https://{PUBLIC_V4}/page",  # host change to an IP literal
        f"https://user:pw@{HOST}/page",  # user info on the redirect target
        f"ftp://{HOST}/page",
        "//other.example.org/page",  # scheme-relative host change
    ],
)
def test_bad_redirect_target_is_redirect_rejected(location):
    (rec, body), transport, _ = run(routes={URL: redirect(location)})
    assert_failed((rec, body), "redirect_rejected")
    assert len(transport.requests) == 1


def test_host_compare_ignores_case():
    nxt = f"https://{HOST.upper()}/x"
    (rec, _), _, _ = run(routes={URL: redirect(nxt), nxt: ok()})
    assert rec.ok is True


def test_redirect_later_in_chain_to_other_host_is_rejected():
    a = f"https://{HOST}/a"
    (rec, _), transport, _ = run(routes={URL: redirect(a), a: redirect("https://evil.example/")})
    assert rec.error == "redirect_rejected" and len(transport.requests) == 2


# --------------------------------------------------------------------------
# HTTP status
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [201, 204, 206, 304, 400, 403, 404, 500, 503])
def test_non_200_final_status_is_http_status(status):
    resp = Response(status, (("Content-Type", "Text/HTML; charset=UTF-8"),), b"")
    (rec, body), _, _ = run(routes={URL: resp})
    assert_failed((rec, body), "http_status")
    assert rec.final_url == URL
    assert rec.content_type == "Text/HTML; charset=UTF-8"  # raw header of final response


def test_redirect_status_without_location_is_http_status():
    (rec, _), _, _ = run(routes={URL: Response(302, (), b"")})
    assert rec.error == "http_status" and rec.content_type is None


def test_http_status_after_redirect_reports_final_url():
    nxt = f"https://{HOST}/gone"
    (rec, _), _, _ = run(routes={URL: redirect(nxt), nxt: Response(410)})
    assert rec.error == "http_status" and rec.final_url == nxt


# --------------------------------------------------------------------------
# Address rules
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        f"https://user@{HOST}/",
        f"https://user:secret@{HOST}/",
        f"https://:@{HOST}/",
        f"http://{HOST}/",
        f"HTTP://{HOST}/",
        f"ftp://{HOST}/",
        "https:///nohost",
        "not a url",
        f"https://{PUBLIC_V4}/",
        f"https://[{PUBLIC_V6}]/",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://127.1/",
        "https://0x7f.0.0.1/",
        f"https://{HOST}:99999/",
    ],
)
def test_url_rules_are_address_rejected_before_any_network(url):
    (rec, body), transport, resolver = run(url=url, routes=FakeTransport())
    assert_failed((rec, body), "address_rejected")
    assert rec.final_url is None and rec.content_type is None
    assert resolver.calls == [] and transport.requests == []


def test_non_string_url_is_address_rejected():
    rec, body = prefetch("t-item", None, resolver=FakeResolver(), transport=FakeTransport())
    assert rec.error == "address_rejected" and body is None


@pytest.mark.parametrize(
    "addrs",
    [
        ["127.0.0.1"],  # loopback
        ["127.8.9.10"],
        ["::1"],
        ["169.254.169.254"],  # link-local
        ["fe80::1"],
        ["fe80::1%eth0"],
        ["10.0.0.5"],  # private
        ["172.16.3.4"],
        ["192.168.1.1"],
        ["fd12:3456::1"],
        ["0.0.0.0"],  # unspecified
        ["::"],
        ["::ffff:127.0.0.1"],  # IPv4-mapped loopback
        ["::ffff:10.1.2.3"],
        [PUBLIC_V4, "10.0.0.1"],  # any bad answer rejects the whole fetch
        [PUBLIC_V6, "::1"],
    ],
)
def test_dns_answers_in_forbidden_ranges_are_address_rejected(addrs):
    (rec, body), transport, _ = run(resolver=FakeResolver(default=addrs), routes=FakeTransport())
    assert_failed((rec, body), "address_rejected")
    assert transport.requests == []


def test_redirect_hop_is_resolved_again_and_vetted():
    # Same host, but the second lookup answers a private address (rebinding).
    nxt = f"https://{HOST}/b"
    answers = iter([[PUBLIC_V4], ["192.168.0.10"]])
    looked_up = []

    def rebinding(host, port, timeout):
        looked_up.append(host)
        return next(answers)

    transport = FakeTransport({URL: redirect(nxt), nxt: ok()})
    rec, _ = prefetch("t-item", URL, resolver=rebinding, transport=transport)
    assert rec.error == "address_rejected"
    assert looked_up == [HOST, HOST]
    assert [r.url for r in transport.requests] == [URL]


def test_public_answers_pass_through_to_transport():
    (rec, _), transport, _ = run(resolver=FakeResolver(default=[PUBLIC_V4, PUBLIC_V6]))
    assert rec.ok is True
    assert transport.requests[0].addresses == (PUBLIC_V4, PUBLIC_V6)


# --------------------------------------------------------------------------
# Timeout
# --------------------------------------------------------------------------


def test_transport_timeout_is_timeout():
    (rec, body), _, _ = run(routes={URL: TransportTimeout("read")})
    assert_failed((rec, body), "timeout")


def test_resolver_timeout_is_timeout():
    (rec, body), _, _ = run(resolver=FakeResolver(default=TransportTimeout("dns")))
    assert_failed((rec, body), "timeout")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def slow_transport(clock, routes, seconds_per_hop):
    class Slow(FakeTransport):
        def __call__(self, req):
            out = super().__call__(req)
            clock.now += seconds_per_hop
            return out

    return Slow(routes)


def test_one_deadline_covers_all_hops():
    clock = FakeClock()
    nxt = f"https://{HOST}/slow"
    # 12 s + 12 s > 20 s: the second hop gets only 8 s and overruns it.
    transport = slow_transport(clock, {URL: redirect(nxt), nxt: ok()}, 12)
    rec, body = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport, clock=clock)
    assert_failed((rec, body), "timeout")
    assert [r.timeout for r in transport.requests] == [20, 8]


def test_budget_spent_before_next_hop_is_timeout_without_request():
    clock = FakeClock()
    nxt = f"https://{HOST}/slow"
    transport = slow_transport(clock, {URL: redirect(nxt), nxt: ok()}, 25)
    rec, body = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport, clock=clock)
    assert_failed((rec, body), "timeout")
    assert [r.url for r in transport.requests] == [URL]
    assert transport.requests[0].timeout == LIMITS["fetch_timeout_s"]


def test_remaining_budget_is_passed_to_each_hop():
    clock = FakeClock()
    nxt = f"https://{HOST}/b"

    class Step(FakeTransport):
        def __call__(self, req):
            out = super().__call__(req)
            clock.now += 4
            return out

    transport = Step({URL: redirect(nxt), nxt: ok()})
    rec, _ = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport, clock=clock)
    assert rec.ok is True
    assert [r.timeout for r in transport.requests] == [20, 16]


# --------------------------------------------------------------------------
# network_error
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "resolver",
    [
        FakeResolver(default=ResolveError("NXDOMAIN")),
        FakeResolver(default=[]),
        FakeResolver(default=["not-an-ip"]),
    ],
    ids=["dns-failure", "dns-empty", "dns-garbage"],
)
def test_dns_failure_is_network_error(resolver):
    (rec, body), transport, _ = run(resolver=resolver, routes=FakeTransport())
    assert_failed((rec, body), "network_error")
    assert transport.requests == []


@pytest.mark.parametrize("stage", ["connect", "tls", "read"])
def test_transport_failures_are_network_error(stage):
    (rec, body), _, _ = run(routes={URL: TransportError(stage, "boom")})
    assert_failed((rec, body), "network_error")
    assert rec.final_url is None and rec.content_type is None


# --------------------------------------------------------------------------
# Codes are distinct and come from the §4 table
# --------------------------------------------------------------------------

SCENARIOS = {
    "http_404": ("http_status", {}, {URL: Response(404)}),
    "timeout_read": ("timeout", {}, {URL: TransportTimeout()}),
    "timeout_dns": ("timeout", {"default": TransportTimeout()}, {}),
    "redirect_4": ("redirect_rejected", {}, chain(4)[1]),
    "redirect_http": ("redirect_rejected", {}, {URL: redirect(f"http://{HOST}/")}),
    "redirect_host": ("redirect_rejected", {}, {URL: redirect("https://other.example/")}),
    "dns_private": ("address_rejected", {"default": ["10.0.0.1"]}, {}),
    "dns_loopback": ("address_rejected", {"default": ["127.0.0.1"]}, {}),
    "dns_link_local": ("address_rejected", {"default": ["169.254.0.1"]}, {}),
    "dns_unspecified": ("address_rejected", {"default": ["0.0.0.0"]}, {}),
    "dns_fail": ("network_error", {"default": ResolveError()}, {}),
    "connect": ("network_error", {}, {URL: TransportError("connect")}),
    "tls": ("network_error", {}, {URL: TransportError("tls")}),
    "read": ("network_error", {}, {URL: TransportError("read")}),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_each_failure_maps_to_exactly_one_code(name):
    code, res_kw, routes = SCENARIOS[name]
    (rec, body), _, _ = run(resolver=FakeResolver(**res_kw), routes=FakeTransport(routes))
    assert_failed((rec, body), code)


def test_failure_codes_cover_the_network_rows_and_are_env_errors():
    codes = {c for c, _, _ in SCENARIOS.values()}
    assert codes == NETWORK_ERRORS == {
        "http_status", "timeout", "redirect_rejected", "address_rejected", "network_error",
    }
    assert NETWORK_ERRORS <= ENV_ERRORS


def test_userinfo_non_https_and_ip_literal_urls_use_address_rejected():
    for url in (f"https://u@{HOST}/", f"http://{HOST}/", "https://8.8.8.8/"):
        rec, _ = prefetch("t-item", url, resolver=FakeResolver(), transport=FakeTransport())
        assert rec.error == "address_rejected"


# --------------------------------------------------------------------------
# No real network
# --------------------------------------------------------------------------


def test_default_production_path_is_blocked_by_conftest():
    with pytest.raises(NetworkAccessError):
        prefetch("t-item", URL)


def test_model_tools_module_does_not_import_prefetch():
    import tool_agent_eval.tools as tools_mod

    with open(tools_mod.__file__, encoding="utf-8") as source:
        src = source.read()
    assert "prefetch import" not in src and "import prefetch" not in src
    assert "http.client" not in src and "socket" not in src


# --------------------------------------------------------------------------
# HTTPSTransport over a fake socket (exercises http.client parsing)
# --------------------------------------------------------------------------


class FakeSock:
    def __init__(self, response: bytes = b"", fail_read: BaseException | None = None):
        self.response = response
        self.sent = b""
        self.timeouts = []
        self.closed = False
        self.fail_read = fail_read

    def settimeout(self, t):
        self.timeouts.append(t)

    def sendall(self, data):
        self.sent += data

    def makefile(self, mode, *a, **kw):
        if self.fail_read is not None:
            exc = self.fail_read

            class Boom(io.RawIOBase):
                def readable(self):
                    return True

                def readinto(self, b):
                    raise exc

            return io.BufferedReader(Boom())
        return io.BytesIO(self.response)

    def close(self):
        self.closed = True


class FakeContext:
    # HTTPSConnection also reads these attributes on Python 3.11.
    verify_mode = ssl.CERT_REQUIRED
    check_hostname = True

    def __init__(self, tls_sock=None, error=None):
        self.tls_sock = tls_sock
        self.error = error
        self.server_hostname = None

    def wrap_socket(self, sock, server_hostname=None):
        self.server_hostname = server_hostname
        if self.error is not None:
            raise self.error
        return self.tls_sock


def http_bytes(status_line, headers, body=b""):
    head = status_line + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
    return head.encode("latin-1") + body


def make_request(**kw):
    base = dict(
        url=URL, host=HOST, port=443, target="/page?x=1",
        addresses=(PUBLIC_V4, PUBLIC_V6), timeout=20.0, max_bytes=LIMITS["max_body_bytes"] + 1,
    )
    base.update(kw)
    return Request(**base)


def transport_with(raw=b"", *, connect_errors=(), tls_error=None, fail_read=None):
    tls = FakeSock(raw, fail_read=fail_read)
    plain = FakeSock()
    ctx = FakeContext(tls, tls_error)
    connected = []
    errors = list(connect_errors)

    def connect(addr, timeout):
        connected.append((addr, timeout))
        if errors:
            raise errors.pop(0)
        return plain

    return HTTPSTransport(ssl_context=ctx, connect=connect), tls, plain, ctx, connected


def test_https_transport_sends_plain_get_and_keeps_raw_headers():
    body = b"<p>hi</p>"
    raw = http_bytes(
        "HTTP/1.1 200 OK",
        [("Content-Type", "Text/HTML; charset=UTF-8"), ("Content-Length", str(len(body))), ("Set-Cookie", "a=b")],
        body,
    )
    t, tls, plain, ctx, connected = transport_with(raw)
    resp = t(make_request())
    assert resp.status == 200 and resp.body == body
    assert resp.header("Content-Type") == "Text/HTML; charset=UTF-8"
    assert ctx.server_hostname == HOST
    assert connected[0][0] == (PUBLIC_V4, 443)  # connects to the vetted IP, no own DNS
    assert tls.closed is True

    head = tls.sent.decode("latin-1")
    lines = head.split("\r\n")
    assert lines[0] == "GET /page?x=1 HTTP/1.1"
    names = {ln.split(":", 1)[0].lower(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
    assert names["host"] == HOST
    assert names["user-agent"] == "tool-agent-eval/0.1"
    assert names["accept-encoding"] == "identity"
    assert set(names) == {"host", "user-agent", "accept-encoding"}
    assert head.endswith("\r\n\r\n")  # no request body


def test_https_transport_end_to_end_through_prefetch():
    raw = http_bytes("HTTP/1.1 200 OK", [("Content-Type", "application/JSON ; charset=utf-8")], b'{"a": 1}')
    t, *_ = transport_with(raw)
    rec, body = prefetch("t-item", URL, resolver=FakeResolver(), transport=t)
    assert rec.ok is True and body == b'{"a": 1}'
    assert rec.content_type == "application/JSON ; charset=utf-8"


def test_https_transport_reads_at_most_max_bytes():
    body = b"x" * 1000
    raw = http_bytes("HTTP/1.1 200 OK", [("Content-Length", "1000")], body)
    t, *_ = transport_with(raw)
    resp = t(make_request(max_bytes=11))
    assert resp.body == b"x" * 11

    rec, saved = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport_with(raw)[0], max_body_bytes=10)
    assert rec.truncated is True and saved == b"x" * 10


def test_https_transport_does_not_read_non_200_body():
    raw = http_bytes("HTTP/1.1 302 Found", [("Location", "/x"), ("Content-Length", "5")], b"hello")
    t, *_ = transport_with(raw)
    resp = t(make_request())
    assert resp.status == 302 and resp.body == b"" and resp.header("location") == "/x"


def test_https_transport_tries_next_address_then_connect_error():
    t, _, _, _, connected = transport_with(http_bytes("HTTP/1.1 200 OK", []), connect_errors=[ConnectionRefusedError()])
    assert t(make_request()).status == 200
    assert [a for a, _ in connected] == [(PUBLIC_V4, 443), (PUBLIC_V6, 443)]

    t, *_ = transport_with(connect_errors=[ConnectionRefusedError(), OSError("unreachable")])
    with pytest.raises(TransportError) as e:
        t(make_request())
    assert e.value.stage == "connect"
    rec, _ = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport_with(
        connect_errors=[ConnectionRefusedError()])[0])
    assert rec.error == "network_error"


def test_https_transport_tls_failure_is_network_error():
    for err in (ssl.SSLCertVerificationError("bad cert"), ssl.SSLError("handshake failure")):
        t, _, plain, *_ = transport_with(tls_error=err)
        with pytest.raises(TransportError) as e:
            t(make_request())
        assert e.value.stage == "tls" and plain.closed is True
        rec, _ = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport_with(tls_error=err)[0])
        assert rec.error == "network_error"


@pytest.mark.parametrize(
    "raw",
    [
        b"",  # server closed before a status line
        b"garbage\r\n\r\n",
        http_bytes("HTTP/1.1 200 OK", [("Content-Length", "100")], b"short"),  # incomplete body
    ],
    ids=["empty", "bad-status-line", "incomplete-read"],
)
def test_https_transport_read_failure_is_network_error(raw):
    t, *_ = transport_with(raw)
    with pytest.raises(TransportError) as e:
        t(make_request())
    assert e.value.stage == "read"
    rec, _ = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport_with(raw)[0])
    assert rec.error == "network_error"


# P3: http.client raises a bare ValueError ("read length must be non-negative
# or -1") for a negative chunk size. It must become a network_error record,
# not an exception escaping prefetch(). The other malformed chunked bodies
# guard against regressions in the same read path.
CHUNKED_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n"


@pytest.mark.parametrize(
    "chunks",
    [
        b"-5\r\nhello\r\n0\r\n\r\n",
        b"zz\r\nhello\r\n0\r\n\r\n",
        b"\r\n",
        b"10\r\nhello",
    ],
    ids=["negative-chunk-size", "non-hex-chunk-size", "empty-chunk-size", "truncated-chunk"],
)
def test_https_transport_malformed_chunked_body_is_network_error(chunks):
    raw = CHUNKED_HEAD + chunks
    t, tls, *_ = transport_with(raw)  # production HTTPSTransport over a fake socket
    with pytest.raises(TransportError) as e:
        t(make_request())
    assert e.value.stage == "read" and tls.closed is True

    rec, body = prefetch("t-item", URL, resolver=FakeResolver(), transport=transport_with(raw)[0])
    assert_failed((rec, body), "network_error")
    assert rec.ok is False and rec.final_url is None


def test_https_transport_reset_during_read_is_network_error():
    t, *_ = transport_with(fail_read=ConnectionResetError())
    rec, _ = prefetch("t-item", URL, resolver=FakeResolver(), transport=t)
    assert rec.error == "network_error"


@pytest.mark.parametrize("where", ["connect", "tls", "read"])
def test_https_transport_socket_timeouts_are_timeout(where):
    if where == "connect":
        t, *_ = transport_with(connect_errors=[TimeoutError()])
    elif where == "tls":
        t, *_ = transport_with(tls_error=TimeoutError("handshake timed out"))
    else:
        t, *_ = transport_with(fail_read=TimeoutError("timed out"))
    with pytest.raises(TransportTimeout):
        t(make_request())
    t2 = {
        "connect": lambda: transport_with(connect_errors=[TimeoutError()]),
        "tls": lambda: transport_with(tls_error=TimeoutError()),
        "read": lambda: transport_with(fail_read=TimeoutError()),
    }[where]()[0]
    rec, _ = prefetch("t-item", URL, resolver=FakeResolver(), transport=t2)
    assert rec.error == "timeout"


# P1: a server-controlled Location or a start URL that cannot form a valid
# request line must become a failure record, never an exception (§7.2: failed
# prefetches are written to the manifest too).
@pytest.mark.parametrize(
    "kind, value, code",
    [
        ("location", "https://[data.example.org/x", "redirect_rejected"),  # unclosed bracket host
        ("location", "https://[::1/x", "redirect_rejected"),
        ("location", "//[oops/x", "redirect_rejected"),
        ("location", "/a b", "redirect_rejected"),  # unescaped space
        ("location", f"https://{HOST}/a b", "redirect_rejected"),
        ("location", "/café", "redirect_rejected"),  # non-ASCII path (UTF-8 on the wire)
        ("location", "/数据?q=1", "redirect_rejected"),
        ("location", "/page?q=ü", "redirect_rejected"),
        ("start", f"https://{HOST}/a b", "address_rejected"),
        ("start", f"https://{HOST}/ü", "address_rejected"),
        ("start", f"https://{HOST}/数据?q=1", "address_rejected"),
        ("start", f"https://{HOST}/?q=ü", "address_rejected"),
        ("start", f"https://{HOST}/a\x7fb", "address_rejected"),
        ("start", "https://data example.org/", "address_rejected"),
        ("start", "https://[data.example.org/x", "address_rejected"),
        ("request", {"target": "/a b"}, None),  # transport guard: request building
        ("request", {"target": "/ü"}, None),
        ("request", {"host": "data example.org"}, None),
    ],
)
def test_malformed_url_or_location_is_failure_record_not_exception(kind, value, code):
    if kind == "request":
        t, tls, *_ = transport_with(http_bytes("HTTP/1.1 200 OK", [("Content-Length", "0")]))
        with pytest.raises(TransportError) as e:
            t(make_request(**value))
        assert e.value.stage == "request" and tls.closed is True
        return

    if kind == "location":
        head = f"HTTP/1.1 302 Found\r\nLocation: {value}\r\nContent-Length: 0\r\n\r\n"
        url, raw = URL, head.encode("utf-8")
    else:
        url, raw = value, http_bytes("HTTP/1.1 200 OK", [("Content-Length", "2")], b"hi")
    t, tls, *_ = transport_with(raw)  # production HTTPSTransport over a fake socket
    resolver = FakeResolver()
    rec, body = prefetch("t-item", url, resolver=resolver, transport=t)
    assert_failed((rec, body), code)
    assert code in NETWORK_ERRORS
    assert rec.requested_url == url
    if kind == "location":
        assert tls.sent.count(b" HTTP/1.1\r\n") == 1  # the bad hop is never requested
        assert rec.final_url == URL
    else:
        assert tls.sent == b"" and resolver.calls == []


# P2: socket timeouts bound one recv each. A server that drips one byte every
# 0.4 s never trips a 1 s recv timeout, so the transport must enforce the
# whole budget as an absolute deadline.
class DripSock(FakeSock):
    """Fake TLS socket: after ``fast`` instant bytes, every raw read takes
    ``delay`` fake seconds and returns one byte; it raises ``TimeoutError``
    only when the current socket timeout is shorter than ``delay``."""

    def __init__(self, response, clock, delay, fast):
        super().__init__(response)
        self.clock, self.delay, self.fast = clock, delay, fast
        self.timeout = None
        self.pos = 0
        self.raw_reads = 0

    def settimeout(self, t):
        super().settimeout(t)
        self.timeout = t

    def makefile(self, mode, buffering=None, **kw):
        sock = self

        class Drip(io.RawIOBase):
            def readable(self):
                return True

            def readinto(self, b):
                sock.raw_reads += 1
                if sock.pos >= len(sock.response):
                    return 0
                if sock.pos < sock.fast:
                    n = min(len(b), sock.fast - sock.pos)
                else:
                    if sock.timeout is not None and sock.timeout < sock.delay:
                        sock.clock.now += sock.timeout
                        raise TimeoutError("timed out")
                    sock.clock.now += sock.delay
                    n = 1
                b[:n] = sock.response[sock.pos:sock.pos + n]
                sock.pos += n
                return n

        return Drip() if buffering == 0 else io.BufferedReader(Drip())


@pytest.mark.parametrize("phase", ["status-line", "body"])
def test_https_transport_enforces_absolute_deadline_on_slow_drip(phase):
    clock = FakeClock()
    body = b"x" * 200
    raw = http_bytes("HTTP/1.1 200 OK", [("Content-Length", str(len(body)))], body)
    fast = 0 if phase == "status-line" else len(raw) - len(body)
    drip = DripSock(raw, clock, delay=0.4, fast=fast)
    t = HTTPSTransport(ssl_context=FakeContext(drip), connect=lambda addr, timeout: FakeSock(), clock=clock)

    start, budget = clock.now, 1.0
    rec, body_out = prefetch("t-item", URL, resolver=FakeResolver(), transport=t, clock=clock, timeout_s=budget)
    elapsed = clock.now - start
    assert_failed((rec, body_out), "timeout")
    assert elapsed <= budget + 0.05, f"fetch ran {elapsed:.1f}s on a {budget}s budget"
    assert drip.raw_reads < 10  # stopped early, did not read the whole drip
    assert drip.closed is True


def test_system_resolver_maps_dns_errors(monkeypatch):
    import socket

    def gai_fail(*a, **kw):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", gai_fail)
    with pytest.raises(ResolveError):
        pf.system_resolver(HOST, 443, 1.0)
    rec, _ = prefetch("t-item", URL, transport=FakeTransport())
    assert rec.error == "network_error"


def test_system_resolver_returns_unique_addresses(monkeypatch):
    import socket

    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_V4, 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_V4, 443)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (PUBLIC_V6, 443, 0, 0)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: infos)
    assert pf.system_resolver(HOST, 443, 1.0) == [PUBLIC_V4, PUBLIC_V6]
