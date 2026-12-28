"""
Sign-in to the web UI through an OpenID Connect provider such as Pocket ID (see LOGIN.md).

Off unless the OIDC_* variables are set; then everything that shows or changes the catalog
needs a session. Exceptions: /mcp takes its own tokens, and /api/v1 takes its own keys when
it has any. A wrong configuration locks the app instead of opening it.

This is the authorization code flow with PKCE, run by the server: the browser only ever
holds a random session cookie, of which the database keeps the hash.
"""
import base64
import hashlib
import hmac
import http.client
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote, quote_plus, urlencode, urlsplit

import jwt
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, RedirectResponse

import config
import mcp_auth          # it imports this module too; neither uses the other while loading
import mcp_pages
from database import LoginSession, SessionLocal

log = logging.getLogger("fitsql.login")

SIGN_IN_TTL = 600                        # seconds to finish signing in at the provider
CALLBACK = "/auth/callback"
METADATA_TTL = 3600
# Signatures only the provider can make. HS256 would accept anything signed with the client secret.
ALGORITHMS = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
NO_STORE = {"Cache-Control": "no-store"}


def enabled() -> bool:
    return bool(config.OIDC_ISSUER or config.OIDC_CLIENT_ID or config.OIDC_CLIENT_SECRET or config.OIDC_ALLOWED_GROUPS)


def problem() -> Optional[str]:
    """What is wrong with the configuration, if anything."""
    if not config.OIDC_ISSUER or not config.OIDC_CLIENT_ID:
        return "Both OIDC_ISSUER and OIDC_CLIENT_ID have to be set."
    try:
        p = urlsplit(config.OIDC_ISSUER)
        ok = p.hostname and (p.port or True) and (
            p.scheme == "https" or p.scheme == "http" and mcp_auth.is_loopback(p.hostname))
    except ValueError:
        ok = False
    if not ok:
        return "OIDC_ISSUER has to be the https address of the sign-in service."
    if config.APP_URL and not _app_url():
        return "APP_URL has to look like https://fitsql.example.com."
    return None


def _app_url() -> Optional[str]:
    try:
        return mcp_auth._origin_url(config.APP_URL, "APP_URL") if config.APP_URL else None
    except ValueError:
        return None


class LoginError(Exception):
    """Signing in failed; the message is safe to show."""


# ── The provider ──────────────────────────────────────────────────────────────
class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):       # following one could hand the client secret to another site
        return None


_opener = urllib.request.build_opener(_NoRedirects)
_calls = threading.BoundedSemaphore(8)   # a provider that hangs may hold this many of the app's worker threads


def _fetch(url: str, form: Optional[dict] = None, headers: Optional[dict] = None) -> dict:
    """The JSON object at `url`; with `form`, a POST."""
    request = urllib.request.Request(url, urlencode(form).encode() if form is not None else None,
                                     {"Accept": "application/json", "User-Agent": "fitsql", **(headers or {})})
    where = urlsplit(url).netloc
    if not _calls.acquire(blocking=False):
        raise LoginError("Too many sign-ins at the moment. Try again in a few seconds.")
    try:
        with _opener.open(request, timeout=10) as response:
            data = json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as e:
        detail = e.read(500).decode(errors="replace")
        log.warning("sign-in: %s answered %s: %s", url, e.code, detail)
        raise LoginError(f"{where} answered with an error ({e.code}). The fitsql log has the details.")
    except (OSError, ValueError, http.client.HTTPException) as e:       # includes TLS problems and answers that aren't JSON
        log.warning("sign-in: no usable answer from %s: %s", url, e)
        raise LoginError(f"fitsql couldn't get a usable answer from {where}. The fitsql log has the details.")
    finally:
        _calls.release()
    if not isinstance(data, dict):
        raise LoginError(f"{where} sent something unexpected.")
    return data


_metadata = (0.0, None)                  # (use until, value)
_outage = (0.0, None)                    # (don't ask again until, error)
_keys = (0.0, None)


def metadata() -> dict:
    """The provider's description of itself; the last one known when it can't be fetched."""
    global _metadata, _outage
    until, value = _metadata
    if value is not None and time.monotonic() < until:
        return value
    if time.monotonic() >= _outage[0]:
        try:
            value = _fetch_metadata()
            _metadata = (time.monotonic() + METADATA_TTL, value)
            return value
        except LoginError as e:
            _outage = (time.monotonic() + 10, str(e))
    if value is not None:
        return value
    raise LoginError(_outage[1])


