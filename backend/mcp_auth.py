"""
Who may use the MCP server (/mcp), and the Settings API that manages it.

Two kinds of credential, both sent as `Authorization: Bearer …`:

* plain tokens — listed in MCP_TOKENS / MCP_READ_TOKENS or created in Settings;
* OAuth access tokens — for apps that sign in (Claude, ChatGPT, Open WebUI). fitsql is
  its own small authorization server: the owner approves each app on a consent page by
  typing the connection password, or after signing in when the web UI has a login. Apps introduce themselves with a client metadata
  document (CIMD) or register themselves (RFC 7591).

The MCP SDK ships authorization endpoints too, but they lack metadata documents, `iss`
on error redirects, variable loopback ports and hashed client secrets, all of which the
clients above need or benefit from. Only hashes of tokens, codes and secrets are stored.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Optional
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

import idna
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import InvalidRequestError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, RedirectResponse, Response

import config
import login
import mcp_cimd
import mcp_pages
from database import (McpToken, OAuthClient, OAuthGrant, OAuthToken, SessionLocal, get_config, get_db,
                      set_config)

log = logging.getLogger("fitsql.mcp.auth")

MCP_PATH = "/mcp"
READ, WRITE, OFFLINE = "fitsql:read", "fitsql:write", "offline_access"
MIN_SECRET_LENGTH = {"token": 16, "password": 10}
CODE_TTL = timedelta(minutes=5)
# A client that lost the answer to a refresh, or refreshed twice at once, retries with the
# old token. Within this window that works; later it means the token leaked.
REFRESH_GRACE = timedelta(seconds=120)
MAX_CLIENTS = 500                       # self-registered apps nobody approved yet
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _now() -> datetime:
    return datetime.utcnow()


def _hash(secret: str) -> str:
    """Tokens are 256 random bits, so a plain hash is enough (passwords use scrypt)."""
    return hashlib.sha256(secret.encode()).hexdigest()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


# ── Settings (environment first, then the database) ───────────────────────────
@dataclass(frozen=True)
class McpSettings:
    public_url: Optional[str]
    ui_url: Optional[str]
    public_ui: bool
    password_source: Optional[str]      # "environment" | "settings" | None
    problems: tuple = ()

    @property
    def public_host(self) -> Optional[str]:
        return urlsplit(self.public_url).hostname if self.public_url else None


def is_loopback(host: Optional[str]) -> bool:
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_lan(host: str) -> bool:
    """A name or address that only means something on the local network."""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".internal", ".home.arpa"))


def _is_ip(host: str) -> bool:
    try:
        return bool(ipaddress.ip_address(host))
    except ValueError:
        return False


def _origin_url(value: str, what: str) -> str:
    """`value` as scheme://host[:port], or a ValueError that says what is wrong with it."""
    value = value.strip()
    parts = urlsplit(value if "://" in value else f"https://{value}")
    try:
        host, port = parts.hostname, parts.port
    except ValueError:
        host = None
    if parts.scheme not in ("http", "https") or not host or parts.username or re.search(r"\s", value):
        raise ValueError(f"{what} must look like https://fitsql.example.com")
    if parts.path.rstrip("/") not in ("", MCP_PATH) or parts.query or parts.fragment:
        raise ValueError(f"{what} can't include a path — enter just the scheme and host")
    try:
        host = host.rstrip(".") if host.isascii() else idna.encode(host.rstrip("."), uts46=True).decode()  # as browsers send it
    except idna.IDNAError:
        raise ValueError(f"{what} isn't a valid host name")
    if port == {"http": 80, "https": 443}[parts.scheme]:
        port = None
    return f"{parts.scheme}://{f'[{host}]' if ':' in host else host}{f':{port}' if port else ''}"


def normalize_public_url(value: str) -> str:
    url = _origin_url(value, "The public address")
    if url.startswith("http://") and not is_loopback(urlsplit(url).hostname):
        raise ValueError("The public address must start with https:// — sign-in isn't allowed over plain http")
    return url


def _read_settings(db) -> McpSettings:
    problems, values = [], {}
    for key, env, normalize in (("public_url", config.MCP_PUBLIC_URL, normalize_public_url),
                                ("ui_url", config.MCP_UI_URL, lambda v: _origin_url(v, "The web UI address"))):
        raw = env or get_config(db, f"mcp_{key}")
        try:
            values[key] = normalize(raw) if raw else None
        except ValueError as e:
            values[key] = None
            problems.append(f"{'MCP_' + key.upper() if env else key}: {e}")
    source = "settings" if get_config(db, "mcp_password_hash") else None
    if config.MCP_PASSWORD:
        if len(config.MCP_PASSWORD) >= MIN_SECRET_LENGTH["password"]:
            source = "environment"
        else:
            problems.append(f"MCP_PASSWORD is ignored: it needs at least {MIN_SECRET_LENGTH['password']} characters")
    short = sum(len(t) < MIN_SECRET_LENGTH["token"] for t in config.MCP_TOKENS + config.MCP_READ_TOKENS)
    if short:
        problems.append(f"{short} token(s) in MCP_TOKENS / MCP_READ_TOKENS are ignored: "
                        f"they need at least {MIN_SECRET_LENGTH['token']} characters")
    public_ui = config.MCP_PUBLIC_UI
    if public_ui is None:
        public_ui = get_config(db, "mcp_public_ui") == "1"
    return McpSettings(values["public_url"], values["ui_url"], public_ui, source, tuple(problems))


_settings_cache = (0.0, None)


def settings(fresh=False) -> McpSettings:
    """Current settings; cached briefly because every request to the app consults them."""
    global _settings_cache
    at, value = _settings_cache
    if fresh or value is None or time.monotonic() - at > 5:
        db = SessionLocal()
        try:
            value = _read_settings(db)
        except Exception:
            if value is None:
                raise
            log.warning("could not refresh the MCP settings, keeping the current ones", exc_info=True)
        finally:
            db.close()
        _settings_cache = (time.monotonic(), value)
    return value


