"""
MCP server: lets AI assistants (Claude, ChatGPT, Open WebUI, …) work with the catalog.

One stateless Streamable HTTP endpoint, /mcp, speaking both the 2026-07-28 protocol and
the older versions that start with `initialize`. The tools are in mcp_tools.py, sign-in
and tokens in mcp_auth.py; this module joins them to the web app. See MCP.md.
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

import config
import login
import mcp_auth
import mcp_tools

log = logging.getLogger("fitsql.mcp")

INSTRUCTIONS = """\
fitsql is the user's own astrophotography catalog: every FITS/XISF frame they took, with \
capture settings, plate solution, star-quality metrics, observing conditions and images.

Start with get_overview. Find frames with search_frames, compare groups (nights, filters, \
targets, rigs) with summarize_frames, and look at pixels with view_frames. All of these \
take the same `filters`; anything they lack goes into `filters.where`, an expression such \
as `hfr < median(hfr) + 2*mad(hfr) && eccentricity < 0.6` (get_reference explains it).

Metrics: lower hfr/fwhm/eccentricity is better, higher stars/quality is better. HFR and \
star counts only compare within one target, filter and rig. Dates and nights are UTC. \
Integration hours include rejected frames unless filters.grade is `not_rejected`. \
Metrics that are missing haven't been measured.

Tools that change things only appear when the user allowed it. Image files are never \
modified. Before changing many frames, say what will change and get the user's OK."""


class FitsqlServer(MCPServer):
    """Shows and runs only the tools the caller's credential allows."""

    async def list_tools(self):
        tools = await super().list_tools()
        return tools if mcp_tools.can_write() else [t for t in tools if t.name not in mcp_tools.WRITE_TOOLS]

    async def call_tool(self, name, arguments, context=None):
        if name in mcp_tools.WRITE_TOOLS and not mcp_tools.can_write():
            # An ordinary tool error, not HTTP 403 insufficient_scope: on a 403 clients sign in
            # again by themselves, over and over when the owner deliberately chose read only
            raise ToolError(f"{name} makes changes, and this connection is read-only. " + (
                "The server is set to read-only (MCP_READ_ONLY)." if config.MCP_READ_ONLY else
                "To allow changes, the user can disconnect and reconnect fitsql choosing “Read and make changes”, "
                "or use a token with write access (fitsql Settings → AI assistants)."))
        return await super().call_tool(name, arguments, context)


def build() -> FitsqlServer:
    server = FitsqlServer("fitsql", title="fitsql", version="1.0.0", instructions=INSTRUCTIONS, log_level=None,
                          subscriptions=False)
    mcp_tools.register(server)
    return server


server = build()
_manager = None                 # the running session manager
_slots: Optional[asyncio.Semaphore] = None