def _fetch_metadata() -> dict:
    value = _fetch(config.OIDC_ISSUER.rstrip("/") + "/.well-known/openid-configuration")
    if str(value.get("issuer", "")).rstrip("/") != config.OIDC_ISSUER.rstrip("/"):
        raise LoginError(f"OIDC_ISSUER doesn't match the name the service gives itself, {value.get('issuer')}.")
    if not all(isinstance(value.get(k), str) for k in ("authorization_endpoint", "token_endpoint", "jwks_uri")):
        raise LoginError("The service's description of itself is incomplete.")
    return value


def _signing_key(kid: Optional[str]):
    """The provider's key with this id. Fetched again when unknown, because providers change keys."""
    global _keys
    for fresh in (False, True):
        at, keys = _keys
        if fresh or keys is None or time.monotonic() - at > METADATA_TTL:
            try:
                keys = list(jwt.PyJWKSet.from_dict(_fetch(metadata()["jwks_uri"])))
            except jwt.PyJWTError as e:
                raise LoginError(f"The service's signing keys can't be used: {e}")
            _keys = (time.monotonic(), keys)
        found = [k for k in keys if k.key_id == kid] if kid else keys if len(keys) == 1 else []
        if found:
            return found[0]
    raise LoginError("The sign-in was signed with an unknown key.")


def _claims(id_token, nonce: str) -> dict:
    """The verified contents of an ID token."""
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") not in ALGORITHMS:
            raise LoginError(f"The sign-in is signed with {header.get('alg')}, which fitsql doesn't accept. "
                             "Choose RS256 or ES256 in the sign-in service.")
        claims = jwt.decode(id_token, _signing_key(header.get("kid")).key, algorithms=[header["alg"]],
                            audience=config.OIDC_CLIENT_ID, issuer=metadata()["issuer"], leeway=60,
                            options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except (jwt.PyJWTError, TypeError, ValueError) as e:
        log.warning("sign-in: ID token refused: %s", e)
        raise LoginError("The answer from the sign-in service isn't valid. The fitsql log has the details.")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        raise LoginError("The answer from the sign-in service belongs to another sign-in.")
    if claims.get("azp", config.OIDC_CLIENT_ID) != config.OIDC_CLIENT_ID:
        raise LoginError("The answer from the sign-in service is for another app.")
    return claims


def _redeem(code: str, verifier: str, redirect_uri: str, nonce: str) -> dict:
    """Exchange the code for the user's claims."""
    meta = metadata()
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "code_verifier": verifier}
    headers = {}
    if config.OIDC_CLIENT_SECRET and "client_secret_basic" in (
            meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]):
        pair = f"{quote_plus(config.OIDC_CLIENT_ID)}:{quote_plus(config.OIDC_CLIENT_SECRET)}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form["client_id"] = config.OIDC_CLIENT_ID
        if config.OIDC_CLIENT_SECRET:
            form["client_secret"] = config.OIDC_CLIENT_SECRET
    tokens = _fetch(meta["token_endpoint"], form, headers)
    claims = _claims(tokens.get("id_token"), nonce)
    # Some services give the groups only here
    if config.OIDC_ALLOWED_GROUPS and "groups" not in claims and meta.get("userinfo_endpoint"):
        info = _fetch(meta["userinfo_endpoint"], headers={"Authorization": f"Bearer {tokens.get('access_token')}"})
        if info.get("sub") == claims["sub"]:
            claims["groups"] = info.get("groups")
    return claims


# ── Addresses ─────────────────────────────────────────────────────────────────
def _addresses() -> list:
    s = mcp_auth.settings()
    return [a for a in (_app_url(), s.ui_url, s.public_url) if a]


def base_url(request: Request) -> str:
    """This server's address as the browser sees it. A caller can fake these headers, but gains
    nothing: the provider only returns to the addresses registered with it."""
    hosts = [request.headers.get("host", ""), request.headers.get("x-forwarded-host", "").split(",")[0].strip()]
    for known in _addresses():
        if urlsplit(known).netloc in [h.lower() for h in hosts]:
            return known
    if _app_url():                           # behind a proxy that doesn't pass the host on
        return _app_url()
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return f"{'https' if forwarded == 'https' else request.url.scheme}://{request.url.netloc}"


def foreign(request: Request) -> bool:
    """Whether another website's page is behind this request. Cookies alone don't tell: browsers
    share them between all ports of a host, and send them along from sibling domains."""
    origin = request.headers.get("origin")
    if origin is not None:
        known = _addresses()
        return origin not in known and (
            base_url(request) in known or urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower())
    return request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")


def _followed_link(request: Request) -> bool:
    """Whether someone followed a link to a page from another site. /api isn't meant for that:
    some of its GET requests start downloads."""
    path = request.url.path
    return (request.method == "GET" and request.headers.get("sec-fetch-mode") == "navigate"
            and (path.startswith("/api/v1/") or not path.startswith("/api/")))


