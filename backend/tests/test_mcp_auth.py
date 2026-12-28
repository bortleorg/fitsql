"""Tokens, sign-in (OAuth), the /mcp endpoint's own rules and the Settings API."""
import base64
import hashlib
import json
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import READ, WRITE, rpc

BASE = "http://localhost:8000"
PASSWORD = "correct horse battery"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
CALLBACK = "https://claude.ai/api/mcp/auth_callback"

# The documents these apps publish (December 2026)
CLAUDE = {"client_id": "https://claude.ai/oauth/mcp-oauth-client-metadata", "client_name": "Claude",
          "redirect_uris": [CALLBACK], "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
          "token_endpoint_auth_method": "none"}
CLAUDE_CODE = {"client_id": "https://claude.ai/oauth/claude-code-client-metadata", "client_name": "Claude Code",
               "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
               "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
               "token_endpoint_auth_method": "none"}
CHATGPT = {"client_id": "https://chatgpt.com/oauth/client.json", "client_name": "ChatGPT",
           "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
           "token_endpoint_auth_method": "private_key_jwt",
           "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"], "jwks_uri": "https://chatgpt.com/jwks"}


@pytest.fixture
def signin(client):
    assert client.put("/api/mcp/password", json={"password": PASSWORD}).status_code == 200
    return client


def register(client, **meta):
    r = client.post("/register", json={"client_name": "Test app", "redirect_uris": [CALLBACK], **meta})
    assert r.status_code == 201, r.text
    return r.json()


def auth_params(client_id, **over):
    p = {"client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code", "code_challenge": CHALLENGE,
         "code_challenge_method": "S256", "state": "s t/a?te&", "resource": f"{BASE}/mcp",
         "scope": "fitsql:read fitsql:write offline_access", **over}
    return {k: v for k, v in p.items() if v is not None}


def approve(client, params, access="write", password=PASSWORD, action="allow"):
    return client.post("/authorize", data={**params, "access": access, "password": password, "action": action})


def answer(response):
    assert response.status_code in (302, 303), response.text
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def connect(client, reg=None, access="write", **over):
    reg = reg or register(client)
    code = answer(approve(client, auth_params(reg["client_id"], **over), access))["code"]
    r = exchange(client, reg, code, redirect_uri=over.get("redirect_uri", CALLBACK))
    assert r.status_code == 200, r.text
    return reg, r.json()


def exchange(client, reg, code, **over):
    form = {"grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER, "redirect_uri": CALLBACK,
            "client_id": reg["client_id"], "client_secret": reg.get("client_secret"), "resource": f"{BASE}/mcp", **over}
    return client.post("/token", data={k: v for k, v in form.items() if v is not None})


def refresh(client, reg, token, **over):
    form = {"grant_type": "refresh_token", "refresh_token": token, "client_id": reg["client_id"],
            "client_secret": reg.get("client_secret"), **over}
    return client.post("/token", data={k: v for k, v in form.items() if v is not None})


def bearer(tokens):
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def works(client, headers):
    return rpc(client, "tools/list", headers=headers).status_code == 200


# ── The endpoint ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_no_token_no_entry(client, path):
    # What Open WebUI sends to find out about sign-in: no Accept, no version, empty params
    r = client.post(path, json={"jsonrpc": "2.0", "method": "initialize", "params": {}, "id": 1})
    assert r.status_code == 401 and "content-length" not in r.headers
    www = r.headers["www-authenticate"]
    assert www.startswith("Bearer ") and "error=" not in www
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in www
    assert 'scope="fitsql:read fitsql:write"' in www
    r = rpc(client, "tools/list", headers={"MCP-Protocol-Version": "2026-07-28"}, path=path)
    assert r.status_code == 401
    r = rpc(client, "tools/list", headers={"Authorization": "Bearer nope"}, path=path)
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]


def test_ways_to_send_a_token(client):
    assert works(client, WRITE) and works(client, READ)
    assert works(client, {"authorization": "bearer   write-token-0123456789"})
    assert works(client, {"X-API-Key": "write-token-0123456789"})
    r = client.post("/mcp?access_token=write-token-0123456789&token=write-token-0123456789", json={})
    assert r.status_code == 401


def test_handshake_and_methods(client):
    r = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "1"}})
    body = r.json()["result"]
    assert body["protocolVersion"] == "2025-06-18" and body["serverInfo"]["name"] == "fitsql"
    assert "get_overview" in body["instructions"][:512] and len(body["instructions"]) < 2000
    assert client.get("/mcp", headers=WRITE).status_code == 405
    assert client.get("/mcp").status_code == 401


def test_origins(app, client):
    def status(origin):
        return rpc(client, "tools/list", headers={**WRITE, "Origin": origin}).status_code
    assert status("https://evil.example") == 403 and status("null") == 403
    assert status(BASE) == 200 and status("http://localhost:6274") == 200
    app.monkeypatch.setattr(app.config, "MCP_ALLOWED_ORIGINS", ["https://webui.example/"])
    assert status("https://webui.example") == 200


