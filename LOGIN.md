# Login

By default fitsql has no login: whoever can reach it can use it. It can hand sign-in to an
OpenID Connect provider instead. These steps are for [Pocket ID](https://pocket-id.org), which signs you in
with a passkey; other providers (Authelia, authentik, Keycloak, …) work the same way.

You need fitsql at an `https` address, usually through your reverse proxy. Pocket ID doesn't
send people back to plain `http` addresses, except on `localhost`.

## Set it up with Pocket ID

1. In Pocket ID, add an OIDC client:
   - **Callback URL**: `https://fitsql.example.com/auth/callback`, with the address you open fitsql at.
     If assistants such as Claude connect through a separate [public address](MCP.md#making-it-reachable), add
     `https://fits.example.com/auth/callback` as well.
   - **Client type**: Confidential. Turn on **PKCE**.
   - **Access**: choose the groups that may use fitsql. A new client lets nobody in until you do.
2. Copy the client ID and secret into `.env`:

   ```bash
   APP_URL=https://fitsql.example.com
   OIDC_ISSUER=https://id.example.com
   OIDC_CLIENT_ID=...
   OIDC_CLIENT_SECRET=...
   OIDC_NAME=Pocket ID
   ```

3. Restart with `docker compose up -d` and open fitsql. The web container must be able to reach
   `OIDC_ISSUER` too.

Everyone who can sign in can do everything: there are no roles.

## What needs the login

| | |
|---|---|
| Web UI, its API (`/api/*`), thumbnails | Login |
| `/api/v1` | An API key when `PUBLIC_API_KEYS` is set, otherwise the login |
| `/mcp` | An access token or a connected app, as before. Set up under [AI assistants](MCP.md) |
| Connecting Claude, ChatGPT and other apps | Login, in place of the connection password |
| `/api/health`, export links from assistants | Nothing. Export links are secret and work for 30 minutes |

Scripts that call `/api/*` directly stop working. Use `/api/v1` with a key, or `/mcp` with a token.

## Environment variables

| Variable | Default | |
|---|---|---|
| `OIDC_ISSUER` | | The provider's address, exactly as it names itself |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | | From the provider. Leave the secret empty for a public client |
| `OIDC_ALLOWED_GROUPS` | everyone the provider lets in | Comma-separated groups; one of them is required |
| `OIDC_NAME` | `single sign-on` | Name on the sign-in button |
| `OIDC_SCOPES` | `openid profile email groups` | Remove `groups` if your provider doesn't know it |
| `OIDC_SESSION_DAYS` | `7` | How long a sign-in lasts |
| `APP_URL` | from the request | The address you open fitsql at. With a reverse proxy, always set it |

Setting any of the first four turns the login on. If they are incomplete or wrong, fitsql stays
locked and the sign-in page says why. To get back in without the provider, empty them and restart.

## Good to know

- Signing out ends the fitsql session, not the one at the provider, so signing in again may not ask for your passkey.
- Removing someone at the provider stops new sign-ins; a session they already have lasts until it
  expires. Changing `OIDC_ALLOWED_GROUPS`, the issuer or the client ID applies at once after the restart.
- Connected assistants and access tokens keep working when a session ends. Revoke them in Settings → AI assistants.
- The Vite development server runs on another address than the API, so it can't use the login. Build the UI
  (`npm run build`) and set `STATIC_DIR` to `frontend/dist` instead.

## Troubleshooting

| Problem | Likely cause |
|---|---|
| Pocket ID says the callback URL is wrong | It has to match exactly. If the page shows an `http://` address, set `APP_URL` |
| "You're not allowed to access this service" in Pocket ID | The client's Access tab has no group you are in |
| "couldn't get a usable answer" | The container can't reach `OIDC_ISSUER`: DNS, firewall, or a private certificate (mount its CA and set `SSL_CERT_FILE`) |
| "answered with an error (400)" or (401) | Wrong client secret |
| "took too long, was already used, or was started in another browser or at another address" | Start again, at the `APP_URL` address |
