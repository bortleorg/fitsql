"""Login through an OpenID Connect provider, against a fake one that signs real tokens."""
import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, quote, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from conftest import READ, WRITE, rpc

ISSUER = "https://id.example.com"
UI = "https://fitsql.example.com"
PUBLIC = "https://fits.example.com"
KEYS = {kid: rsa.generate_private_key(public_exponent=65537, key_size=2048) for kid in ("one", "two")}
HTML = {"Accept": "text/html"}


class Provider:
    """Pocket ID, as far as fitsql can tell."""

    def __init__(self, app):
        self.app, self.kid, self.published = app, "one", ["one"]
        self.user = {"sub": "u1", "name": "Alex", "groups": ["astro"]}
        self.meta = {"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/authorize",
                     "token_endpoint": f"{ISSUER}/api/oidc/token", "userinfo_endpoint": f"{ISSUER}/api/oidc/userinfo",
                     "jwks_uri": f"{ISSUER}/.well-known/jwks.json", "authorization_response_iss_parameter_supported": True,
                     "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post", "none"]}
        self.codes, self.userinfo, self.token_calls = {}, None, []
        self.sign = lambda claims: jwt.encode(claims, KEYS[self.kid], "RS256", headers={"kid": self.kid})

    def fetch(self, url, form=None, headers=None):
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return self.meta
        if url == self.meta["jwks_uri"]:
            return {"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEYS[k].public_key())), "kid": k,
                              "alg": "RS256", "use": "sig"} for k in self.published]}
        if url == self.meta["userinfo_endpoint"]:
            return self.userinfo
        assert url == self.meta["token_endpoint"]
        self.token_calls.append((form, headers))
        asked = self.codes.pop(form["code"], None)
        digest = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        if not asked or asked["code_challenge"] != digest or asked["redirect_uri"] != form["redirect_uri"]:
            raise self.app.login.LoginError("invalid_grant")
        now = int(time.time())
        return {"access_token": "at", "token_type": "Bearer", "id_token": self.sign(
            {"iss": ISSUER, "aud": asked["client_id"], "iat": now, "exp": now + 3600, "nonce": asked["nonce"], **self.user})}

    def approve(self, location):
        """The user signs in at the provider: the address the browser comes back to."""
        asked = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        assert location.startswith(f"{ISSUER}/authorize?") and asked["response_type"] == "code"
        assert asked["code_challenge_method"] == "S256" and "openid" in asked["scope"]
        code = f"code{len(self.token_calls)}-{asked['state'][:5]}"
        self.codes[code] = asked
        return f"{asked['redirect_uri']}?code={code}&state={asked['state']}&iss={quote(ISSUER)}"


@pytest.fixture
def oidc(app):
    c = app.config
    c.OIDC_ISSUER, c.OIDC_CLIENT_ID, c.OIDC_CLIENT_SECRET, c.OIDC_NAME = ISSUER, "fitsql", "s3cret/+", "Pocket ID"
    c.APP_URL = c.MCP_UI_URL = UI
    p = Provider(app)
    app.monkeypatch.setattr(app.login, "_fetch", p.fetch)
    p.app = app
    return p


@pytest.fixture
def web(app, oidc):
    with TestClient(app.main.app, base_url=UI, follow_redirects=False) as c:
        yield c


def sign_in(web, oidc, after="/"):
    r = web.get(f"/auth/login?next={quote(after, safe='')}")
    assert r.status_code == 303
    return web.get(oidc.approve(r.headers["location"]))


# ── Without configuration ─────────────────────────────────────────────────────
def test_off_by_default(client):
    assert client.get("/auth/me").json() == {"required": False, "provider": "single sign-on", "user": None}
    assert client.get("/api/stats").status_code == 200
    assert client.get("/auth/login").headers["location"] == "/"
    assert client.get("/auth/callback?code=x&state=y").headers["location"] == "/"


@pytest.mark.parametrize("settings", [{"OIDC_ISSUER": ISSUER}, {"OIDC_CLIENT_ID": "x"}, {"OIDC_CLIENT_SECRET": "x"},
                                      {"OIDC_ALLOWED_GROUPS": ["x"]},
                                      {"OIDC_ISSUER": "http://id.example.com", "OIDC_CLIENT_ID": "x"},
                                      {"OIDC_ISSUER": "id.example.com", "OIDC_CLIENT_ID": "x"},
                                      {"OIDC_ISSUER": "https://[bad", "OIDC_CLIENT_ID": "x"},
                                      {"OIDC_ISSUER": "http://127.0.0.1:84x4", "OIDC_CLIENT_ID": "x"}])