def test_rate_limit(app, client):
    app.monkeypatch.setattr(app.config, "MCP_RATE_LIMIT", 3)
    codes = [rpc(client, "ping").status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert rpc(client, "ping", headers=READ).status_code == 200           # counted per token


def test_disabled(app):
    from starlette.testclient import TestClient
    app.monkeypatch.setenv("MCP_ENABLED", "false")
    import sys
    for m in ("config", "database", "main", "public_api", "mcp_auth", "mcp_tools", "mcp_server"):
        sys.modules.pop(m, None)
    import main
    with TestClient(main.app, base_url=BASE) as c:
        assert c.post("/mcp", headers=WRITE, json={}).status_code in (404, 405)
        assert c.get("/authorize").status_code == 404
        assert c.get("/api/mcp").json()["enabled"] is False
        # A proxy may still forward the public address: it must not open up
        c.put("/api/mcp/settings", json={"public_url": "https://fits.example.com"})
        for path in ("/", "/api/stats", "/mcp"):
            assert c.get(path, headers={"Host": "fits.example.com"}).status_code == 404, path


def test_startup_and_other_routes_still_work(app):
    """A lifespan replaces on_event handlers silently: make sure startup still ran."""
    from starlette.testclient import TestClient
    app.database.Base.metadata.drop_all(bind=app.database.engine)
    with TestClient(app.main.app, base_url=BASE) as c:
        assert c.get("/api/stats").json()["total"] == 0
        assert c.get("/").text == "<html>UI</html>"
        assert c.get("/api/v1/frames").status_code == 200
        assert c.get("/.well-known/openid-configuration").status_code == 404
        assert works(c, WRITE)
    with TestClient(app.main.app, base_url=BASE) as c:                    # and a second start works
        assert works(c, WRITE)


# ── Metadata ──────────────────────────────────────────────────────────────────
def test_metadata(client):
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        r = client.get(path).json()
        assert r["resource"] == f"{BASE}/mcp" and r["authorization_servers"] == [BASE]
        assert r["scopes_supported"] == ["fitsql:read", "fitsql:write"]
    m = client.get("/.well-known/oauth-authorization-server").json()
    assert m["issuer"] == BASE and m["code_challenge_methods_supported"] == ["S256"]
    assert m["token_endpoint_auth_methods_supported"] == ["client_secret_post", "client_secret_basic", "none"]
    assert m["client_id_metadata_document_supported"] and m["authorization_response_iss_parameter_supported"]
    assert "offline_access" in m["scopes_supported"]


def test_responses_to_mcp_clients_have_no_length(client):                 # see ChunkedResponses
    for path in ("/.well-known/oauth-protected-resource/mcp", "/api/mcp"):   # see ChunkedResponses
        assert "content-length" not in client.get(path).headers
    r = client.get("/.well-known/oauth-authorization-server", headers={"MCP-Protocol-Version": "2025-11-25"})
    assert "content-length" not in r.headers
    r = client.options("/mcp", headers={"Origin": "http://localhost:6274", "Access-Control-Request-Method": "POST"})
    assert r.status_code == 200 and "content-length" not in r.headers


def test_no_sign_in_without_a_public_address(app):
    """Over the LAN without https there is nothing to sign in to; tokens keep working."""
    from starlette.testclient import TestClient
    with TestClient(app.main.app, base_url="http://192.168.1.5:8400") as c:
        assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 404
        assert c.get("/.well-known/oauth-authorization-server").status_code == 404
        r = rpc(c, "tools/list", headers={})
        assert r.status_code == 401 and "resource_metadata" not in r.headers["www-authenticate"]
        assert works(c, WRITE)
        assert c.post("/register", json={"redirect_uris": [CALLBACK]}).status_code == 403


# ── The whole flow ────────────────────────────────────────────────────────────
def test_connect_and_use(signin):
    reg, tokens = connect(signin)
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600
    assert tokens["scope"] == "fitsql:read fitsql:write offline_access"
    assert works(signin, bearer(tokens))
    c = signin.get("/api/mcp").json()["connections"]
    assert [(x["name"], x["host"], x["access"]) for x in c] == [("Test app", "claude.ai", "write")]
    assert signin.delete(f"/api/mcp/connections/{c[0]['id']}").status_code == 204
    assert not works(signin, bearer(tokens)) and refresh(signin, reg, tokens["refresh_token"]).json()["error"] == "invalid_grant"


def test_read_only_approval(signin):
    _, tokens = connect(signin, access="read")
    assert tokens["scope"] == "fitsql:read offline_access"
    names = {t["name"] for t in rpc(signin, "tools/list", headers=bearer(tokens)).json()["result"]["tools"]}
    assert "search_frames" in names and "grade_frames" not in names


def test_a_client_asking_only_to_read_gets_no_more(signin):
    _, tokens = connect(signin, access="write", scope="fitsql:read")
    assert tokens["scope"] == "fitsql:read"


def test_answers_to_the_app(signin):
    p = auth_params(register(signin)["client_id"])
    ok = approve(signin, p)
    assert ok.status_code == 303 and ok.headers["cache-control"] == "no-store"
    assert ok.headers["location"].startswith(CALLBACK + "?")
    a = answer(ok)
    assert a["state"] == p["state"] and a["iss"] == BASE and a["code"]
    no = answer(approve(signin, p, action="deny", password=""))
    assert no["error"] == "access_denied" and no["iss"] == BASE and no["state"] == p["state"]


@pytest.mark.parametrize("change, error", [
    ({"code_challenge": None}, "invalid_request"), ({"code_challenge_method": None}, "invalid_request"),
    ({"code_challenge_method": "plain"}, "invalid_request"), ({"response_type": "token"}, "unsupported_response_type"),
    ({"resource": "https://other.example/mcp"}, "invalid_target"), ({"scope": "admin"}, "invalid_scope")])
def test_bad_requests_go_back_to_the_app(signin, change, error):
    reg = register(signin)
    p = auth_params(reg["client_id"], **change)
    r = signin.get("/authorize", params=p)               # anyone could have registered it: no redirect without a click
    assert r.status_code == 400 and "location" not in r.headers
    connect(signin, reg)
    for r in (signin.get("/authorize", params=p), approve(signin, p)):
        a = answer(r)
        assert a["error"] == error and a["iss"] == BASE and "code" not in a


def test_requests_that_must_not_redirect(signin):
    reg = register(signin)
    r = signin.get("/authorize", params=auth_params("unknown"))
    assert r.status_code == 400 and "invalid_client" in r.text and "client ID" in r.text       # Open WebUI looks for these
    for uri in ("https://evil.example/cb", CALLBACK + "/x", CALLBACK + "?x=1", CALLBACK.replace("https", "http")):
        r = signin.get("/authorize", params=auth_params(reg["client_id"], redirect_uri=uri))
        assert r.status_code == 400 and "redirect_uri" in r.text and "location" not in r.headers
        assert approve(signin, auth_params(reg["client_id"], redirect_uri=uri)).status_code == 400
    assert signin.get("/authorize?client_id=a&client_id=b").status_code == 400


def test_consent_page(signin):
    reg = register(signin, client_name='<script>alert(1)</script>\u202e "Claude"')
    r = signin.get("/authorize", params=auth_params(reg["client_id"], state='"><script>'))
    assert r.status_code == 200 and "<script>" not in r.text and "\u202e" not in r.text
    assert "can't check the name" in r.text or "can&#x27;t check the name" in r.text
    assert "claude.ai" in r.text and 'value="read" checked' in r.text
    assert r.text.index('value="allow"') < r.text.index('value="deny"')       # Enter presses the first button
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "form-action" not in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert signin.get("/api/mcp").json()["connections"] == []


def test_password_is_required_and_guesses_are_limited(app, signin):
    p = auth_params(register(signin)["client_id"])
    r = approve(signin, p, password="wrong password")
    assert r.status_code == 403 and "not the connection password" in r.text and 'value="write" checked' in r.text
    for _ in range(9):
        approve(signin, p, password="wrong password")
    r = approve(signin, p)
    assert r.status_code == 403 and "five minutes" in r.text
    app.auth._password_failures._events.clear()
    assert approve(signin, p).status_code == 303


def test_without_a_password_nobody_can_sign_in(client):
    r = client.get("/authorize", params=auth_params(register(client)["client_id"]))
    assert r.status_code == 503 and "connection password" in r.text


# ── Tokens ────────────────────────────────────────────────────────────────────
def test_code_rules(signin):
    reg, other = register(signin), register(signin)
    code = answer(approve(signin, auth_params(reg["client_id"])))["code"]
    assert exchange(signin, other, code).json()["error"] == "invalid_grant"
    assert exchange(signin, reg, code, code_verifier="w" * 64).json()["error"] == "invalid_grant"
    assert exchange(signin, reg, code, code_verifier=None).json()["error"] == "invalid_grant"
    assert exchange(signin, reg, code, redirect_uri="https://claude.ai/other").json()["error"] == "invalid_grant"
    assert exchange(signin, reg, code, resource="https://other.example/mcp").json()["error"] == "invalid_target"
    r = exchange(signin, reg, code, resource=f"{BASE}/mcp/")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    # A second use means the code leaked: everything it led to is revoked
    assert exchange(signin, reg, code).json()["error"] == "invalid_grant"
    assert not works(signin, bearer(r.json()))


def test_code_and_tokens_expire(app, signin):
    reg = register(signin)
    code = answer(approve(signin, auth_params(reg["client_id"])))["code"]
    real, shift = app.auth._now, timedelta()
    app.monkeypatch.setattr(app.auth, "_now", lambda: real() + shift)
    shift = timedelta(minutes=6)
    assert exchange(signin, reg, code).json()["error"] == "invalid_grant"
    reg, tokens = connect(signin, reg)
    shift += timedelta(minutes=61)
    assert not works(signin, bearer(tokens))
    tokens = refresh(signin, reg, tokens["refresh_token"]).json()
    assert works(signin, bearer(tokens))
    shift += timedelta(days=91)
    assert refresh(signin, reg, tokens["refresh_token"]).json()["error"] == "invalid_grant"
    connect(signin)                                                       # purges what ran out
    assert len(signin.get("/api/mcp").json()["connections"]) == 1


def test_refresh_rotation(app, signin):
    reg, first = connect(signin)
    second = refresh(signin, reg, first["refresh_token"]).json()
    assert second["refresh_token"] != first["refresh_token"] and works(signin, bearer(second))
    # A client that lost the answer may ask again for a moment …
    third = refresh(signin, reg, first["refresh_token"])
    assert third.status_code == 200
    # … later, an old token means somebody copied it
    app.monkeypatch.setattr(app.auth, "REFRESH_GRACE", timedelta(seconds=-1))
    assert refresh(signin, reg, first["refresh_token"]).json()["error"] == "invalid_grant"
    assert not works(signin, bearer(second)) and not works(signin, bearer(third.json()))


def test_refresh_scope(signin):
    reg, tokens = connect(signin, access="read")
    assert refresh(signin, reg, tokens["refresh_token"], scope="fitsql:write").json()["error"] == "invalid_scope"
    again = refresh(signin, reg, tokens["refresh_token"], scope="fitsql:read fitsql:write")      # as Open WebUI may do
    assert again.status_code == 200 and "write" not in again.json()["scope"]
    reg, tokens = connect(signin)
    narrow = refresh(signin, reg, tokens["refresh_token"], scope="fitsql:read").json()
    assert narrow["scope"] == "fitsql:read"
    names = {t["name"] for t in rpc(signin, "tools/list", headers=bearer(narrow)).json()["result"]["tools"]}
    assert "grade_frames" not in names


def test_client_authentication(signin):
    reg = register(signin, token_endpoint_auth_method="client_secret_basic")
    basic = "Basic " + base64.b64encode(f"{reg['client_id']}:{reg['client_secret']}".encode()).decode()
    code = answer(approve(signin, auth_params(reg["client_id"])))["code"]
    form = {"grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER}
    bad = signin.post("/token", data=form, headers={"Authorization": basic[:-6] + "AAAA=="})
    assert bad.status_code == 401 and bad.json()["error"] == "invalid_client" and "Basic" in bad.headers["www-authenticate"]
    assert signin.post("/token", data={**form, "client_id": reg["client_id"]}).status_code == 401      # no secret
    tokens = signin.post("/token", data=form, headers={"Authorization": basic}).json()                 # no client_id in the form
    assert works(signin, bearer(tokens))
    r = signin.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
                    headers={"Authorization": basic})
    assert r.status_code == 200


def test_token_request_errors(signin):
    assert signin.post("/token", json={}).json()["error"] == "invalid_request"
    assert signin.post("/token", data={"grant_type": "password"}).json()["error"] == "unsupported_grant_type"
    assert signin.post("/token", data={"grant_type": "authorization_code", "client_id": "x"}).json()["error"] == "invalid_client"
    assert signin.get("/token").status_code in (404, 405)                 # the static files answer other methods


def test_revocation(signin):
    reg, tokens = connect(signin)
    ident = {"client_id": reg["client_id"], "client_secret": reg["client_secret"]}
    other = register(signin)
    other_ident = {"client_id": other["client_id"], "client_secret": other["client_secret"]}
    assert signin.post("/revoke", data={**other_ident, "token": tokens["refresh_token"]}).status_code == 200
    assert works(signin, bearer(tokens))                                  # not theirs to revoke
    assert signin.post("/revoke", data={**ident, "token": tokens["refresh_token"]}).status_code == 200
    assert not works(signin, bearer(tokens))
    assert signin.post("/revoke", data={**ident, "token": "unknown"}).status_code == 200


def test_secrets_are_stored_hashed(app, signin):
    reg, tokens = connect(signin)
    made = signin.post("/api/mcp/tokens", json={"name": "x"}).json()["token"]
    dump = "\n".join(app.database.engine.raw_connection().driver_connection.iterdump())
    for secret in (reg["client_secret"], tokens["access_token"], tokens["refresh_token"], made, PASSWORD):
        assert secret not in dump


# ── Registration ──────────────────────────────────────────────────────────────
def test_registration_is_tolerant(signin):
    r = register(signin, grant_types=["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
                 token_endpoint_auth_method="none", scope="fitsql:read something", application_type="native",
                 redirect_uris=["https://webui.example/oauth/clients/mcp:fitsql/callback", "cursor://anysphere/cb",
                                "http://192.168.1.10:3000/oauth/callback"])
    assert "client_secret" not in r and r["grant_types"] == ["authorization_code", "refresh_token"]
    assert r["scope"] == "fitsql:read"
    assert register(signin)["client_secret"]


@pytest.mark.parametrize("meta, error", [
    ({"redirect_uris": []}, "invalid_redirect_uri"), ({"redirect_uris": "https://a.example"}, "invalid_redirect_uri"),
    ({"redirect_uris": ["http://evil.example/cb"]}, "invalid_redirect_uri"),
    ({"redirect_uris": ["javascript:alert(1)"]}, "invalid_redirect_uri"),
    ({"redirect_uris": ["javascript://x/%0aalert(1)"]}, "invalid_redirect_uri"),
    ({"redirect_uris": ["https://a.example/#x"]}, "invalid_redirect_uri"),
    ({"redirect_uris": ["https://user@a.example/"]}, "invalid_redirect_uri"),
    ({"redirect_uris": ["https://a.example/\n"]}, "invalid_redirect_uri"),
    ({"token_endpoint_auth_method": "private_key_jwt"}, "invalid_client_metadata"),
    ({"grant_types": ["client_credentials"]}, "invalid_client_metadata")])
def test_registration_refusals(client, meta, error):
    r = client.post("/register", json={"client_name": "x", "redirect_uris": [CALLBACK], **meta})
    assert r.status_code == 400 and r.json()["error"] == error


def test_registration_limits(app, client):
    assert client.post("/register", content=b"[1]").json()["error"] == "invalid_client_metadata"
    assert client.post("/register", content=b"x" * 70_000).status_code == 413
    app.monkeypatch.setattr(app.auth, "MAX_CLIENTS", 2)
    register(client), register(client)
    assert client.post("/register", json={"redirect_uris": [CALLBACK]}).status_code == 429
    app.auth._registrations.limit = 0
    assert client.post("/register", json={"redirect_uris": [CALLBACK]}).status_code == 429


def test_approved_clients_are_kept(app, signin):
    reg, tokens = connect(signin)
    stale = register(signin)
    db = app.database.SessionLocal()
    db.query(app.database.OAuthClient).update({"created_at": app.auth._now() - timedelta(days=60)})
    db.commit()
    register(signin)
    left = {c.client_id for c in db.query(app.database.OAuthClient)}
    assert reg["client_id"] in left and stale["client_id"] not in left


# ── Client metadata documents ─────────────────────────────────────────────────
def serve(app, *docs, status=200, headers=None, body=None):
    calls = []

    def download(url):
        calls.append(url)
        if isinstance(status, Exception):
            raise status
        found = {d["client_id"]: d for d in docs}
        return status, headers or {}, json.dumps(found.get(url, {})).encode() if body is None else body

    app.monkeypatch.setattr(app.cimd, "_download", download)
    return calls


@pytest.mark.parametrize("doc, redirect", [
    (CLAUDE, CALLBACK), (CHATGPT, CHATGPT["redirect_uris"][0]),
    (CLAUDE_CODE, "http://localhost:53171/callback"), (CLAUDE_CODE, "http://127.0.0.1:8123/callback")])
def test_known_apps_connect(app, signin, doc, redirect):
    calls = serve(app, doc)
    page = signin.get("/authorize", params=auth_params(doc["client_id"], redirect_uri=redirect))
    assert page.status_code == 200 and urlsplit(doc["client_id"]).hostname in page.text
    assert ("on this computer" in page.text) is redirect.startswith("http://")
    _, tokens = connect(signin, {"client_id": doc["client_id"]}, redirect_uri=redirect)
    assert works(signin, bearer(tokens)) and len(calls) == 1               # cached
    assert refresh(signin, {"client_id": doc["client_id"]}, tokens["refresh_token"]).status_code == 200


def test_loopback_ports_vary_but_nothing_else(app, signin):
    serve(app, CLAUDE_CODE)
    for uri in ("http://localhost:1/other", "https://localhost:1/callback", "http://localhost.evil.example:1/callback",
                "http://192.168.1.5:1/callback", "http://[::1]:1/callback", "http://localhost:1/callback?x=1"):
        assert signin.get("/authorize", params=auth_params(CLAUDE_CODE["client_id"], redirect_uri=uri)).status_code == 400, uri


@pytest.mark.parametrize("change", [
    {"client_id": "https://evil.example/doc"}, {"client_name": ""}, {"redirect_uris": []}, {"client_secret": "x"},
    {"redirect_uris": ["javascript:x"]}, {"token_endpoint_auth_method": "private_key_jwt"},
    {"grant_types": ["client_credentials"]}, {"grant_types": "authorization_code"}])
def test_bad_documents(app, signin, change):
    serve(app, body=json.dumps({**CLAUDE, **change}).encode())
    r = signin.get("/authorize", params=auth_params(CLAUDE["client_id"]))
    assert r.status_code == 400 and "couldn't be identified" in r.text.replace("&#x27;", "'")


def test_document_problems_at_the_app(app, signin):
    get = lambda: signin.get("/authorize", params=auth_params(CLAUDE["client_id"])).status_code
    serve(app, status=404)
    assert get() == 400
    serve(app, status=302)
    assert get() == 400
    serve(app, body=b"<html>")
    assert get() == 400
    serve(app, status=500)
    assert get() == 503
    calls = serve(app, CLAUDE)                                            # failures aren't cached
    assert get() == 200 and len(calls) == 1
    app.cimd._cache[CLAUDE["client_id"]] = (0, app.cimd._cache[CLAUDE["client_id"]][1])
    serve(app, status=app.cimd.Unreachable("down"))
    assert get() == 200                                                   # an old copy will do


def test_approved_app_survives_its_site_being_down(app, signin):
    serve(app, CLAUDE)
    connect(signin, {"client_id": CLAUDE["client_id"]})
    app.cimd._cache.clear()
    serve(app, status=app.cimd.Unreachable("down"))
    connect(signin, {"client_id": CLAUDE["client_id"]})


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "192.168.1.2", "169.254.169.254", "100.64.0.1", "0.0.0.0",
                                     "::1", "fe80::1", "fd00::1", "::ffff:10.0.0.1", "64:ff9b::a00:1", "2002:a00:1::",
                                     "224.0.0.1"])