def _local_path(path: Optional[str]) -> str:
    """`path` if it leads to a page of this app, else the start page."""
    ok = (isinstance(path, str) and path and len(path) <= 2500 and path.isascii() and path.isprintable() and path[0] == "/"
          and path[1:2] != "/" and "\\" not in path and not path.startswith("/auth/"))
    return path if ok else "/"


def login_path(after: str) -> str:
    return "/auth/login?next=" + quote(after, safe="")


# ── Sessions ──────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class User:
    name: str
    expires_at: datetime
    form_token: str                      # proves that a form came from a page shown to this user


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _cookie(base: str, name: str) -> str:
    # Browsers let nobody else, such as a sibling domain, set a cookie with this prefix
    return f"__Host-fitsql_{name}" if base.startswith("https://") else f"fitsql_{name}"


def _set_cookie(response, base: str, name: str, value: str, max_age: int):
    response.set_cookie(_cookie(base, name), value, max_age=max_age, path="/", httponly=True, samesite="lax",
                        secure=base.startswith("https://"))


def _drop_cookie(response, base: str, name: str):
    response.delete_cookie(_cookie(base, name), path="/", secure=base.startswith("https://"), httponly=True,
                           samesite="lax")


def _provider() -> str:
    """Sessions end when fitsql is pointed at another provider or client."""
    return f"{(config.OIDC_ISSUER or '').rstrip('/')} {config.OIDC_CLIENT_ID}"


def _allowed(groups) -> bool:
    return not config.OIDC_ALLOWED_GROUPS or (
        isinstance(groups, list) and any(g in config.OIDC_ALLOWED_GROUPS for g in groups))


_cache = {}                              # hash -> (checked at, user); pages load hundreds of thumbnails


def user(request: Request) -> Optional[User]:
    """Who is signed in, or None. Reads the database, so not for the event loop."""
    token = request.cookies.get(_cookie(base_url(request), "session"))
    if not token or problem():
        return None
    digest = _hash(token)
    at, found = _cache.get(digest, (0.0, None))
    if found is None or time.monotonic() - at > 10:
        _cache.pop(digest, None)
        db = SessionLocal()
        try:
            row = db.get(LoginSession, digest)
            if row is None or row.provider != _provider() or not _allowed(json.loads(row.groups)):
                return None
            found = User(row.name, row.expires_at, _hash("form " + token))
        finally:
            db.close()
        if len(_cache) > 1000:
            _cache.clear()
        _cache[digest] = (time.monotonic(), found)
    return found if found.expires_at > datetime.utcnow() else None


def _start_session(claims: dict) -> str:
    token = secrets.token_urlsafe(32)
    name = next((str(claims[k]) for k in ("name", "preferred_username", "email") if claims.get(k)), str(claims["sub"]))
    now = datetime.utcnow()
    db = SessionLocal()
    try:
        db.query(LoginSession).filter(LoginSession.expires_at < now).delete(synchronize_session=False)
        db.add(LoginSession(token_hash=_hash(token), name=mcp_auth.clean_name(name, "Signed in"), subject=str(claims["sub"]),
                            groups=json.dumps(claims.get("groups")), provider=_provider(), created_at=now,
                            expires_at=now + timedelta(days=config.OIDC_SESSION_DAYS)))
        db.commit()
    finally:
        db.close()
    return token


def _end_session(request: Request):
    token = request.cookies.get(_cookie(base_url(request), "session"))
    if not token:
        return
    db = SessionLocal()
    try:
        db.query(LoginSession).filter(LoginSession.token_hash == _hash(token)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()
    _cache.pop(_hash(token), None)


# ── Pages ─────────────────────────────────────────────────────────────────────
router = APIRouter(prefix="/auth", include_in_schema=False)


def _failed(text: str, status: int = 400, after: str = "/"):
    return mcp_pages.message("You're not signed in", text, status, link=("Try again", login_path(after)))


@router.get("/me")
def me(request: Request):
    """What the web UI needs to know before it shows anything."""
    who = user(request) if enabled() else None
    return JSONResponse({"required": enabled(), "provider": config.OIDC_NAME, "user": {"name": who.name} if who else None},
                        headers=NO_STORE)


@router.get("/login")
def sign_in(request: Request, next: str = "/"):
    after = _local_path(next)
    if not enabled():
        return RedirectResponse(after, 303, headers=NO_STORE)
    if problem():
        return mcp_pages.message("Sign-in isn't set up correctly", problem(), 503)
    try:
        meta = metadata()
    except LoginError as e:
        return _failed(str(e), 502, after)
    base = base_url(request)
    # What the answer needs stays in the browser: a list kept here could be filled up by strangers
    p = {"state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32), "verifier": secrets.token_urlsafe(48),
         "after": after, "at": int(time.time())}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(p["verifier"].encode()).digest()).rstrip(b"=").decode()
    query = urlencode({"response_type": "code", "client_id": config.OIDC_CLIENT_ID, "redirect_uri": base + CALLBACK,
                       "scope": config.OIDC_SCOPES, "state": p["state"], "nonce": p["nonce"], "code_challenge": challenge,
                       "code_challenge_method": "S256"})
    url = meta["authorization_endpoint"]
    response = RedirectResponse(f"{url}{'&' if '?' in url else '?'}{query}", 303, headers=NO_STORE)
    _set_cookie(response, base, "signin", base64.urlsafe_b64encode(json.dumps(p).encode()).decode(), SIGN_IN_TTL)
    return response