def test_a_wrong_configuration_locks_the_app(app, client, settings):
    for k, v in settings.items():
        setattr(app.config, k, v)
    assert client.get("/api/stats").status_code == 401
    r = client.get("/auth/login")
    assert r.status_code == 503 and "OIDC_ISSUER" in r.text


# ── What needs a session ──────────────────────────────────────────────────────
def test_every_route_needs_a_session(app, web):
    """All routes of the app, so that one added later can't be forgotten."""
    open_ones = {"/api/health", "/auth/me", "/auth/login", "/auth/callback", "/auth/logout", "/mcp", "/mcp/", "/authorize",
                 "/token", "/register", "/revoke"}
    seen = 0

    def walk(routes, prefix=""):
        for r in routes:
            inner = getattr(r, "original_router", None) or getattr(r, "router", None)
            if inner is not None and not hasattr(r, "path"):
                yield from walk(inner.routes, prefix)
            elif hasattr(r, "path"):
                yield prefix + r.path, sorted(getattr(r, "methods", None) or ["GET"])
    for path, methods in walk(app.main.app.routes):
        if path in open_ones or path.startswith(("/.well-known/", "/mcp/exports/")) or path in ("", "/"):
            continue
        seen += 1
        for m in methods:
            url = re.sub(r"\{[^}]+\}", "1", path)
            assert web.request(m, url).status_code == 401, (m, path)
    assert seen > 50
    for path in ("/api/mcp", "/api/v1/frames", "/api/v1/docs", "/thumbnails/x.jpg", "/openapi.json", "/docs", "/anything"):
        assert web.get(path).status_code == 401, path
    assert web.get("/").text == "<html>UI</html>" and web.get("/api/health").json() == {"ok": True}


def test_signing_in_and_out(app, web, oidc):
    assert web.get("/auth/me").json() == {"required": True, "provider": "Pocket ID", "user": None}
    r = sign_in(web, oidc, "/#/settings")
    assert r.status_code == 303 and r.headers["location"] == "/#/settings"
    cookie = next(h for h in r.headers.get_list("set-cookie") if "session" in h)
    assert cookie.startswith("__Host-fitsql_session=")
    assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=604800"))
    form, headers = oidc.token_calls[0]
    assert "client_secret" not in form
    assert base64.b64decode(headers["Authorization"][6:]) == b"fitsql:s3cret%2F%2B"
    assert web.get("/auth/me").json()["user"] == {"name": "Alex"}
    assert web.get("/api/stats").status_code == 200 and web.get("/api/v1/frames").status_code == 200
    assert web.post("/api/mcp/tokens", json={"name": "x"}, headers={"Origin": UI}).status_code == 201
    stolen = web.cookies["__Host-fitsql_session"]
    db = app.database.SessionLocal()
    assert stolen not in str([vars(s) for s in db.query(app.database.LoginSession)])        # only its hash is stored
    db.close()
    assert web.post("/auth/logout", headers={"Origin": UI}).status_code == 200
    web.cookies.set("__Host-fitsql_session", stolen, domain="fitsql.example.com")
    assert web.get("/api/stats").status_code == 401                                          # it ended on the server too


def test_opening_a_page_leads_to_the_sign_in(web, oidc):
    r = web.get("/api/v1/docs?x=1", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/auth/login?next=%2Fapi%2Fv1%2Fdocs%3Fx%3D1"
    r = web.get(oidc.approve(web.get(r.headers["location"]).headers["location"]))
    assert r.headers["location"] == "/api/v1/docs?x=1" and web.get("/api/v1/docs", headers=HTML).status_code == 200


def test_keys_and_tokens_still_work(app, web):
    assert rpc(web, "tools/list", headers=READ).status_code == 200
    assert web.get("/mcp").status_code == 401 and web.get("/.well-known/oauth-protected-resource").status_code != 401
    app.config.PUBLIC_API_KEYS = ["key"]
    assert web.get("/api/v1/frames").status_code == 401
    assert web.get("/api/v1/frames", headers={"X-API-Key": "key"}).status_code == 200
    assert web.get("/api/stats", headers={"X-API-Key": "key"}).status_code == 401
    assert web.get("/api/stats", headers=WRITE).status_code == 401


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": f"{UI}:8443"},
                                     {"Origin": UI.replace("https", "http")},
                                     {"Origin": "https://other.example.com"}, {"Sec-Fetch-Site": "cross-site"},
                                     {"Sec-Fetch-Site": "same-site"}])
