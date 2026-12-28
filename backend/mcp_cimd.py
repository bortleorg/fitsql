"""
Client ID Metadata Documents: an app's client_id is an https URL where it describes
itself (draft-ietf-oauth-client-id-metadata-document). Claude and ChatGPT use them.

The URL comes from whoever opens the sign-in page, so fetching it must not let them reach
into the local network: https only, every address the name resolves to has to be public,
the connection goes to the address that was checked, redirects aren't followed, and size
and time are capped.
"""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

MAX_BYTES = 10_240
TIMEOUT_S = 5.0                          # clients give the whole sign-in step about 10 s
MIN_TTL_S, MAX_TTL_S = 300, 86_400
CACHE_SIZE = 100
FETCHES_PER_MINUTE = 30


class DocumentError(Exception):
    """The document can't be used; the message is safe to show."""


class Unreachable(DocumentError):
    """It couldn't be fetched this time."""


class InvalidDocument(DocumentError):
    """It was fetched, or its address read, and isn't acceptable."""


def is_document_url(client_id: str) -> bool:
    return client_id.startswith("https://")


def _check_url(url: str):
    try:
        p = urlsplit(url)
        host, port = p.hostname, p.port
    except ValueError:
        raise InvalidDocument("its address isn't valid")
    if (not host or p.username is not None or "#" in url or len(url) > 1000 or not url.isascii()
            or re.search(r"[\s\\\x00-\x1f]", url) or p.path in ("", "/")
            or any(s in (".", "..") for s in re.sub("%2e", ".", p.path, flags=re.I).split("/"))):
        raise InvalidDocument("its address isn't valid")
    return p, host, port or 443


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        # Addresses that tunnel to an IPv4 one are only as public as that one
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return inner.is_global and not inner.is_multicast
    return ip.is_global and not ip.is_multicast


def _resolve(host: str, port: int) -> list:
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise Unreachable("its address couldn't be looked up")
    addresses = list(dict.fromkeys(info[4][0].split("%")[0] for info in found))
    if not addresses or not all(_public(a) for a in addresses):
        raise InvalidDocument("its address is on a private network")
    return sorted(addresses, key=lambda a: ":" in a)        # IPv4 first: containers often lack IPv6


class _PinnedConnection(http.client.HTTPSConnection):
    """TLS to one already checked address, with the certificate checked against the name."""

    def __init__(self, host, port, address, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._address = address
        self.live = None                     # the socket; http.client forgets self.sock while still reading from it

    def connect(self):
        sock = socket.create_connection((self._address, self.port), self.timeout)
        # Assigned before the handshake, so that _hang_up can end a slow one
        self.sock = self.live = self._context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
        self.sock.do_handshake()


def _hang_up(conn):
    try:
        socket.socket.shutdown(conn.live, socket.SHUT_RDWR)
    except (OSError, TypeError):             # already closed, or not connected yet
        pass


def _download(url: str):
    """(status, headers, body) of a GET, within the limits above."""
    p, host, port = _check_url(url)
    deadline = time.monotonic() + TIMEOUT_S
    failure = Unreachable("the app's site didn't answer")
    for address in _resolve(host, port)[:3]:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        conn = _PinnedConnection(host, port, address, left)
        # The socket's timeout starts over with every byte that arrives; this one doesn't
        watchdog = threading.Timer(left, _hang_up, [conn])
        watchdog.daemon = True
        watchdog.start()
        try:
            conn.request("GET", p.path + (f"?{p.query}" if p.query else ""),
                         headers={"Accept": "application/json", "User-Agent": "fitsql"})
            res = conn.getresponse()
            body = b""
            while chunk := res.read1(4096):
                body += chunk
                if len(body) > MAX_BYTES:
                    raise InvalidDocument("it is too large")
                if time.monotonic() > deadline:
                    raise Unreachable("the app's site is too slow")
            if res.length or time.monotonic() >= deadline:          # cut off, by the site or by _hang_up
                raise Unreachable("the app's site is too slow")
            return res.status, res.headers, body
        except (OSError, http.client.HTTPException):
            continue
        finally:
            watchdog.cancel()
            conn.close()
    raise failure


def parse(url: str, body: bytes) -> dict:
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        raise InvalidDocument("it isn't a JSON object")
    if doc.get("client_id") != url:
        raise InvalidDocument("it names a different client_id")
    if not isinstance(doc.get("client_name"), str) or not doc["client_name"].strip():
        raise InvalidDocument("it has no client_name")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 50:
        raise InvalidDocument("it has no redirect_uris")
    for key in ("grant_types", "token_endpoint_auth_methods_supported"):
        if doc.get(key) is not None and not isinstance(doc[key], list):
            raise InvalidDocument(f"its {key} isn't a list")
    if "client_secret" in doc:
        raise InvalidDocument("it contains a secret")
    return doc


def _ttl(headers) -> float:
    cc = (headers.get("Cache-Control") or "").lower()
    if "no-store" in cc or "no-cache" in cc:
        return MIN_TTL_S
    m = re.search(r"max-age=(\d{1,9})", cc)
    return min(max(int(m.group(1)) if m else MIN_TTL_S, MIN_TTL_S), MAX_TTL_S)


_cache = OrderedDict()                   # url -> (expires, document); only good documents
_fetches = []
_active = threading.BoundedSemaphore(4)  # slow sites may hold this many of the app's worker threads
_lock = threading.Lock()


def get(url: str) -> dict:
    """The validated document at `url`, from cache while fresh."""
    _check_url(url)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(url)
        if hit and hit[0] > now:
            _cache.move_to_end(url)
            return hit[1]
        _fetches[:] = [t for t in _fetches if now - t < 60]
        if len(_fetches) >= FETCHES_PER_MINUTE:
            raise Unreachable("too many sign-in attempts right now, try again in a minute")
        _fetches.append(now)
    try:
        if not _active.acquire(blocking=False):
            raise Unreachable("too many sign-in attempts right now, try again in a minute")
        try:
            status, headers, body = _download(url)
        finally:
            _active.release()
        if status >= 500 or status == 429:
            raise Unreachable(f"the app's site answered with an error ({status})")
        if status != 200:
            raise InvalidDocument(f"the app's site answered {status} instead of the document")
    except Unreachable:
        if hit:                          # an old copy beats turning a known app away
            return hit[1]
        raise
    doc = parse(url, body)
    with _lock:
        _cache[url] = (now + _ttl(headers), doc)
        _cache.move_to_end(url)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return doc