def _started(request: Request, base: str, state: str) -> Optional[dict]:
    """The sign-in this browser started, if `state` belongs to it."""
    try:
        p = json.loads(base64.urlsafe_b64decode(request.cookies.get(_cookie(base, "signin"), "")))
        ok = hmac.compare_digest(p["state"].encode(), state.encode()) and 0 <= time.time() - p["at"] <= SIGN_IN_TTL
        return {**p, "after": _local_path(p["after"])} if ok else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


@router.get("/callback")
def callback(request: Request, state: str = "", code: str = "", error: str = "", error_description: str = "",
             iss: Optional[str] = None):
    if not enabled():
        return RedirectResponse("/", 303, headers=NO_STORE)
    base = base_url(request)
    p = _started(request, base, state)
    if p is None:
        return _failed("This sign-in took too long, was already used, or was started in another browser or at another "
                       f"address. Open fitsql at {base} and sign in there.")
    response = _finish(request, base, p, code, error, error_description, iss)
    _drop_cookie(response, base, "signin")
    return response


def _finish(request: Request, base: str, p: dict, code: str, error: str, error_description: str, iss: Optional[str]):
    try:
        meta = metadata()
        # RFC 9207: the answer has to come from the provider that was asked
        if iss != meta["issuer"] and (iss is not None or meta.get("authorization_response_iss_parameter_supported")):
            raise LoginError("The answer came from another sign-in service.")
        if error or not code:
            log.info("sign-in refused by the provider: %r %r", error, error_description)
            raise LoginError(f"{config.OIDC_NAME} didn't sign you in: {(error_description or error or 'no code')[:300]}")
        claims = _redeem(code, p["verifier"], base + CALLBACK, p["nonce"])
    except LoginError as e:
        return _failed(str(e), 400, p["after"])
    if not _allowed(claims.get("groups")):
        log.warning("sign-in: %r isn't in an allowed group", claims.get("preferred_username") or claims["sub"])
        return _failed("Your account isn't in a group that may use fitsql (OIDC_ALLOWED_GROUPS).", 403, p["after"])
    _end_session(request)
    token = _start_session(claims)
    log.info("signed in: %r", claims.get("preferred_username") or claims["sub"])
    response = RedirectResponse(p["after"], 303, headers=NO_STORE)
    _set_cookie(response, base, "session", token, config.OIDC_SESSION_DAYS * 86400)
    return response


@router.post("/logout")
def sign_out(request: Request):
    if foreign(request):
        raise HTTPException(403, "Requests from other websites aren't allowed")
    _end_session(request)
    response = JSONResponse({"ok": True}, headers=NO_STORE)
    base = base_url(request)
    _drop_cookie(response, base, "session")
    return response


# ── The guard ─────────────────────────────────────────────────────────────────
def _open(path: str) -> bool:
    """Paths that work without a session. Everything else needs one, including paths added later."""
    from mcp_server import public_path
    return (path in ("/", "/index.html", "/api/health")          # the UI itself holds no data
            or path.startswith(("/assets/", "/auth/"))
            or public_path(path)                                 # tokens, or the approval page's own check
            or bool(config.PUBLIC_API_KEYS) and path.startswith("/api/v1/"))      # keys


class LoginGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        response = await self._refuse(Request(scope)) if scope["type"] == "http" and enabled() \
            and not _open(scope["path"]) else None
        await (response or self.app)(scope, receive, send)

    async def _refuse(self, request: Request):
        if not await run_in_threadpool(user, request):
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(login_path(here), 303, headers=NO_STORE)
            return JSONResponse({"detail": "Sign in to continue"}, 401, headers=NO_STORE)
        # Browsers leave the Sec-Fetch headers out over plain http, but only EventSource asks for this type
        download = request.url.path.endswith("/download/stream") and "text/event-stream" not in request.headers.get("accept", "")
        if download or foreign(request) and not _followed_link(request):
            return JSONResponse({"detail": "Requests from other websites aren't allowed"}, 403, headers=NO_STORE)
        return None