def test_other_sites_cant_use_the_session(web, oidc, headers):
    sign_in(web, oidc)
    for method, path in (("POST", "/api/reset"), ("GET", "/api/stats"), ("POST", "/auth/logout")):
        r = web.request(method, path, headers=headers)
        assert r.status_code == 403 and "access-control-allow-credentials" not in r.headers
    assert web.get("/api/stats", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_links_from_other_sites(app, web, oidc):
    """They may open pages, but not start the solver downloads, which are GET requests too."""
    import astap_db
    started = []
    app.monkeypatch.setattr(astap_db, "download_stream", lambda *a: started.append(a) or iter([{"type": "done"}]))
    sign_in(web, oidc)
    link = {**HTML, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    assert web.get("/api/v1/docs", headers=link).status_code == 200
    for path in ("/api/astap/download/stream?db=d50&url=http://evil.example/x.zip", "/api/seiza/download/stream"):
        assert web.get(path, headers=link).status_code == 403
        assert web.get(path, headers=HTML).status_code == 403              # plain http: no Sec-Fetch headers
    assert not started
    own = {"Accept": "text/event-stream", "Sec-Fetch-Site": "same-origin"}                 # what the Settings page sends
    assert web.get("/api/astap/download/stream?db=d50", headers=own).status_code == 200 and len(started) == 1


def test_sessions_end(app, web, oidc):
    app.config.OIDC_ALLOWED_GROUPS = ["astro"]
    sign_in(web, oidc)
    ok = lambda: app.login._cache.clear() or web.get("/api/stats").status_code == 200      # noqa: E731
    assert ok()
    for name, other in (("OIDC_ALLOWED_GROUPS", ["admins"]), ("OIDC_CLIENT_ID", "other"), ("OIDC_ISSUER", "https://b.example")):
        before = getattr(app.config, name)
        setattr(app.config, name, other)
        assert not ok(), name
        setattr(app.config, name, before)
    assert ok()
    db = app.database.SessionLocal()
    db.query(app.database.LoginSession).update({"expires_at": app.auth._now()})
    db.commit()
    db.close()
    assert not ok()


# ── Addresses ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("base,headers,expected", [
    (UI, {}, UI),
    ("http://nas:8000", {"Host": "fitsql.example.com"}, UI),                              # behind a TLS proxy
    ("http://nas:8000", {"X-Forwarded-Host": "fitsql.example.com"}, UI),                  # one that changes Host
    ("http://nas:8000", {}, UI),                                                          # and doesn't say so
    (PUBLIC, {}, PUBLIC)])
def test_callback_address(app, oidc, base, headers, expected):
    app.config.MCP_UI_URL, app.config.MCP_PUBLIC_URL = "http://192.168.1.5:8400", PUBLIC
    with TestClient(app.main.app, base_url=base, follow_redirects=False) as c:
        q = parse_qs(urlsplit(c.get("/auth/login", headers=headers).headers["location"]).query)
        assert q["redirect_uri"] == [f"{expected}/auth/callback"]


@pytest.mark.parametrize("base,headers,expected", [
    ("http://nas:8000", {"Host": "other.example", "X-Forwarded-Proto": "https"}, "https://other.example"),
    ("http://localhost:8000", {}, "http://localhost:8000")])
def test_callback_address_without_app_url(app, oidc, base, headers, expected):
    app.config.APP_URL = app.config.MCP_UI_URL = None
    with TestClient(app.main.app, base_url=base, follow_redirects=False) as c:
        q = parse_qs(urlsplit(c.get("/auth/login", headers=headers).headers["location"]).query)
        assert q["redirect_uri"] == [f"{expected}/auth/callback"]


@pytest.mark.parametrize("after", ["https://evil.example", "//evil.example", "/\\evil.example", "evil", "", "/a\r\nX: y",
                                   "/auth/login", "/" + "x" * 9000, "/ü"])
def test_only_returns_to_its_own_pages(web, oidc, after):
    assert sign_in(web, oidc, after).headers["location"] == "/"


# ── Answers that must not sign anyone in ──────────────────────────────────────
def refused(web, r, text=""):
    assert r.status_code in (400, 403, 502) and text in r.text, r.text
    assert not any("session" in h for h in r.headers.get_list("set-cookie"))
    assert web.get("/api/stats").status_code == 401


