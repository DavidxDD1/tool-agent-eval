"""Runner-side prefetch network layer (REQUIREMENTS §4.1, §7.2).

This is the only module that talks to the network. The model-visible
``fetch_url`` tool never imports it: it only reads the records produced here
(see :mod:`tool_agent_eval.tools`). The runner calls :func:`prefetch` once per
item and ``source_urls`` entry before the model loop.

Network rules (§4.1, used only for prefetch):

- GET only, no body, no cookies, no model-controlled headers; the only header
  we add is ``User-Agent: tool-agent-eval/0.1``.
- At most 3 redirects; each hop must stay HTTPS on the originally requested
  host, otherwise ``redirect_rejected``.
- URLs with user info, non-HTTPS URLs and IP-literal hosts are refused with
  ``address_rejected`` (§4 gives no separate code for these), and so is a
  start URL that cannot be parsed or cannot form a valid request line (space,
  control or non-ASCII character in the path or query, space or control
  character in the host). A redirect ``Location`` with the same problems is
  ``redirect_rejected``; neither ever raises. Any DNS answer
  that contains a loopback, link-local, private or unspecified address is
  ``address_rejected`` too.
- The whole fetch (DNS, connect, TLS, every redirect hop, body) must finish
  within ``fetch_timeout_s``, otherwise ``timeout``. :class:`HTTPSTransport`
  enforces this as an absolute deadline, not only as a per-``recv`` timeout,
  so a server that drips bytes slowly cannot stretch it.
- At most ``max_body_bytes`` bytes are kept; a longer body is cut to that
  prefix with ``truncated: true`` and is still a success.
- Only a final HTTP 200 is a success, anything else is ``http_status``.
- ``network_error`` is DNS resolution, connect, TLS or response read failure
  that is none of the above.

The resolver, transport and clock are injectable so tests never touch real
sockets. Production uses :func:`system_resolver` and :class:`HTTPSTransport`.
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, NamedTuple
from urllib.parse import urljoin, urlsplit

from .tools import LIMITS, PrefetchRecord, sha256_ref

USER_AGENT = "tool-agent-eval/0.1"
MAX_REDIRECTS = 3
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
REQUEST_HEADERS: tuple[tuple[str, str], ...] = (("User-Agent", USER_AGENT),)

# The five network error codes this layer can produce (subset of §4 table).
NETWORK_ERRORS = frozenset(
    {"http_status", "timeout", "redirect_rejected", "address_rejected", "network_error"}
)


# --------------------------------------------------------------------------
# Transport contract
# --------------------------------------------------------------------------


class TransportTimeout(Exception):
    """The time budget ran out (DNS, connect, TLS or read). Maps to ``timeout``."""


class TransportError(Exception):
    """Connect, TLS or read failure. Maps to ``network_error``.

    ``stage`` is ``"connect"``, ``"tls"``, ``"request"`` (the request line or
    headers could not be built) or ``"read"``; it is diagnostic only.
    """

    def __init__(self, stage: str, detail: str = ""):
        super().__init__(f"{stage}: {detail}" if detail else stage)
        self.stage = stage


class ResolveError(Exception):
    """DNS resolution failed outright. Maps to ``network_error``."""


@dataclass(frozen=True)
class Request:
    """One HTTPS GET hop, already checked against the §4.1 rules.

    ``addresses`` are the vetted IPs the transport must connect to (it must
    not resolve ``host`` again). ``max_bytes`` is how many body bytes the
    transport may read at most; it is one more than the keep limit so the
    caller can tell whether the body was longer.
    """

    url: str
    host: str
    port: int
    target: str
    addresses: tuple[str, ...]
    timeout: float
    max_bytes: int
    method: str = "GET"
    headers: tuple[tuple[str, str], ...] = REQUEST_HEADERS


@dataclass(frozen=True)
class Response:
    """What a transport returns for one hop.

    ``headers`` are raw ``(name, value)`` pairs exactly as received. ``body``
    is only read for status 200 and holds at most ``Request.max_bytes`` bytes.
    """

    status: int
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""

    def header(self, name: str) -> str | None:
        """First raw value of header ``name`` (name match is case-insensitive,
        the value is returned untouched)."""
        lname = name.lower()
        for k, v in self.headers:
            if k.lower() == lname:
                return v
        return None


Resolver = Callable[[str, int, float], Iterable[str]]
Transport = Callable[[Request], Response]


class PrefetchResult(NamedTuple):
    """A manifest record plus the saved bytes (``None`` on failure).

    It unpacks like the ``(record, body)`` pairs :class:`LiveSnapshots` takes.
    """

    record: PrefetchRecord
    body: bytes | None


# --------------------------------------------------------------------------
# URL and address checks
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    host: str
    port: int
    target: str


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    # Shorthand IPv4 forms such as "127.1" or "0x7f.0.0.1".
    try:
        socket.inet_aton(host)
        return True
    except (OSError, ValueError):
        return False


# What http.client refuses in a request line (space, controls, DEL) or cannot
# encode (non-ASCII). Hosts may be IDNs, so only the first set applies there.
_BAD_TARGET_CHAR = re.compile(r"[^\x21-\x7e]")
_BAD_HOST_CHAR = re.compile(r"[\x00-\x20\x7f]")


def _check_url(url: str) -> _Target | None:
    """Parse ``url``; ``None`` unless it is HTTPS, without user info, with a
    DNS host name (not an IP literal), and forms a valid request line."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or 443
    except ValueError:
        return None
    if parts.scheme != "https":
        return None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None
    if not host or _is_ip_literal(host) or _BAD_HOST_CHAR.search(host):
        return None
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if _BAD_TARGET_CHAR.search(target):
        return None
    return _Target(host, port, target)