def test_documents_are_never_fetched_from_private_addresses(app, monkeypatch, address):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", (address, 443))])
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("connected"))
    with pytest.raises(app.cimd.InvalidDocument, match="private"):
        app.cimd.get("https://rebind.example/doc")


@pytest.mark.parametrize("url", ["https://a.example", "https://a.example/", "https://u:p@a.example/d", "https://a.example/d#f",
                                 "https://a.example/x/../d", "https://a.example/x/%2e%2e/d", "https://a.example:bad/d",
                                 "https://a.example/d\\x", "https:///d"])
def test_document_addresses(app, monkeypatch, url):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("looked up"))
    with pytest.raises(app.cimd.InvalidDocument):
        app.cimd.get(url)


def test_documents_connect_to_the_checked_address(app, monkeypatch):
    """The address that passed the check is the one connected to, whatever DNS says later."""
    import socket
    seen = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout: seen.append(addr) or (_ for _ in ()).throw(OSError()))
    with pytest.raises(app.cimd.Unreachable):
        app.cimd.get("https://a.example/doc")
    assert seen == [("93.184.216.34", 443)]


@pytest.mark.parametrize("start", [
    b"", b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n"])
def test_a_dripping_site_is_cut_off(app, monkeypatch, start):
    """One byte now and then keeps a socket timeout from ever firing."""
    import socket
    import threading
    ours, theirs = socket.socketpair()
    monkeypatch.setattr(app.cimd, "TIMEOUT_S", 0.5)
    monkeypatch.setattr(app.cimd, "_resolve", lambda *a: ["93.184.216.34"])
    monkeypatch.setattr(app.cimd._PinnedConnection, "connect", lambda self: setattr(self, "sock", ours) or setattr(self, "live", ours))
    stop = threading.Event()

    theirs.sendall(start)

    def drip():
        while not stop.wait(0.1):
            try:
                theirs.send(b"0")
            except OSError:
                return
    threading.Thread(target=drip, daemon=True).start()
    began = time.monotonic()
    with pytest.raises(app.cimd.Unreachable):
        app.cimd.get("https://slow.example/doc")
    stop.set()
    theirs.close()
    assert time.monotonic() - began < 3


def test_slow_sites_cant_take_all_threads(app, monkeypatch):
    for _ in range(4):
        assert app.cimd._active.acquire(blocking=False)
    monkeypatch.setattr(app.cimd, "_download", lambda url: pytest.fail("fetched"))
    with pytest.raises(app.cimd.Unreachable, match="too many"):
        app.cimd.get("https://a.example/doc")


# ── Settings API ──────────────────────────────────────────────────────────────
def test_made_tokens(client):
    r = client.post("/api/mcp/tokens", json={"name": " Laptop\n ", "access": "read", "expires_days": 30})
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    made = r.json()
    headers = {"Authorization": f"Bearer {made['token']}"}
    assert made["name"] == "Laptop" and works(client, headers)
    listed = client.get("/api/mcp").json()
    assert made["token"] not in json.dumps(listed) and listed["env_tokens"] == 2
    t = listed["tokens"][0]
    assert t["access"] == "read" and t["expires_at"] and not t["expired"] and made["token"].startswith(t["hint"])
    for _ in range(50):
        if client.get("/api/mcp").json()["tokens"][0]["last_used_at"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("last use was not recorded")
    assert client.delete(f"/api/mcp/tokens/{t['id']}").status_code == 204
    assert not works(client, headers) and client.delete(f"/api/mcp/tokens/{t['id']}").status_code == 404


def test_expired_token(app, client):
    made = client.post("/api/mcp/tokens", json={"name": "x", "expires_days": 1}).json()
    real = app.auth._now
    app.monkeypatch.setattr(app.auth, "_now", lambda: real() + timedelta(days=2))
    assert not works(client, {"Authorization": f"Bearer {made['token']}"})
    assert client.get("/api/mcp").json()["tokens"][0]["expired"] is True


def test_other_sites_cant_touch_the_settings(client):
    evil = {"Origin": "https://evil.example"}
    assert client.post("/api/mcp/tokens", json={"name": "x"}, headers=evil).status_code == 403
    assert client.get("/api/mcp", headers=evil).status_code == 403
    assert client.post("/api/mcp/tokens", json={"name": "x"}, headers={"Origin": "null"}).status_code == 403
    assert client.get("/api/mcp", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/api/mcp", headers={"Origin": "http://localhost:5173"}).status_code == 200       # Vite in development


@pytest.mark.parametrize("address, ok", [
    ("http://rebind.example:8400", False), ("https://fits.example.net", True), ("http://192.168.1.5:8400", True),
    ("http://8.8.8.8:8400", True), ("http://nas:8400", True), ("http://nas.local:8400", True)])
def test_a_name_pointed_at_this_server_is_not_the_ui(app, client, address, ok):      # DNS rebinding
    from starlette.testclient import TestClient
    c = TestClient(app.main.app, base_url=address)
    r = c.post("/api/mcp/tokens", json={"name": "x"}, headers={"Origin": address})
    assert r.status_code == (201 if ok else 403)
    if not ok:
        assert "MCP_UI_URL" in r.json()["detail"]
        app.monkeypatch.setattr(app.config, "MCP_UI_URL", address)
        app.auth.settings(fresh=True)
        assert c.post("/api/mcp/tokens", json={"name": "x"}, headers={"Origin": address}).status_code == 201


@pytest.mark.parametrize("given, saved", [("https://Fits.Example.com/", "https://fits.example.com"),
                                          ("fits.example.com", "https://fits.example.com"),
                                          ("https://fits.example.com:443/mcp", "https://fits.example.com"),
                                          ("https://fits.example.com./", "https://fits.example.com"),
                                          ("https://bücher.example", "https://xn--bcher-kva.example"),
                                          ("https://straße.example", "https://xn--strae-oqa.example"),
                                          ("https://fits.example.com:8443", "https://fits.example.com:8443"),
                                          ("", None)])
def test_public_address(client, given, saved):
    r = client.put("/api/mcp/settings", json={"public_url": given})
    assert r.status_code == 200 and r.json()["public_url"] == saved
    if saved:
        assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == f"{saved}/mcp"


@pytest.mark.parametrize("bad", ["http://fits.example.com", "https://fits.example.com/app", "https://a b", "ftp://x", "https://"])
def test_bad_public_address(client, bad):
    assert client.put("/api/mcp/settings", json={"public_url": bad}).status_code == 400


def test_changing_the_address_ends_connections(signin):
    _, tokens = connect(signin)
    assert len(signin.get("/api/mcp").json()["connections"]) == 1
    signin.put("/api/mcp/settings", json={"public_url": "https://fits.example.com"})
    assert not works(signin, bearer(tokens)) and works(signin, WRITE)
    signin.put("/api/mcp/settings", json={"public_url": None})                 # going back doesn't revive them
    assert not works(signin, bearer(tokens)) and signin.get("/api/mcp").json()["connections"] == []


def test_passwords(client):
    assert client.put("/api/mcp/password", json={"password": "short"}).status_code == 400
    assert client.put("/api/mcp/password", json={"password": PASSWORD}).json()["password"] == "settings"
    assert client.put("/api/mcp/password", json={"password": None}).json()["password"] is None


def test_environment_wins(app, client):
    client.put("/api/mcp/settings", json={"public_url": "https://saved.example"})
    app.monkeypatch.setattr(app.config, "MCP_PUBLIC_URL", "https://env.example")
    app.monkeypatch.setattr(app.config, "MCP_PASSWORD", "short")
    app.monkeypatch.setattr(app.config, "MCP_TOKENS", ["tiny"])
    s = client.get("/api/mcp").json()
    assert s["public_url"] == "https://env.example" and s["from_env"] == ["public_url"] and s["password"] is None
    assert len(s["problems"]) == 2 and not works(client, {"Authorization": "Bearer tiny"})
    client.put("/api/mcp/settings", json={"public_url": "https://env.example", "ui_url": "http://nas:8400"})
    app.monkeypatch.setattr(app.config, "MCP_PUBLIC_URL", None)
    s = client.get("/api/mcp").json()
    assert s["public_url"] == "https://saved.example" and s["ui_url"] == "http://nas:8400"


def test_password_from_the_environment(app, signin):
    app.monkeypatch.setattr(app.config, "MCP_PASSWORD", "from the environment")
    assert signin.get("/api/mcp").json()["password"] == "environment"
    assert signin.put("/api/mcp/password", json={"password": "something else"}).status_code == 409
    p = auth_params(register(signin)["client_id"])
    assert "MCP_PASSWORD" in signin.get("/authorize", params=p).text
    assert approve(signin, p).status_code == 403                              # the saved one
    assert answer(approve(signin, p, password="from the environment"))["code"]


def test_revoked_while_refreshing(app, signin):
    reg, tokens = connect(signin)
    claim = app.auth._claim

    def slow(db, token):
        other = app.database.SessionLocal()
        app.auth._revoke_grant(other, token.grant_id)
        other.close()
        return claim(db, token)
    app.monkeypatch.setattr(app.auth, "_claim", slow)
    r = refresh(signin, reg, tokens["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    app.monkeypatch.setattr(app.auth, "_claim", claim)
    first = signin.get("/api/mcp").json()["connections"]
    connect(signin)
    assert first == [] and signin.get("/api/mcp").json()["connections"][0]["id"] == 2      # ids aren't reused


def link(client, headers=WRITE):
    r = rpc(client, "tools/call", {"name": "search", "arguments": {"query": "M 31"}}, headers).json()
    return r["result"]["structuredContent"]["results"][0]["url"]


def test_empty_numbers_in_the_environment_mean_the_default(app):          # docker compose passes them like that
    import importlib
    for name in ("MCP_ACCESS_TOKEN_MINUTES", "MCP_REFRESH_TOKEN_DAYS", "MCP_RATE_LIMIT", "MCP_MAX_CONCURRENCY"):
        app.monkeypatch.setenv(name, "")
    c = importlib.reload(app.config)
    assert (c.MCP_ACCESS_TOKEN_MINUTES, c.MCP_REFRESH_TOKEN_DAYS, c.MCP_RATE_LIMIT, c.MCP_MAX_CONCURRENCY) == (60, 90, 600, 8)


def test_links_open_where_the_ui_is(app, client):
    from starlette.testclient import TestClient
    public = TestClient(app.main.app, base_url="https://fits.example.com")
    settings = {"public_url": "https://fits.example.com"}
    client.put("/api/mcp/settings", json=settings)
    assert link(client).startswith("http://localhost:8000/#/")                 # on the LAN: as reached
    client.put("/api/mcp/settings", json={**settings, "ui_url": "http://nas:8400"})
    assert link(client).startswith("http://nas:8400/#/") and link(public).startswith("http://nas:8400/#/")
    inside = rpc(client, "tools/call", {"name": "export_frames", "arguments": {}}, {**WRITE, "Host": "fitsql-web:8000"}).json()
    assert "http://nas:8400/mcp/exports/" in inside["result"]["content"][0]["text"]       # not the container's own name
    client.put("/api/mcp/settings", json={**settings, "public_ui": True})
    assert link(client).startswith("https://fits.example.com/#/")


def test_public_address_serves_only_the_assistant_endpoints(app, client):
    from starlette.testclient import TestClient
    client.put("/api/mcp/settings", json={"public_url": "https://fits.example.com"})
    public = TestClient(app.main.app, base_url="https://fits.example.com")
    for path in ("/", "/api/stats", "/api/mcp", "/api/v1/frames", "/thumbnails/x.jpg", "/docs"):
        assert public.get(path).status_code == 404, path
        assert public.get(path, headers={"Host": "10.0.0.2:8000", "X-Forwarded-Host": "fits.example.com"}).status_code == 404
        assert public.get(path, headers={"Host": "FITS.example.com:443"}).status_code == 404
        assert public.get(path, headers={"Host": "fits.example.com."}).status_code == 404
    assert public.get("/.well-known/oauth-authorization-server").json()["issuer"] == "https://fits.example.com"
    assert rpc(public, "tools/list").status_code == 200
    assert client.get("/api/stats").status_code == 200                    # the local address is unaffected
    client.put("/api/mcp/settings", json={"public_url": "https://fits.example.com", "public_ui": True})
    assert public.get("/api/stats").status_code == 200


def test_saving_the_address_you_are_on_is_stopped(app, client):
    from starlette.testclient import TestClient
    c = TestClient(app.main.app, base_url="https://fits.example.com")
    r = c.put("/api/mcp/settings", json={"public_url": "https://fits.example.com"})
    assert r.status_code == 409 and "lock you out" in r.json()["detail"]
    assert c.put("/api/mcp/settings", json={"public_url": "https://fits.example.com", "public_ui": True}).status_code == 200