def test_answers_are_tied_to_the_browser_and_used_once(app, web, oidc):
    back = oidc.approve(web.get("/auth/login").headers["location"])
    with TestClient(app.main.app, base_url=UI, follow_redirects=False) as other:
        refused(other, other.get(back), "another browser")              # an attacker's link signs nobody in
    assert web.get(back).status_code == 303
    web.cookies.delete("__Host-fitsql_session")
    refused(web, web.get(back), "already used")
    refused(web, web.get("/auth/callback?code=x&state=made-up"))
    web.cookies.set("__Host-fitsql_signin", "nonsense", domain="fitsql.example.com")
    refused(web, web.get("/auth/callback?code=x&state=y"))
    web.cookies.clear()
    back = oidc.approve(web.get("/auth/login").headers["location"])
    app.monkeypatch.setattr(app.login, "SIGN_IN_TTL", -1)
    refused(web, web.get(back), "too long")


def test_strangers_cant_push_out_a_sign_in(app, web, oidc):
    back = oidc.approve(web.get("/auth/login").headers["location"])
    with TestClient(app.main.app, base_url=UI, follow_redirects=False) as other:
        for _ in range(50):
            other.get("/auth/login")
    assert web.get(back).status_code == 303


def test_a_provider_outage(app, web, oidc):
    """It is asked again now and then, not for every visitor, and the last known description stays in use."""
    asked, fetch = [], oidc.fetch

    def down(url, *a, **k):
        asked.append(url)
        raise app.login.LoginError("down")
    app.monkeypatch.setattr(app.login, "_fetch", down)
    for _ in range(5):
        refused(web, web.get("/auth/login"), "down")
    assert len(asked) == 1
    app.login._outage = (0.0, None)
    app.monkeypatch.setattr(app.login, "_fetch", fetch)
    assert web.get("/auth/login").status_code == 303
    app.login._metadata = (0.0, app.login._metadata[1])
    app.monkeypatch.setattr(app.login, "_fetch", down)
    assert web.get("/auth/login").status_code == 303 and len(asked) == 2


def test_a_hanging_provider_holds_few_threads(app, oidc):
    app.monkeypatch.undo()
    for _ in range(8):
        app.login._calls.acquire()
    with pytest.raises(app.login.LoginError, match="Too many"):
        app.login._fetch("http://127.0.0.1:9/")


def test_the_answer_has_to_come_from_the_provider(web, oidc):
    back = oidc.approve(web.get("/auth/login").headers["location"])
    refused(web, web.get(back.replace(quote(ISSUER), "https://evil.example")), "another sign-in service")
    back = oidc.approve(web.get("/auth/login").headers["location"])
    refused(web, web.get(back.split("&iss=")[0]), "another sign-in service")


def test_a_refusal_is_shown(web, oidc):
    state = parse_qs(urlsplit(web.get("/auth/login").headers["location"]).query)["state"][0]
    r = web.get(f"/auth/callback?state={state}&error=access_denied&error_description=<b>no&iss={quote(ISSUER)}")
    refused(web, r, "&lt;b&gt;no")


def forged(**changes):
    return lambda p: lambda claims: jwt.encode({**claims, **changes}, KEYS["one"], "RS256", headers={"kid": "one"})


@pytest.mark.parametrize("signer", [
    forged(aud="other"), forged(iss="https://evil.example"), forged(nonce="other"), forged(exp=int(time.time()) - 120),
    forged(azp="other"), forged(aud=["fitsql", "other"], azp="other"),
    lambda p: lambda claims: jwt.encode({k: v for k, v in claims.items() if k != "nonce"}, KEYS["one"], "RS256", headers={"kid": "one"}),
    lambda p: lambda claims: jwt.encode({k: v for k, v in claims.items() if k != "exp"}, KEYS["one"], "RS256", headers={"kid": "one"}),
    lambda p: lambda claims: jwt.encode(claims, KEYS["two"], "RS256", headers={"kid": "one"}),       # signed by someone else
    lambda p: lambda claims: jwt.encode(claims, KEYS["two"], "RS256", headers={"kid": "two"}),       # unknown key
    lambda p: lambda claims: jwt.encode(claims, None, "none"),
    lambda p: lambda claims: jwt.encode(claims, "s3cret/+" * 8, "HS256", headers={"kid": "one"}),
    lambda p: lambda claims: "nonsense", lambda p: lambda claims: None])
def test_bad_tokens_are_refused(web, oidc, signer):
    oidc.sign = signer(oidc)
    refused(web, sign_in(web, oidc))


def test_new_signing_keys_are_picked_up(web, oidc):
    sign_in(web, oidc)
    web.cookies.delete("__Host-fitsql_session")
    oidc.kid, oidc.published = "two", ["two"]
    assert sign_in(web, oidc).status_code == 303 and web.get("/api/stats").status_code == 200