@asynccontextmanager
async def running():
    """Serve /mcp while the app runs. A session manager runs once, so each start makes one."""
    global _manager, _slots
    if not config.MCP_ENABLED:
        yield
        return
    # Host and Origin are checked in Endpoint, against settings that can change at runtime
    server.streamable_http_app(stateless_http=True, json_response=True,
                               transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    _slots = asyncio.Semaphore(max(1, config.MCP_MAX_CONCURRENCY))
    async with server.session_manager.run():
        _manager = server.session_manager
        try:
            yield
        finally:
            _manager = None


# ── Downloads ─────────────────────────────────────────────────────────────────
EXPORTS_PATH = f"{mcp_auth.MCP_PATH}/exports/"


async def download(request: Request):
    """A file made by export_frames, for the user's browser. The address is the credential: it
    can't be guessed and works for a short time."""
    found = mcp_tools.downloads.get(request.path_params["key"])
    if not found or found.filename != request.path_params["filename"]:
        return PlainTextResponse("This download has expired. Ask for the export again.", 404, headers=mcp_auth.NO_STORE)
    return Response(found.data, media_type=found.media_type, headers={
        **mcp_auth.NO_STORE, "Content-Disposition": f'attachment; filename="{found.filename}"',
        "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex"})


# ── The endpoint ──────────────────────────────────────────────────────────────
def _token(headers: Headers) -> Optional[str]:
    """The credential sent with a request. Query strings aren't accepted: they end up in logs."""
    scheme, _, value = headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return headers.get("x-api-key", "").strip() or None


def _origin_allowed(origin: str, request: Request) -> bool:
    """Browsers name the page a request comes from; other clients send nothing. Pages on this
    computer (such as the MCP Inspector) are fine, unrelated sites aren't."""
    s = mcp_auth.settings()
    origin = origin.rstrip("/").lower()
    allowed = {o.rstrip("/").lower() for o in [*config.MCP_ALLOWED_ORIGINS, s.public_url, s.ui_url] if o}
    return (origin in allowed or urlsplit(origin).netloc == request.headers.get("host", "").lower()
            or mcp_auth.is_loopback(urlsplit(origin).hostname))


_windows = {}


def _within_rate(cred) -> bool:
    if config.MCP_RATE_LIMIT <= 0:
        return True
    window = _windows.get(cred.key)
    if window is None:
        if len(_windows) > 1000:
            _windows.clear()
        window = _windows[cred.key] = mcp_auth.Window(config.MCP_RATE_LIMIT, 60)
    return window.add()


class Endpoint:
    """ASGI app at /mcp. The credential comes first, before the request is even parsed: clients
    find out how to sign in by sending a bare request and reading the 401."""

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        response = await self._refuse(request)
        if response is not None:
            await response(scope, receive, send)
            return
        reset = mcp_tools.caller.set(mcp_tools.Caller(
            scope["fitsql.credential"], mcp_auth.links_base(request), mcp_auth.endpoint_base(request)))
        try:
            async with _slots:
                await _manager.handle_request(scope, receive, send)
        finally:
            mcp_tools.caller.reset(reset)

    async def _refuse(self, request: Request):
        """The error response for a request that may not go through, else None."""
        def error(status, message, **headers):
            return JSONResponse({"error": message[0], "error_description": message[1]}, status,
                                headers={"Cache-Control": "no-store",
                                         **{k.replace("_", "-"): v for k, v in headers.items()}})

        if _manager is None:
            return error(503, ("unavailable", "The MCP server isn't running"))
        await run_in_threadpool(mcp_auth.settings)          # refreshes the cache off the event loop
        origin = request.headers.get("origin")
        if origin and not _origin_allowed(origin, request):
            return error(403, ("forbidden_origin", f"Requests from {origin[:200]} aren't allowed "
                                                   "(MCP_ALLOWED_ORIGINS)"))
        token = _token(request.headers)
        issuer = mcp_auth.issuer_for(request)
        cred = token and await run_in_threadpool(
            mcp_auth.verify, token, mcp_auth.resource_url(issuer) if issuer else None)
        if not cred:
            how = "sign in, or send an access token from Settings → AI assistants as “Authorization: Bearer …”"
            return error(401, ("invalid_token", f"The access token is invalid, expired or revoked: {how}") if token
                         else ("unauthorized", f"Authentication required: {how}"),
                         WWW_Authenticate=mcp_auth.challenge(request, bool(token)))
        if not _within_rate(cred):
            return error(429, ("rate_limited", "Too many requests, slow down"), Retry_After="10")
        mcp_auth.note_use(cred)
        request.scope["fitsql.credential"] = cred
        return None


# ── The public address ────────────────────────────────────────────────────────
def public_path(path: str) -> bool:
    """Paths assistants need. Each checks its own credentials."""
    return config.MCP_ENABLED and (
            path.rstrip("/") == mcp_auth.MCP_PATH or path in ("/authorize", "/token", "/register", "/revoke")
            or path.startswith(("/.well-known/", EXPORTS_PATH)))


def _hostname(host: str) -> str:
    try:
        return (urlsplit(f"//{host.strip()}").hostname or "").rstrip(".")
    except ValueError:
        return ""


class PublicHostGuard:
    """Requests for the public address reach only the endpoints assistants need. The rest of
    the app may have no login, so it must not become public just because /mcp is. Proxies should
    forward only those paths too; this is the safety net for when they don't."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _reachable(path: str) -> bool:
        # The approval page sends the owner to sign in
        return public_path(path) or config.MCP_ENABLED and login.enabled() and path.startswith("/auth/")

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not self._reachable(scope["path"]):
            s = await run_in_threadpool(mcp_auth.settings)
            if s.public_host and not s.public_ui and not mcp_auth.is_loopback(s.public_host):
                headers = Headers(scope=scope)
                hosts = [headers.get("host", ""), *headers.get("x-forwarded-host", "").split(",")]
                if any(_hostname(h) == s.public_host for h in hosts):
                    await JSONResponse({"detail": "Not available at this address"}, 404)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class ChunkedResponses:
    """Leaves Content-Length out of the responses to MCP clients, so the web server sends them
    in chunks. Some antivirus web shields (seen with Avast) recognize MCP by a URL ending in
    /mcp or by its headers and break responses that have a length: clients then see the
    connection end early or wait forever."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def without_length(message):
            if message["type"] == "http.response.start" and message["status"] not in (204, 304):
                headers = MutableHeaders(scope=message)
                if "content-length" in headers:
                    del headers["content-length"]
            await send(message)

        affected = scope["type"] == "http" and (scope["path"].rstrip("/").endswith("/mcp")
                                                or "mcp-protocol-version" in Headers(scope=scope))
        await self.app(scope, receive, without_length if affected else send)


def install(app):
    """Add the MCP routes to the web app (before its catch-all static mount)."""
    app.include_router(mcp_auth.router)
    if not config.MCP_ENABLED:
        return
    endpoint = Endpoint()
    # Both spellings, without a redirect: clients drop the token or the body when following one
    for path in (mcp_auth.MCP_PATH, mcp_auth.MCP_PATH + "/"):
        app.router.routes.append(Route(path, endpoint))
    app.router.routes.append(Route(EXPORTS_PATH + "{key}/{filename}", download, methods=["GET"]))
    for path, handler, methods in mcp_auth.ROUTES:
        app.router.routes.append(Route(path, handler, methods=methods))