def issuer_for(request: Request) -> Optional[str]:
    """Base URL that sign-in runs under: the configured public address, or this machine's
    own loopback address. None = sign-in unavailable. Never taken from other Host headers,
    which a caller controls."""
    configured = settings().public_url
    if configured:
        return configured
    return _request_base(request) if is_loopback(request.url.hostname) else None


def _request_base(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}"


def links_base(request: Request) -> str:
    """Address of the web UI, for links in tool results. For apps on the internet that is only
    known when set: the public address serves no UI unless `public_ui` is on."""
    s = settings()
    return s.ui_url or (s.public_url if s.public_ui else None) or endpoint_base(request)


def endpoint_base(request: Request) -> str:
    """Address of this server for the person behind the caller. How the caller itself gets here
    may only work for it (a container name, say), so the web UI's address goes first."""
    s = settings()
    if s.public_url and request.url.hostname == s.public_host:
        return s.public_url
    return s.ui_url or _request_base(request)


def supported_scopes() -> list:
    return [READ] if config.MCP_READ_ONLY else [READ, WRITE]


# ── Credentials on /mcp ───────────────────────────────────────────────────────
@dataclass(frozen=True)
class Credential:
    key: str                    # stable id, for rate limiting and logs
    name: str
    scopes: frozenset
    row: Optional[tuple] = field(default=None, compare=False)     # (model, id) whose last use is tracked

    @property
    def can_write(self) -> bool:
        return WRITE in self.scopes


def _scopes(scope: str) -> frozenset:
    granted = set(scope.split())
    if WRITE in granted:
        granted.add(READ)
    return frozenset(granted & set(supported_scopes()))


def verify(token: str, resource: Optional[str]) -> Optional[Credential]:
    """The credential behind a bearer token, or None. `resource` is this server's canonical
    /mcp URL: tokens issued for another address are refused."""
    digest = _hash(token)
    for tokens, scope in ((config.MCP_TOKENS, WRITE), (config.MCP_READ_TOKENS, READ)):
        for i, t in enumerate(tokens, 1):
            if len(t) >= MIN_SECRET_LENGTH["token"] and hmac.compare_digest(_hash(t), digest):
                kind = "read-only " if scope == READ else ""
                return Credential(f"env:{scope}:{i}", f"{kind}environment token {i}", _scopes(scope))
    db = SessionLocal()
    try:
        t = db.query(McpToken).filter(McpToken.token_hash == digest).first()
        if t:
            if t.expires_at and t.expires_at <= _now():
                return None
            return Credential(f"token:{t.id}", t.name, _scopes(t.scope), (McpToken, t.id))
        row = (db.query(OAuthToken, OAuthGrant).join(OAuthGrant, OAuthGrant.id == OAuthToken.grant_id)
               .filter(OAuthToken.token_hash == digest, OAuthToken.kind == "access").first())
        if row is None or row[0].expires_at <= _now() or resource is None or row[1].resource != resource:
            return None
        return Credential(f"oauth:{row[1].id}", row[1].client_name, _scopes(row[0].scope), (OAuthGrant, row[1].id))
    finally:
        db.close()


_touched = {}
_toucher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-last-used")


def _touch(model, row_id):
    db = SessionLocal()
    try:
        db.query(model).filter(model.id == row_id).update({"last_used_at": _now()})
        db.commit()
    except Exception as e:                   # a busy database must not fail the request
        db.rollback()
        log.debug("last-used update skipped: %s", e)
    finally:
        db.close()


def note_use(cred: Credential):
    """Record that a token or connection was used: at most once a minute, off the request path."""
    if cred.row and time.monotonic() - _touched.get(cred.key, -60.0) >= 60:
        _touched[cred.key] = time.monotonic()
        _toucher.submit(_touch, *cred.row)


# ── Password ──────────────────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt$14$8$1${salt.hex()}${key.hex()}"


def _password_ok(db, password: str) -> bool:
    source = settings().password_source
    if source == "environment":
        return hmac.compare_digest(password.encode(), config.MCP_PASSWORD.encode())
    stored = get_config(db, "mcp_password_hash")
    if source is None or not stored:
        return False
    _, n, r, p, salt, key = stored.split("$")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** int(n), r=int(r), p=int(p))
    return hmac.compare_digest(actual, bytes.fromhex(key))


class Window:
    """At most `limit` events per `seconds`. Counted for the whole server, not per address:
    behind a proxy or tunnel every caller shares one."""

    def __init__(self, limit: int, seconds: float):
        self.limit, self.seconds = limit, seconds
        self._events, self._lock = deque(), threading.Lock()

    def _trim(self):
        while self._events and time.monotonic() - self._events[0] > self.seconds:
            self._events.popleft()

    def full(self) -> bool:
        with self._lock:
            self._trim()
            return len(self._events) >= self.limit

    def add(self) -> bool:
        """Count an event; False when the window is already full."""
        with self._lock:
            self._trim()
            if len(self._events) >= self.limit:
                return False
            self._events.append(time.monotonic())
            return True


_password_failures = Window(10, 300)
_registrations = Window(30, 60)
_password_lock = threading.Lock()


def _check_password(db, password: str) -> Optional[str]:
    """None when right, else the message to show. One check at a time, so parallel guesses
    can't slip past the limit."""
    with _password_lock:
        if _password_failures.full():
            return "Too many wrong passwords. Wait five minutes, then try again."
        if _password_ok(db, password):
            return None
        _password_failures.add()
        log.warning("MCP sign-in: wrong connection password")
        return "That's not the connection password."