def _forbidden_address(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_unspecified


# --------------------------------------------------------------------------
# Prefetch
# --------------------------------------------------------------------------


class _Fail(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def prefetch(
    item_id: str,
    url: str,
    *,
    resolver: Resolver | None = None,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
    timeout_s: float = LIMITS["fetch_timeout_s"],
    max_body_bytes: int = LIMITS["max_body_bytes"],
) -> PrefetchResult:
    """Prefetch one ``source_urls`` entry for one item.

    Never raises for network conditions: every failure becomes a record with
    ``ok: false`` and one of :data:`NETWORK_ERRORS`. On failure
    ``final_url`` and ``content_type`` describe the last HTTP response
    received (``None`` if there was none); ``content_hash``, ``byte_length``
    and ``truncated`` are ``None`` and no body is returned.
    """
    resolver = resolver or system_resolver
    transport = transport or HTTPSTransport()
    deadline = clock() + timeout_s
    last: tuple[str, Response] | None = None

    def fail(code: str) -> PrefetchResult:
        final_url, content_type = (last[0], last[1].header("Content-Type")) if last else (None, None)
        record = PrefetchRecord(
            item_id=item_id,
            requested_url=url,
            ok=False,
            error=code,
            final_url=final_url,
            content_type=content_type,
            content_hash=None,
            byte_length=None,
            truncated=None,
        )
        return PrefetchResult(record, None)

    def remaining() -> float:
        left = deadline - clock()
        if left <= 0:
            raise _Fail("timeout")
        return left

    origin = _check_url(url) if isinstance(url, str) else None
    if origin is None:
        return fail("address_rejected")

    current, hop, redirects = url, origin, 0
    try:
        while True:
            addresses = _resolve(resolver, hop, remaining())
            request = Request(
                url=current,
                host=hop.host,
                port=hop.port,
                target=hop.target,
                addresses=addresses,
                timeout=remaining(),
                max_bytes=max_body_bytes + 1,
            )
            try:
                response = transport(request)
            except TransportTimeout:
                raise _Fail("timeout") from None
            except TransportError:
                raise _Fail("network_error") from None
            last = (current, response)
            remaining()  # a hop that overran the budget is a timeout too

            location = response.header("Location")
            if response.status in REDIRECT_STATUSES and location is not None:
                if redirects >= MAX_REDIRECTS:
                    raise _Fail("redirect_rejected")
                try:
                    nxt = urljoin(current, location.strip())
                except ValueError:  # e.g. an unclosed "[" host
                    raise _Fail("redirect_rejected") from None
                nxt_hop = _check_url(nxt)
                if nxt_hop is None or nxt_hop.host != origin.host:
                    raise _Fail("redirect_rejected")
                current, hop, redirects = nxt, nxt_hop, redirects + 1
                continue

            if response.status != 200:
                raise _Fail("http_status")
            break
    except _Fail as f:
        return fail(f.code)

    body = response.body
    truncated = len(body) > max_body_bytes
    body = body[:max_body_bytes]
    record = PrefetchRecord(
        item_id=item_id,
        requested_url=url,
        ok=True,
        error=None,
        final_url=current,
        content_type=response.header("Content-Type"),
        content_hash=sha256_ref(body),
        byte_length=len(body),
        truncated=truncated,
    )
    return PrefetchResult(record, body)


def _resolve(resolver: Resolver, hop: _Target, timeout: float) -> tuple[str, ...]:
    try:
        raw = tuple(resolver(hop.host, hop.port, timeout))
    except TransportTimeout:
        raise _Fail("timeout") from None
    except ResolveError:
        raise _Fail("network_error") from None
    try:
        forbidden = [_forbidden_address(a) for a in raw]
    except ValueError:  # resolver handed back something that is not an IP
        raise _Fail("network_error") from None
    if not raw:
        raise _Fail("network_error")
    if any(forbidden):
        raise _Fail("address_rejected")
    return raw


# --------------------------------------------------------------------------
# Production resolver and transport
# --------------------------------------------------------------------------


def system_resolver(host: str, port: int, timeout: float) -> list[str]:
    """``getaddrinfo`` bounded by ``timeout`` (it has no timeout of its own)."""
    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as e:  # handed to the caller below
            box["error"] = e

    worker = threading.Thread(target=run, name="prefetch-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TransportTimeout("dns")
    err = box.get("error")
    if isinstance(err, (OSError, UnicodeError)):
        raise ResolveError(str(err)) from err
    if err is not None:
        raise err  # type: ignore[misc]
    addrs: list[str] = []
    for info in box["infos"]:  # type: ignore[union-attr]
        addr = info[4][0]
        if addr not in addrs:
            addrs.append(addr)
    return addrs


class HTTPSTransport:
    """One HTTPS GET over ``http.client``, connecting only to the vetted IPs.

    Certificates are verified against ``Request.host`` (SNI and hostname
    check). Response headers are passed through raw, so ``Content-Type``
    keeps its parameters, case and spacing. Only a 200 body is read, and at
    most ``Request.max_bytes`` of it.
    """

    CHUNK = 64 * 1024

    def __init__(
        self,
        ssl_context: ssl.SSLContext | None = None,
        connect: Callable[[tuple[str, int], float], socket.socket] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ctx = ssl_context or ssl.create_default_context()
        self._connect_fn = connect
        self._clock = clock

    def __call__(self, req: Request) -> Response:
        deadline = self._clock() + req.timeout
        sock = self._connect(req, deadline)
        try:
            tls = self._handshake(sock, req, deadline)
        except BaseException:
            sock.close()
            raise
        try:
            return self._exchange(tls, req, deadline)
        finally:
            tls.close()

    def _left(self, deadline: float) -> float:
        left = deadline - self._clock()
        if left <= 0:
            raise TransportTimeout("deadline")
        return left

    def _connect(self, req: Request, deadline: float) -> socket.socket:
        connect = self._connect_fn or socket.create_connection
        last: Exception | None = None
        for addr in req.addresses:
            try:
                return connect((addr, req.port), self._left(deadline))
            except TimeoutError as e:
                raise TransportTimeout(f"connect {addr}") from e
            except OSError as e:
                last = e
        raise TransportError("connect", str(last or "no address"))

    def _handshake(self, sock: socket.socket, req: Request, deadline: float) -> socket.socket:
        try:
            sock.settimeout(self._left(deadline))
            return self._ctx.wrap_socket(sock, server_hostname=req.host)
        except TimeoutError as e:
            raise TransportTimeout("tls") from e
        except (ssl.SSLError, ssl.CertificateError, OSError, ValueError) as e:
            raise TransportError("tls", str(e)) from e

    def _exchange(self, tls: socket.socket, req: Request, deadline: float) -> Response:
        def arm() -> None:
            tls.settimeout(self._left(deadline))

        try:
            conn = http.client.HTTPSConnection(req.host, req.port, context=self._ctx)
            # Already connected to a vetted IP; never reconnect. Every send and
            # raw read re-arms the timeout to the time left (see _DeadlineSocket).
            conn.sock = _DeadlineSocket(tls, arm)
            conn.putrequest(req.method, req.target, skip_accept_encoding=True)
            conn.putheader("Accept-Encoding", "identity")
            for name, value in req.headers:
                conn.putheader(name, value)
        except (http.client.HTTPException, ValueError) as e:
            # InvalidURL, UnicodeEncodeError, bad header value: no valid request.
            raise TransportError("request", str(e)) from e

        resp = None
        try:
            try:
                conn.endheaders()
            except TimeoutError as e:
                raise TransportTimeout("send") from e
            except OSError as e:
                raise TransportError("connect", f"send failed: {e}") from e

            try:
                resp = conn.getresponse()
                headers = tuple(resp.getheaders())
                body = b""
                if resp.status == 200:
                    body = self._read_body(resp, req.max_bytes)
                return Response(resp.status, headers, body)
            except TimeoutError as e:
                raise TransportTimeout("read") from e
            except (http.client.HTTPException, OSError, ValueError) as e:
                # ValueError: http.client lets some malformed framing through as
                # a bare ValueError, e.g. a negative chunk size ("read length
                # must be non-negative or -1"). Still a response read failure.
                raise TransportError("read", str(e)) from e
        finally:
            if resp is not None:
                resp.close()  # drop the reader so closing tls really closes it
            conn.sock = None  # the caller closes the socket

    def _read_body(self, resp: http.client.HTTPResponse, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while size < max_bytes:
            chunk = resp.read(min(self.CHUNK, max_bytes - size))
            if not chunk:
                # read(amt) reports a short Content-Length body as plain EOF;
                # treat it as the read failure it is.
                if resp.length:
                    raise http.client.IncompleteRead(b"".join(chunks), resp.length)
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)


class _DeadlineSocket:
    """What ``http.client`` sees as its socket.

    A socket timeout only bounds one ``recv``; a server that sends a byte just
    before each timeout could keep the exchange going forever. So ``arm`` (set
    the timeout to the time left before the deadline, or raise
    :class:`TransportTimeout`) runs before every send and before every raw
    read under ``http.client``'s buffered reader. No single wait can then
    outlast the deadline, and the deadline is checked again before the next.
    """

    def __init__(self, sock: socket.socket, arm: Callable[[], None]):
        self._sock = sock
        self._arm = arm

    def sendall(self, data: bytes) -> None:
        self._arm()
        self._sock.sendall(data)

    def makefile(self, mode: str = "rb", *args: object, **kwargs: object) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError(f"unsupported mode {mode!r}")
        raw = self._sock.makefile("rb", buffering=0)
        return io.BufferedReader(_DeadlineReader(raw, self._arm))

    def close(self) -> None:
        pass  # HTTPSTransport closes the real socket


class _DeadlineReader(io.RawIOBase):
    def __init__(self, raw: io.RawIOBase, arm: Callable[[], None]):
        self._raw = raw
        self._arm = arm

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int | None:  # type: ignore[override]
        self._arm()
        return self._raw.readinto(b)

    def close(self) -> None:
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()