def test_groups(app, web, oidc):
    app.config.OIDC_ALLOWED_GROUPS = ["admins", "astro"]
    oidc.user["groups"] = ["guests"]
    refused(web, sign_in(web, oidc), "group")
    del oidc.user["groups"]
    oidc.userinfo = {"sub": "someone else", "groups": ["astro"]}
    refused(web, sign_in(web, oidc), "group")
    oidc.userinfo = {"sub": "u1", "groups": "astro"}                    # not a list
    refused(web, sign_in(web, oidc), "group")
    oidc.userinfo = {"sub": "u1", "groups": ["astro"]}
    assert sign_in(web, oidc).status_code == 303


def test_a_provider_with_another_name_is_refused(web, oidc):
    oidc.meta = {**oidc.meta, "issuer": "https://other.example"}
    refused(web, web.get("/auth/login"), "https://other.example")


def test_public_clients_and_secret_in_the_form(app, web, oidc):
    oidc.meta["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
    sign_in(web, oidc)
    app.config.OIDC_CLIENT_SECRET = None
    sign_in(web, oidc)
    (a, ha), (b, hb) = oidc.token_calls
    assert a["client_secret"] == "s3cret/+" and not ha and "client_secret" not in b and b["client_id"] == "fitsql" and not hb


def test_an_unreachable_provider(app, web, oidc):
    app.monkeypatch.undo()
    app.config.OIDC_ISSUER = "http://127.0.0.1:9"
    refused(web, web.get("/auth/login"), "usable answer")


# ── Approving assistants ──────────────────────────────────────────────────────
@pytest.fixture
def approval(app, oidc):
    app.config.MCP_PUBLIC_URL = PUBLIC
    with TestClient(app.main.app, base_url=PUBLIC, follow_redirects=False) as c:
        reg = c.post("/register", json={"client_name": "Claude", "redirect_uris": ["https://claude.ai/cb"],
                                        "token_endpoint_auth_method": "none"}).json()
        verifier = "v" * 43
        c.params_ = {"client_id": reg["client_id"], "redirect_uri": "https://claude.ai/cb", "response_type": "code",
                     "code_challenge_method": "S256", "state": "a b&c", "code_challenge": base64.urlsafe_b64encode(
                         hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()}
        c.verifier = verifier
        yield c


def test_approving_an_app_takes_a_login(app, approval, oidc):
    c = approval
    page = c.get("/authorize", params=c.params_)
    assert page.status_code == 200 and "Sign in with Pocket ID" in page.text and 'name="password"' not in page.text
    r = c.post("/authorize", data={**c.params_, "action": "allow", "password": ""})
    assert r.status_code == 403 and "Sign in to approve" in r.text
    link = re.search(r'class="go" href="([^"]+)"', page.text).group(1).replace("&amp;", "&")
    back = c.get(oidc.approve(c.get(link).headers["location"]))         # the public address has its own callback
    assert back.headers["location"].startswith("/authorize?")
    page = c.get(back.headers["location"])
    assert "Signed in as <b>Alex</b>" in page.text
    form = {**c.params_, "action": "allow", "access": "write"}
    for bad in ({}, {"form_token": "wrong"}, {"form_token": "ü"}):      # another site could have sent the form
        assert c.post("/authorize", data={**form, **bad}).status_code == 403
    token = re.search(r'name="form_token" value="([^"]+)"', page.text).group(1)
    r = c.post("/authorize", data={**form, "form_token": token})
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.status_code == 303 and q["state"] == ["a b&c"]
    tokens = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "client_id": c.params_["client_id"],
                                    "redirect_uri": "https://claude.ai/cb", "code_verifier": c.verifier}).json()
    assert rpc(c, "tools/list", headers={"Authorization": f"Bearer {tokens['access_token']}"}).status_code == 200


def test_the_password_doesnt_replace_the_login(app, approval):
    app.config.MCP_PASSWORD = "a long password"
    r = approval.post("/authorize", data={**approval.params_, "action": "allow", "password": "a long password"})
    assert r.status_code == 403
    r = approval.post("/authorize", data={**approval.params_, "action": "deny"})
    assert "error=access_denied" in r.headers["location"]


def test_the_public_address_stays_closed(app, approval, oidc):
    sign_in(approval, oidc)
    for path in ("/", "/api/stats", "/api/mcp"):
        assert approval.get(path).status_code == 404
    app.config.MCP_PUBLIC_UI = True
    app.auth.settings(fresh=True)
    assert approval.get("/api/stats").status_code == 200
    s = approval.get("/api/mcp").json()
    assert s["login"] == "Pocket ID" and s["sign_in_ready"] is True and s["password"] is None
    approval.cookies.clear()
    assert approval.get("/api/stats").status_code == 401