# ── Clients ───────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Client:
    client_id: str
    name: str
    redirect_uris: tuple
    auth_method: str = "none"
    secret_hash: Optional[str] = None

    @property
    def document_host(self) -> Optional[str]:
        """Host vouching for this client (metadata documents only)."""
        return urlsplit(self.client_id).hostname if mcp_cimd.is_document_url(self.client_id) else None

    def allows_redirect(self, uri: str) -> bool:
        return any(_same_redirect(uri, r) for r in self.redirect_uris)


def _same_redirect(uri: str, registered: str) -> bool:
    if uri == registered:
        return True
    # Desktop and CLI apps listen on whatever port is free (RFC 8252 §7.3)
    try:
        a, b = urlsplit(uri), urlsplit(registered)
        a.port, b.port       # raises on nonsense ports
    except ValueError:
        return False
    return (a.scheme == b.scheme == "http" and is_loopback(a.hostname) and a.hostname == b.hostname
            and (a.path, a.query, a.fragment, a.username) == (b.path, b.query, b.fragment, b.username))


_UNSAFE_SCHEMES = {"javascript", "data", "vbscript", "file", "blob", "about", "filesystem", "view-source", "ftp"}


def redirect_uri_problem(uri) -> Optional[str]:
    """Why an app may not receive sign-in codes at `uri`, or None."""
    if not isinstance(uri, str) or not uri or len(uri) > 2000 or not uri.isascii() or re.search(r"[\s\x00-\x1f\\\"<>]", uri):
        return "is not a valid URI"
    try:
        p = urlsplit(uri)
        host, _ = p.hostname, p.port
    except ValueError:
        return "is not a valid URI"
    if p.fragment or "#" in uri:
        return "must not contain a fragment"
    if p.username is not None:
        return "must not contain credentials"
    if p.scheme == "https":
        return None if host else "needs a host"
    if p.scheme == "http":
        # Plain http is fine on this machine; on the LAN it is how Open WebUI usually runs
        return None if host and (is_loopback(host) or _is_lan(host)) else "must use https"
    if p.scheme in _UNSAFE_SCHEMES or not re.fullmatch(r"[a-z][a-z0-9+.-]+", p.scheme) or "://" not in uri:
        return "uses a scheme that isn't allowed"
    return None


def clean_name(name, fallback="Unnamed app") -> str:
    """An app-supplied name, safe to show: one line, no invisible or direction-changing characters."""
    text = "".join(c for c in str(name or "") if c.isprintable())
    return re.sub(r"\s+", " ", text).strip()[:80] or fallback


def _client_from_row(row: OAuthClient) -> Client:
    return Client(row.client_id, row.name, tuple(json.loads(row.redirect_uris)), row.auth_method, row.secret_hash)


def _client_from_document(doc: dict) -> Client:
    uris = [u for u in doc["redirect_uris"] if redirect_uri_problem(u) is None]
    if not uris:
        raise mcp_cimd.InvalidDocument("it lists no usable redirect address")
    methods = doc.get("token_endpoint_auth_methods_supported") or [doc.get("token_endpoint_auth_method", "none")]
    if "none" not in methods:
        raise mcp_cimd.InvalidDocument("it requires a client authentication method fitsql doesn't support")
    if "authorization_code" not in (doc.get("grant_types") or ["authorization_code"]):
        raise mcp_cimd.InvalidDocument("it doesn't use the authorization code flow")
    return Client(doc["client_id"], clean_name(doc["client_name"]), tuple(uris))


def _stored_client(db, client_id: str) -> Optional[Client]:
    row = db.get(OAuthClient, client_id)
    return _client_from_row(row) if row else None


def _authorizing_client(db, client_id: str) -> Optional[Client]:
    """The client asking for authorization: registered here, or read from its metadata document."""
    if not mcp_cimd.is_document_url(client_id):
        return _stored_client(db, client_id)
    try:
        return _client_from_document(mcp_cimd.get(client_id))
    except mcp_cimd.Unreachable:
        known = _stored_client(db, client_id)       # approved before: its site being down is no reason to refuse
        if known:
            return known
        raise


def _drop_stale_clients(db):
    """Forget self-registered apps nobody approved. Approved ones stay for good: one
    registration can serve many users (Open WebUI)."""
    pending = db.query(OAuthClient).filter(OAuthClient.approved_at.is_(None))
    pending.filter(OAuthClient.created_at < _now() - timedelta(days=30)).delete(synchronize_session=False)
    if pending.count() >= MAX_CLIENTS:
        pending.filter(OAuthClient.created_at < _now() - timedelta(hours=1)).delete(synchronize_session=False)
    db.commit()
    return pending.count() < MAX_CLIENTS


# ── OAuth endpoints ───────────────────────────────────────────────────────────
class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400, headers: Optional[dict] = None):
        super().__init__(description)
        self.error, self.description, self.status, self.headers = error, description, status, headers or {}

    def response(self):
        return JSONResponse({"error": self.error, "error_description": self.description}, self.status,
                            headers={**NO_STORE, **self.headers})


class PageError(Exception):
    """An authorization request that can't be answered by redirecting to the app."""

    def __init__(self, title: str, text: str, status: int = 400):
        super().__init__(text)
        self.title, self.text, self.status = title, text, status


def _params(pairs) -> dict:
    """Request parameters: repeats are an error, empty values count as missing (OAuth 2.1 §3.1)."""
    out = {}
    for k, v in pairs:
        if k in out:
            raise OAuthError("invalid_request", f"Parameter '{k}' is repeated")
        out[k] = v
    return {k: v for k, v in out.items() if v != ""}


async def _body(request: Request, limit=65536) -> bytes:
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise OAuthError("invalid_request", "Request body too large", 413)
    return data


async def _form(request: Request) -> dict:
    if not request.headers.get("content-type", "").lower().startswith("application/x-www-form-urlencoded"):
        raise OAuthError("invalid_request", "Send the parameters as application/x-www-form-urlencoded")
    try:
        return _params(parse_qsl((await _body(request)).decode(), keep_blank_values=True))
    except UnicodeDecodeError:
        raise OAuthError("invalid_request", "The body is not valid UTF-8")


