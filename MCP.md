# fitsql for AI assistants (MCP)

fitsql has a built-in [MCP](https://modelcontextprotocol.io) server, so Claude, ChatGPT,
Open WebUI, Cursor and other assistants can work with your catalog:

- "How many hours do I have per filter on NGC 7000, and what should I shoot next?"
- "Show me a contact sheet of last night's worst frames and tell me what went wrong."
- "Reject every M 31 sub with clouds or trailing." (only if you allow changes)

It is part of the web app, at `/mcp`. There is nothing extra to run. Everything below is set
up in **Settings → AI assistants**.

## Connect an app

| App | Reaches fitsql from | Signs in with |
|---|---|---|
| Claude Code, Codex, Cursor, VS Code, scripts | your network | access token |
| Open WebUI | its own server | access token, or OAuth |
| Claude (web, desktop, mobile) | the internet | OAuth |
| ChatGPT | the internet | OAuth |

### With an access token

Create a token in Settings, read-only or with changes allowed. It is shown once. Use
one token per app, so you can revoke them separately. Send it as `Authorization: Bearer <token>`
(or `X-API-Key: <token>`).

**Claude Code**

```bash
claude mcp add --transport http fitsql http://nas.local:8400/mcp --header "Authorization: Bearer <token>"
```

**Codex** (`~/.codex/config.toml`)

```toml
[mcp_servers.fitsql]
url = "http://nas.local:8400/mcp"
bearer_token_env_var = "FITSQL_TOKEN"
```

**Open WebUI**: Settings → Integrations → Tools → add a connection → type *MCP (Streamable
HTTP)*, the address `http://nas.local:8400/mcp` and *Bearer* with the token. Open WebUI's server
makes the connection, so from a container use an address that works there, not `localhost`.

**Most other clients** take a configuration like this:

```json
{
  "mcpServers": {
    "fitsql": {
      "type": "http",
      "url": "http://nas.local:8400/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

### Claude and ChatGPT (sign-in)

These connect from their own servers, so fitsql needs a public `https` address on port 443
(see [Making it reachable](#making-it-reachable)). In Settings, set the **public address**
and a **connection password** (not needed when fitsql has a [login](LOGIN.md)). Then:

- **Claude**: Customize → Connectors → add a custom connector with `https://fits.example.com/mcp`, and connect.
- **ChatGPT** (web; Plus, Pro, Business or Enterprise): Plugins → **+** → *Add custom MCP server*,
  enter `https://fits.example.com/mcp`, choose OAuth and sign in. Install the plugin, start a new chat, type
  `@` and select fitsql. After an update of fitsql, press Refresh
  on the plugin and start a new chat to see new tools.

Also set the **web UI address**, the one you open fitsql at yourself: links in answers point there.

Both apps open a fitsql page where you choose *Read only* or *Read and make changes* and type
the connection password, or sign in. Connected apps are listed in Settings, where you can disconnect them.

## Making it reachable

> [!WARNING]
> Unless you set up a [login](LOGIN.md), the fitsql web UI and its API have none. Publish only the
> paths below, never the whole port.

```
/mcp
/mcp/exports/*
/authorize
/token
/register
/revoke
/.well-known/oauth-*
/auth/*                (only with a login)
```

As a safety net, fitsql answers everything else with 404 when a request comes in for the
public address, even while the MCP server is turned off. That relies on the `Host` or `X-Forwarded-Host` header, so still limit the paths
in the proxy.

**Cloudflare Tunnel**: use a named tunnel with your own hostname. Quick tunnels
(`trycloudflare.com`) are unreliable with Claude. For example:

```yaml
ingress:
  - hostname: fits.example.com
    path: ^/(mcp/?|mcp/exports/.*|authorize|token|register|revoke|\.well-known/oauth-.*|auth/.*)$
    service: http://localhost:8400
  - service: http_status:404
```

**Caddy**

```
fits.example.com {
    @mcp path /mcp /mcp/ /mcp/exports/* /authorize /token /register /revoke /.well-known/oauth-* /auth/*
    handle @mcp {
        reverse_proxy nas.local:8400
    }
    handle {
        respond 404
    }
}
```

If sign-in works but the app then can't connect, a bot filter is the usual cause. Exempt these
paths from bot protection, managed challenges and login pages such as Cloudflare Access.
fitsql does its own authentication there.

If the web UI has a login, or you protect it on the same hostname with a login page, you can turn on *Also serve the web
UI at the public address*.

## What assistants can do

Every tool that works on frames takes the same `filters`, with an expression (`where`) for
anything the named filters don't cover, exactly as in the Selector.

| Read | |
|---|---|
| `get_overview` | Totals, filters, cameras, telescopes, biggest targets |
| `search_frames` | Frames with any metadata or metrics, sorted and paged |
| `summarize_frames` | Counts, integration and median metrics per night, filter, rig, … |
| `get_frame` | Everything about one frame, with header, session comparison and diagnostics |
| `view_frames` | Thumbnails, large previews or a labelled contact sheet |
| `view_frame_detail` | Native pixels: one spot, or centre and corners |
| `list_targets`, `get_target` | Integration per target, night by night |
| `list_sessions` | What was imaged when |
| `get_calibration_report` | Missing darks, flats and bias frames |
| `list_saved_queries`, `list_folders`, `get_system_status` | Selector queries, library folders, jobs |
| `export_frames` | File paths, CSV or a PixInsight process icon, as a download link and as text |
| `get_reference` | Expression language and field list |
| `search`, `fetch` | Lookup by name, in the form ChatGPT's research features expect |

| Change | |
|---|---|
| `grade_frames` | Accept, reject or unmark |
| `save_query`, `delete_saved_query` | Selector queries |
| `save_target`, `delete_target` | Custom targets |
| `add_folder`, `remove_folder`, `scan_folders`, `prune_missing_files` | Library folders |
| `reanalyze_frames`, `plate_solve_frames`, `clear_job_queue` | Background jobs |
| `update_settings` | Observing site, export path mapping |

Your image files are never modified. Read-only connections don't see the tools in the second
table. Changing a whole selection, removing a folder and pruning need the exact number of frames
affected, so a filter that matches more than intended changes nothing. Resetting the database,
solver downloads and program paths are not available to assistants.

There are also prompts (review a session, cull a target, plan what to shoot) and resources
(the references and single frames) for clients that support them.

## Environment variables

All optional. A value set here overrides Settings. With Docker Compose, put them in `.env`.

| Variable | Default | |
|---|---|---|
| `MCP_ENABLED` | `true` | `false` removes the server |
| `MCP_READ_ONLY` | `false` | Refuse every change, whatever the token |
| `MCP_TOKENS`, `MCP_READ_TOKENS` | | Comma-separated tokens that can change things / only read; 16 characters or more |
| `MCP_PUBLIC_URL` | | Public address, e.g. `https://fits.example.com` |
| `MCP_PASSWORD` | | Connection password; 10 characters or more |
| `MCP_UI_URL` | `APP_URL` | Address you open the web UI at, used in links. Needed to change these settings over plain `http` at your own domain name |
| `MCP_PUBLIC_UI` | `false` | Also serve the web UI at the public address |
| `MCP_ALLOWED_ORIGINS` | | Other websites whose pages may call `/mcp` from a browser |
| `MCP_ACCESS_TOKEN_MINUTES` | `60` | How long an access token lasts before the app renews it |
| `MCP_REFRESH_TOKEN_DAYS` | `90` | An app unused for this long has to sign in again |
| `MCP_RATE_LIMIT` | `600` | Requests per minute per token; `0` = no limit |
| `MCP_MAX_CONCURRENCY` | `8` | Requests handled at once |

## Security

- Every request needs a token. Tokens, codes and client secrets are stored as hashes.
- Sign-in is OAuth 2.1 with PKCE. Tokens only work for the address they were issued for, refresh
  tokens rotate, and reusing an old one ends the connection. Apps identify themselves by dynamic
  registration or a client metadata document, which is never fetched from a private address.
- `export_frames` makes download links that work for 30 minutes without signing in, for whoever has the link.
- Changing the public address ends all signed-in connections. Changing the password doesn't:
  disconnect apps in Settings.
- With a [login](LOGIN.md), approving an app takes a signed-in session instead of the connection password.
- Whoever can open the web UI can create tokens, just as they can already change everything else.
- Object names, headers and file names come from your files and are passed to the assistant as they are.
  Before connecting with changes allowed, consider whether you trust files that others gave you.
- What a tool returns, including images, site coordinates and file paths, goes to the assistant's provider.

## Troubleshooting

| Problem | Likely cause |
|---|---|
| Links in answers don't open | Set the web UI address. With a private address they only work on your network |
| 401 with a token | Wrong, expired or revoked. Environment tokens under 16 characters are ignored; Settings says so |
| "No sign-in" in Claude or ChatGPT | No public address set. OAuth needs `https`, or `localhost` |
| Connection password rejected after several tries | Wait five minutes |
| Signs in, then fails | Bot protection or a login page in front of `/mcp` |
| Tools for changes are missing | The connection is read-only: disconnect and reconnect, choosing *Read and make changes* |
| 403 `forbidden_origin` | A web page calls `/mcp` directly: add its origin to `MCP_ALLOWED_ORIGINS` |