def resource_url(issuer: str) -> str:
    return issuer + MCP_PATH


def _check_resource(given: Optional[str], issuer: str):
    """RFC 8707: a token request naming another server must not get a token for this one."""
    if given is None:
        return
    p = urlsplit(given)
    normal = f"{p.scheme.lower()}://{p.netloc.lower()}{p.path.rstrip('/')}"
    default_port = {"https": ":443", "http": ":80"}.get(p.scheme.lower(), "")
    if default_port and p.netloc.endswith(default_port):
        normal = normal.replace(default_port, "", 1)
    if normal != resource_url(issuer) or p.query or p.fragment:
        raise OAuthError("invalid_target", f"This server only issues tokens for {resource_url(issuer)}")


def authorization_server_metadata(request: Request):
    issuer = issuer_for(request)
    if not issuer:
        return JSONResponse({"error": "Sign-in needs a public https address — see Settings"}, 404, headers=NO_STORE)
    methods = ["client_secret_post", "client_secret_basic", "none"]      # clients may pick the first
    return JSONResponse({
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/token",
        "registration_endpoint": f"{issuer}/register",
        "revocation_endpoint": f"{issuer}/revoke",
        "scopes_supported": supported_scopes() + [OFFLINE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": methods,
        "revocation_endpoint_auth_methods_supported": methods,
        "code_challenge_methods_supported": ["S256"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }, headers=NO_STORE)


def protected_resource_metadata(request: Request):
    issuer = issuer_for(request)
    if not issuer:
        return JSONResponse({"error": "Sign-in needs a public https address — see Settings"}, 404, headers=NO_STORE)
    return JSONResponse({
        "resource": resource_url(issuer),
        "authorization_servers": [issuer],
        "scopes_supported": supported_scopes(),
        "bearer_methods_supported": ["header"],
        "resource_name": "fitsql",
    }, headers=NO_STORE)


def challenge(request: Request, bad_token: bool) -> str:
    """WWW-Authenticate for a 401: where a client finds out how to sign in."""
    parts = ['error="invalid_token"', 'error_description="The access token is invalid, expired or revoked"'] \
        if bad_token else []
    issuer = issuer_for(request)
    if issuer:
        parts += [f'scope="{" ".join(supported_scopes())}"',
                  f'resource_metadata="{issuer}/.well-known/oauth-protected-resource{MCP_PATH}"']
    return "Bearer " + ", ".join(parts or ['realm="fitsql"'])


async def register(request: Request):
    """Dynamic client registration (RFC 7591)."""
    try:
        if not issuer_for(request):
            raise OAuthError("access_denied", "Sign-in is not set up on this server", 403)
        try:
            meta = json.loads(await _body(request))
        except ValueError:
            meta = None
        if not isinstance(meta, dict):
            raise OAuthError("invalid_client_metadata", "Send the client metadata as a JSON object")
        if not _registrations.add():
            raise OAuthError("temporarily_unavailable", "Too many registrations, try again in a minute", 429,
                             {"Retry-After": "60"})
        return JSONResponse(await run_in_threadpool(_register, meta), 201, headers=NO_STORE)
    except OAuthError as e:
        log.info("client registration refused: %s", e)
        return e.response()


def _register(meta: dict) -> dict:
    uris = meta.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= 10:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must list 1 to 10 addresses")
    for uri in uris:
        problem = redirect_uri_problem(uri)
        if problem:
            raise OAuthError("invalid_redirect_uri", f"Redirect URI {problem}")
    method = meta.get("token_endpoint_auth_method") or "client_secret_basic"
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        raise OAuthError("invalid_client_metadata", "Unsupported token_endpoint_auth_method")
    # Grant types this server doesn't know are dropped, not refused: clients list extras
    grants = meta.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(grants, list) or "authorization_code" not in grants:
        raise OAuthError("invalid_client_metadata", "grant_types must include authorization_code")
    known = supported_scopes() + [OFFLINE]
    scope = [s for s in str(meta.get("scope") or "").split() if s in known] or known
    name = clean_name(meta.get("client_name"))
    client_id, secret = secrets.token_urlsafe(24), None if method == "none" else "fsk_" + secrets.token_urlsafe(32)

    db = SessionLocal()
    try:
        if not _drop_stale_clients(db):
            raise OAuthError("temporarily_unavailable", "Too many unapproved registrations, try again later", 429,
                             {"Retry-After": "3600"})
        db.add(OAuthClient(client_id=client_id, name=name, redirect_uris=json.dumps(uris), auth_method=method,
                           secret_hash=_hash(secret) if secret else None, created_at=_now()))
        db.commit()
    finally:
        db.close()
    log.info("registered client %r (%s), redirects to %s", name, method, [urlsplit(u).netloc for u in uris])
    out = {"client_id": client_id, "client_id_issued_at": int(time.time()), "client_name": name,
           "redirect_uris": uris, "token_endpoint_auth_method": method,
           "grant_types": [g for g in ("authorization_code", "refresh_token") if g in grants],
           "response_types": ["code"], "scope": " ".join(scope)}
    if secret:
        out |= {"client_secret": secret, "client_secret_expires_at": 0}
    return out


@dataclass(frozen=True)
class AuthRequest:
    client: Client
    redirect_uri: str
    issuer: str
    scopes: tuple = ()
    offline: bool = False
    params: dict = field(default_factory=dict)

    def redirect(self, status=303, **answer) -> Response:
        """Send the browser back to the app. `iss` (RFC 9207) goes on every answer."""
        p = urlsplit(self.redirect_uri)
        answer = {**answer, "state": self.params.get("state"), "iss": self.issuer}
        query = "&".join(filter(None, [p.query, urlencode({k: v for k, v in answer.items() if v is not None})]))
        return RedirectResponse(urlunsplit(p._replace(query=query)), status, headers=NO_STORE)


# What an authorization request consists of; the consent form posts it back unchanged and
# it is checked again from scratch, so there is no server-side state to guard or expire.
AUTH_PARAMS = ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "scope",
               "state", "resource")


def _auth_request(db, params: dict, request: Request):
    """(request, None), or (request, error) when the app should be told about a problem."""
    issuer = issuer_for(request)
    if not issuer:
        raise PageError("Sign-in isn't available here",
                        "Apps can only sign in when fitsql has a public https address. Set one in "
                        "Settings → AI assistants, or connect with an access token instead.", 503)
    if not settings().password_source and not login.enabled():
        raise PageError("One more step in fitsql",
                        "Set a connection password in Settings → AI assistants, then connect again from your app.",
                        503)
    client_id = params.get("client_id", "")
    try:
        client = _authorizing_client(db, client_id) if client_id else None
    except mcp_cimd.DocumentError as e:
        raise PageError("This app couldn't be identified",
                        f"fitsql couldn't use the description the app gave of itself ({client_id[:200]}): {e}",
                        503 if isinstance(e, mcp_cimd.Unreachable) else 400)
    if client is None:
        # Open WebUI looks for "invalid_client" and "client ID" here, and then registers again
        raise PageError("This app isn't registered",
                        "invalid_client: the client ID is unknown to this server. Remove the connection in the "
                        "app and add it again.")
    redirect_uri = params.get("redirect_uri")
    if redirect_uri is None and len(client.redirect_uris) == 1:
        redirect_uri = client.redirect_uris[0]
    if redirect_uri is None or not client.allows_redirect(redirect_uri) or redirect_uri_problem(redirect_uri):
        raise PageError("This app gave a wrong return address",
                        "The redirect_uri in this request isn't one the app registered, so fitsql won't send you "
                        "there. Remove the connection in the app and add it again.")

    known = supported_scopes() + [OFFLINE]
    asked = params.get("scope", "").split()
    scopes = [s for s in asked if s in known] if asked else known
    req = AuthRequest(client, redirect_uri, issuer, tuple(s for s in supported_scopes() if s in scopes),
                      OFFLINE in asked, {k: v for k, v in params.items() if k in AUTH_PARAMS})
    error = None
    if params.get("response_type") != "code":
        error = OAuthError("unsupported_response_type", "Only response_type=code is supported")
    elif params.get("code_challenge_method") != "S256" or \
            not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.get("code_challenge", "")):
        error = OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required")
    elif not req.scopes:
        error = OAuthError("invalid_scope", f"Ask for one of: {' '.join(supported_scopes())}")
    else:
        try:
            _check_resource(params.get("resource"), issuer)
        except OAuthError as e:
            error = e
    return req, error


def _page_error(e: PageError):
    return mcp_pages.message(e.title, e.text, e.status)


async def authorize(request: Request):
    """GET shows the consent page and changes nothing (Open WebUI probes it first);
    POST is the owner's answer."""
    try:
        if request.method == "GET":
            params = _params(request.query_params.multi_items())
            return await run_in_threadpool(_show_consent, params, request)
        params = await _form(request)
        return await run_in_threadpool(_answer_consent, params, request)
    except OAuthError as e:
        return _page_error(PageError("This request isn't valid", f"{e.description}.", e.status))
    except PageError as e:
        log.info("authorization request refused: %s", e)
        return _page_error(e)


def _show_consent(params: dict, request: Request, message: Optional[str] = None, access: str = "read"):
    db = SessionLocal()
    try:
        req, error = _auth_request(db, params, request)
        known = db.get(OAuthClient, req.client.client_id)
    finally:
        db.close()
    if error:
        # Anyone can register an app, so only approved ones get a redirect the owner didn't
        # click on. Otherwise a link to this server could lead anywhere.
        if known is None or known.approved_at is None:
            raise PageError("This request isn't valid", f"{req.client.name} sent a request fitsql can't accept: "
                                                        f"{error.description}.")
        return req.redirect(302, error=error.error, error_description=error.description)
    return mcp_pages.consent(
        client_name=req.client.name, document_host=req.client.document_host,
        redirect_host=redirect_host(req.redirect_uri), local=is_loopback(urlsplit(req.redirect_uri).hostname),
        can_write=WRITE in req.scopes, access=access, params=req.params, message=message,
        password_from_env=settings().password_source == "environment", owner=_owner(request, req.params))


def _owner(request: Request, params: dict) -> Optional[mcp_pages.Owner]:
    """Who is approving, when that takes a login instead of the connection password."""
    if not login.enabled():
        return None
    user = login.user(request)
    return mcp_pages.Owner(config.OIDC_NAME, login.login_path("/authorize?" + urlencode(params)),
                           user.name if user else None, user.form_token if user else None)


def _check_owner(db, params: dict, request: Request) -> Optional[str]:
    """None when the owner is the one approving, else the message to show."""
    if not login.enabled():
        return _check_password(db, params.get("password", ""))
    user = login.user(request)
    if user is None:
        return "Sign in to approve this app."
    if not hmac.compare_digest(params.get("form_token", "").encode(), user.form_token.encode()):
        return "This page is out of date. Check the details and press Connect again."
    return None


def redirect_host(uri: str) -> str:
    p = urlsplit(uri)
    return p.hostname if p.scheme in ("http", "https") else f"{p.scheme}://"


def _answer_consent(params: dict, request: Request):
    db = SessionLocal()
    try:
        req, error = _auth_request(db, params, request)
        if error:
            return req.redirect(error=error.error, error_description=error.description)
        if params.get("action") != "allow":
            return req.redirect(error="access_denied", error_description="The owner declined")
        access = "write" if params.get("access") == "write" and WRITE in req.scopes else "read"
        problem = _check_owner(db, params, request)
        if problem:
            page = _show_consent(params, request, problem, access)
            page.status_code = 403
            return page
        scope = " ".join([READ] + ([WRITE] if access == "write" else []) + ([OFFLINE] if req.offline else []))
        return req.redirect(code=_grant(db, req, scope))
    finally:
        db.close()


def _grant(db, req: AuthRequest, scope: str) -> str:
    """Record the approval and return its one-time code."""
    client = db.get(OAuthClient, req.client.client_id)
    if client is None:
        client = OAuthClient(client_id=req.client.client_id, auth_method="none", created_at=_now())
        db.add(client)
    if req.client.document_host:             # keep the approved copy: later token requests rely on it
        client.name, client.redirect_uris = req.client.name, json.dumps(req.client.redirect_uris)
    client.approved_at = client.approved_at or _now()
    grant = OAuthGrant(client_id=req.client.client_id, client_name=req.client.name, scope=scope,
                       redirect_host=redirect_host(req.redirect_uri), resource=resource_url(req.issuer),
                       created_at=_now())
    db.add(grant)
    db.flush()
    code = "fsc_" + secrets.token_urlsafe(32)
    db.add(OAuthToken(token_hash=_hash(code), kind="code", grant_id=grant.id, scope=scope,
                      expires_at=_now() + CODE_TTL, code_challenge=req.params["code_challenge"],
                      redirect_uri=req.params.get("redirect_uri")))
    db.commit()
    log.info("approved %r (%s) for %s", req.client.name, redirect_host(req.redirect_uri), scope)
    return code


def _authenticate_client(db, form: dict, authorization: Optional[str]) -> Client:
    client_id, secret = form.get("client_id"), form.get("client_secret")
    headers = {}
    if authorization and authorization.lower().startswith("basic "):
        headers = {"WWW-Authenticate": 'Basic realm="fitsql"'}
        try:
            user, _, password = base64.b64decode(authorization[6:], validate=True).decode().partition(":")
        except ValueError:
            raise OAuthError("invalid_client", "Malformed Authorization header", 401, headers)
        user, password = unquote_plus(user), unquote_plus(password)
        if secret or (client_id and client_id != user):
            raise OAuthError("invalid_request", "Authenticate the client in one way only")
        client_id, secret = user, password or None
    client = _stored_client(db, client_id) if client_id else None
    if client is None:
        raise OAuthError("invalid_client", "Unknown client ID", 401, headers)
    if client.secret_hash is None:
        ok = secret is None
    else:
        ok = secret is not None and hmac.compare_digest(_hash(secret), client.secret_hash)
    if not ok:
        raise OAuthError("invalid_client", "Client authentication failed", 401, headers)
    return client


def _revoke_grant(db, grant_id: int):
    db.query(OAuthToken).filter(OAuthToken.grant_id == grant_id).delete(synchronize_session=False)
    db.query(OAuthGrant).filter(OAuthGrant.id == grant_id).delete(synchronize_session=False)
    db.commit()


def _purge_expired(db):
    """Drop expired tokens, and connections with nothing left to use."""
    db.query(OAuthToken).filter(OAuthToken.expires_at < _now()).delete(synchronize_session=False)
    live = db.query(OAuthToken.grant_id)
    db.query(OAuthGrant).filter(OAuthGrant.id.notin_(live)).delete(synchronize_session=False)
    db.commit()


def _issue(db, grant: OAuthGrant, scope: str) -> dict:
    lifetime = timedelta(minutes=config.MCP_ACCESS_TOKEN_MINUTES)
    access, refresh = "fsa_" + secrets.token_urlsafe(32), "fsr_" + secrets.token_urlsafe(32)
    db.add_all([
        OAuthToken(token_hash=_hash(access), kind="access", grant_id=grant.id, scope=scope,
                   expires_at=_now() + lifetime),
        OAuthToken(token_hash=_hash(refresh), kind="refresh", grant_id=grant.id, scope=grant.scope,
                   expires_at=_now() + timedelta(days=config.MCP_REFRESH_TOKEN_DAYS))])
    db.commit()
    _purge_expired(db)
    return {"access_token": access, "token_type": "Bearer", "expires_in": int(lifetime.total_seconds()),
            "refresh_token": refresh, "scope": scope}


def _claim(db, token: OAuthToken) -> bool:
    """Mark a code or refresh token used; False when another request got there first."""
    n = (db.query(OAuthToken).filter(OAuthToken.token_hash == token.token_hash, OAuthToken.used_at.is_(None))
         .update({"used_at": _now()}, synchronize_session=False))
    db.commit()
    db.refresh(token)
    return n == 1


def _find(db, value: Optional[str], kind: str, client: Client):
    """(token, grant) for a live code or refresh token that belongs to `client`."""
    if not value:
        raise OAuthError("invalid_request", f"Missing {'code' if kind == 'code' else 'refresh_token'}")
    row = (db.query(OAuthToken, OAuthGrant).join(OAuthGrant, OAuthGrant.id == OAuthToken.grant_id)
           .filter(OAuthToken.token_hash == _hash(value), OAuthToken.kind == kind).first())
    if row is None or row[1].client_id != client.client_id or row[0].expires_at <= _now():
        raise OAuthError("invalid_grant", f"The {'authorization code' if kind == 'code' else 'refresh token'} is "
                                          "invalid, expired or revoked")
    return row


def _exchange_code(db, form: dict, client: Client, issuer: str) -> dict:
    code, grant = _find(db, form.get("code"), "code", client)
    # The redirect address was fixed at approval; clients that repeat it must repeat it exactly
    if form.get("redirect_uri") is not None and code.redirect_uri is not None \
            and form["redirect_uri"] != code.redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri doesn't match the authorization request")
    verifier = form.get("code_verifier", "")
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) or not hmac.compare_digest(digest, code.code_challenge):
        raise OAuthError("invalid_grant", "code_verifier doesn't match the authorization request")
    _check_resource(form.get("resource"), issuer)
    if grant.resource != resource_url(issuer):
        raise OAuthError("invalid_grant", "This server's address changed since the approval; connect again")
    if not _claim(db, code):
        # Someone who also holds the verifier used it already: assume the tokens leaked
        log.warning("authorization code of %r used twice; connection revoked", grant.client_name)
        _revoke_grant(db, grant.id)
        raise OAuthError("invalid_grant", "The authorization code was already used")
    return _issue(db, grant, grant.scope)


def _exchange_refresh(db, form: dict, client: Client, issuer: str) -> dict:
    token, grant = _find(db, form.get("refresh_token"), "refresh", client)
    _check_resource(form.get("resource"), issuer)
    if grant.resource != resource_url(issuer):
        raise OAuthError("invalid_grant", "This server's address changed since the approval; connect again")
    # Some apps ask for everything they registered for, though the owner allowed less: they get
    # what was allowed
    asked = form.get("scope", "").split() or grant.scope.split()
    scope = " ".join(s for s in grant.scope.split() if s in asked)
    if not _scopes(scope):
        raise OAuthError("invalid_scope", "A refresh can't add permissions")
    if not _claim(db, token) and _now() - token.used_at > REFRESH_GRACE:
        log.warning("old refresh token of %r used again; connection revoked", grant.client_name)
        _revoke_grant(db, grant.id)
        raise OAuthError("invalid_grant", "The refresh token was already used")
    return _issue(db, grant, scope)


async def token(request: Request):
    try:
        issuer = issuer_for(request)
        if not issuer:
            raise OAuthError("invalid_request", "Sign-in is not set up on this server")
        form = await _form(request)
        exchange = {"authorization_code": _exchange_code, "refresh_token": _exchange_refresh}.get(
            form.get("grant_type"))
        if exchange is None:
            raise OAuthError("unsupported_grant_type" if form.get("grant_type") else "invalid_request",
                             "grant_type must be authorization_code or refresh_token")

        def run():
            db = SessionLocal()
            try:
                return exchange(db, form, _authenticate_client(db, form, request.headers.get("authorization")), issuer)
            except InvalidRequestError:          # the connection was revoked while this ran
                raise OAuthError("invalid_grant", "The connection was revoked")
            finally:
                db.close()

        return JSONResponse(await run_in_threadpool(run), headers=NO_STORE)
    except OAuthError as e:
        log.info("token request refused: %s (%s)", e.error, e)
        return e.response()


async def revoke(request: Request):
    """RFC 7009. Revoking a refresh token ends the connection."""
    try:
        form = await _form(request)

        def run():
            db = SessionLocal()
            try:
                client = _authenticate_client(db, form, request.headers.get("authorization"))
                row = (db.query(OAuthToken, OAuthGrant).join(OAuthGrant, OAuthGrant.id == OAuthToken.grant_id)
                       .filter(OAuthToken.token_hash == _hash(form.get("token", ""))).first())
                if row and row[1].client_id == client.client_id:
                    if row[0].kind == "access":
                        db.delete(row[0])
                        db.commit()
                    else:
                        _revoke_grant(db, row[1].id)
            finally:
                db.close()

        await run_in_threadpool(run)
        return Response(status_code=200, headers=NO_STORE)
    except OAuthError as e:
        return e.response()


# (path, endpoint, methods) for the app to route. The names at the root are also where
# clients that can't find the metadata look.
ROUTES = [
    ("/.well-known/oauth-authorization-server", authorization_server_metadata, ["GET"]),
    (f"/.well-known/oauth-protected-resource{MCP_PATH}", protected_resource_metadata, ["GET"]),
    ("/.well-known/oauth-protected-resource", protected_resource_metadata, ["GET"]),
    ("/authorize", authorize, ["GET", "POST"]),
    ("/token", token, ["POST"]),
    ("/register", register, ["POST"]),
    ("/revoke", revoke, ["POST"]),
]


# ── Settings API (/api/mcp) ───────────────────────────────────────────────────
def same_site(request: Request):
    """Without a login, any web page the owner visits could create itself a token but for this."""
    if login.enabled():
        return                               # LoginGuard has checked the session and the origin
    origin = request.headers.get("origin")
    if origin is None and request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none"):
        return
    s = settings()
    scheme, host = urlsplit(origin or "").scheme, urlsplit(origin or "").hostname
    own = {urlsplit(s.ui_url).hostname if s.ui_url else None, s.public_host if s.public_ui else None}
    # Compared without the port: in development the UI runs on another one
    if not host or host not in own | {request.url.hostname}:
        raise HTTPException(403, "MCP settings can only be changed from fitsql's own web UI")
    # A site can point its own name at this server (DNS rebinding) and then looks like the UI.
    # It can't do that over https, with an IP address or with a name from the local network.
    if not (host in own or scheme == "https" or is_loopback(host) or _is_ip(host) or _is_lan(host)):
        raise HTTPException(403, f"To change these settings at http://{host}, set the environment variable "
                                 f"MCP_UI_URL to that address, or open fitsql by its IP address")


router = APIRouter(prefix="/api/mcp", dependencies=[Depends(same_site)], include_in_schema=False)


class SettingsBody(BaseModel):
    public_url: Optional[str] = None
    ui_url: Optional[str] = None
    public_ui: bool = False


class PasswordBody(BaseModel):
    password: Optional[str] = Field(None, max_length=200)       # null = remove


class TokenBody(BaseModel):
    name: str = Field(..., max_length=80)
    access: Literal["read", "write"] = "read"
    expires_days: Optional[int] = Field(None, ge=1, le=3650)


def _access(scope: str) -> str:
    return "write" if WRITE in scope.split() else "read"


@router.get("")
def status(request: Request, db=Depends(get_db)):
    s = settings(fresh=True)
    base = s.public_url or _request_base(request)
    env_tokens = [t for t in config.MCP_TOKENS + config.MCP_READ_TOKENS if len(t) >= MIN_SECRET_LENGTH["token"]]
    grants = db.query(OAuthGrant).order_by(OAuthGrant.created_at.desc())
    if s.public_url:                         # tokens for another address no longer work
        grants = grants.filter(OAuthGrant.resource == resource_url(s.public_url))
    live = {g for g, in db.query(OAuthToken.grant_id).filter(OAuthToken.kind != "code", OAuthToken.expires_at > _now())}
    return {
        "enabled": config.MCP_ENABLED,
        "read_only": config.MCP_READ_ONLY,
        "url": resource_url(base),
        "public_url": s.public_url, "ui_url": s.ui_url, "public_ui": s.public_ui,
        "from_env": [k for k, v in (("public_url", config.MCP_PUBLIC_URL), ("ui_url", config.MCP_UI_URL),
                                    ("public_ui", config.MCP_PUBLIC_UI)) if v is not None],
        "password": s.password_source,
        "login": config.OIDC_NAME if login.enabled() else None,     # approves apps instead of the password
        "sign_in_ready": bool((s.password_source or login.enabled()) and s.public_url),
        "problems": list(s.problems),
        "env_tokens": len(env_tokens),
        "tokens": [{"id": t.id, "name": t.name, "hint": t.hint, "access": _access(t.scope),
                    "created_at": _iso(t.created_at), "expires_at": _iso(t.expires_at),
                    "expired": bool(t.expires_at and t.expires_at <= _now()), "last_used_at": _iso(t.last_used_at)}
                   for t in db.query(McpToken).order_by(McpToken.created_at.desc()).all()],
        "connections": [{"id": g.id, "name": g.client_name, "host": g.redirect_host, "access": _access(g.scope),
                         "created_at": _iso(g.created_at), "last_used_at": _iso(g.last_used_at)}
                        for g in grants if g.id in live],
    }


@router.put("/settings")
def save_settings(body: SettingsBody, request: Request, db=Depends(get_db)):
    try:
        public_url = normalize_public_url(body.public_url) if (body.public_url or "").strip() else None
        ui_url = _origin_url(body.ui_url, "The web UI address") if (body.ui_url or "").strip() else None
    except ValueError as e:
        raise HTTPException(400, str(e))
    host = urlsplit(public_url).hostname if public_url else None
    if host and host == request.url.hostname and not body.public_ui and not is_loopback(host):
        raise HTTPException(409, "You're using the web UI at this address right now. Saving would lock you out of it, "
                                 "because only the assistant endpoints stay reachable there. If fitsql has a login or a "
                                 "sign-in page protects this address, turn on “Also serve the web UI here”; otherwise use another address.")
    before = settings(fresh=True).public_url
    # What the environment sets stays out of the database
    for key, value, env in (("public_url", public_url, config.MCP_PUBLIC_URL), ("ui_url", ui_url, config.MCP_UI_URL),
                            ("public_ui", "1" if body.public_ui else None, config.MCP_PUBLIC_UI)):
        if env is None:
            set_config(db, f"mcp_{key}", value)
    s = settings(fresh=True)
    if s.public_url != before:               # end the connections made at another address
        stale = db.query(OAuthGrant.id)
        stale = stale.filter(OAuthGrant.resource != resource_url(s.public_url)) if s.public_url else \
            stale.filter(OAuthGrant.resource == resource_url(before))
        for grant_id, in stale.all():
            _revoke_grant(db, grant_id)
    return {"ok": True, "public_url": s.public_url, "ui_url": s.ui_url, "public_ui": s.public_ui}


@router.put("/password")
def save_password(body: PasswordBody, db=Depends(get_db)):
    if settings(fresh=True).password_source == "environment":
        raise HTTPException(409, "The password is set by MCP_PASSWORD; change it there")
    password = (body.password or "").strip()
    if password and len(password) < MIN_SECRET_LENGTH["password"]:
        raise HTTPException(400, f"Use at least {MIN_SECRET_LENGTH['password']} characters")
    set_config(db, "mcp_password_hash", hash_password(password) if password else None)
    return {"ok": True, "password": settings(fresh=True).password_source}


@router.post("/tokens", status_code=201)
def create_token(body: TokenBody, db=Depends(get_db)):
    if body.access == "write" and config.MCP_READ_ONLY:
        raise HTTPException(400, "The MCP server is read-only (MCP_READ_ONLY)")
    value = "fsq_" + secrets.token_urlsafe(32)
    t = McpToken(name=clean_name(body.name, "Access token"), token_hash=_hash(value), hint=value[:8],
                 scope=f"{READ} {WRITE}" if body.access == "write" else READ, created_at=_now(),
                 expires_at=_now() + timedelta(days=body.expires_days) if body.expires_days else None)
    db.add(t)
    db.commit()
    log.info("created MCP token %r (%s)", t.name, body.access)
    # The only time the token itself is ever available
    return JSONResponse({"id": t.id, "name": t.name, "access": body.access, "token": value}, 201, headers=NO_STORE)


@router.delete("/tokens/{token_id}", status_code=204)
def delete_token(token_id: int, db=Depends(get_db)):
    if not db.query(McpToken).filter(McpToken.id == token_id).delete():
        raise HTTPException(404, "Token not found")
    db.commit()


@router.delete("/connections/{grant_id}", status_code=204)
def delete_connection(grant_id: int, db=Depends(get_db)):
    if not db.get(OAuthGrant, grant_id):
        raise HTTPException(404, "Connection not found")
    _revoke_grant(db, grant_id)
